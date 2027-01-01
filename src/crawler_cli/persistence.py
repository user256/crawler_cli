from __future__ import annotations

import asyncio
import asyncpg
import json
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any, TypedDict, cast
from urllib.parse import parse_qsl, urlencode, urlparse

from .amp import VARIANT_KIND_AMP, classify_amp_variants, urls_match
from .compression import compress_html, decompress_html, is_compressed
from .dsn import DSN_DATABASE_PARAMS, AmbiguousDatabaseError, resolve_dsn_database
from .detection.analytics import AnalyticsDetectionResult
from .hashing import sha256_hash, simhash64, simhash_to_signed, simhash_to_unsigned
from .extract import extract_links
from .models import (
    CrawlResult,
    CssUrlCandidate,
    DiscoveredLink,
    ExtractedContent,
    HreflangLink,
    JavaScriptUrlCandidate,
    RenderUrlCandidate,
    RobotsDirectives,
)
from .redaction import CorrelationDigest, project_url, scrub_text
from .schema import create_schema_content_hash, identify_schema_relationships
from .security_persistence import (
    SECURITY_SCHEMA_STATEMENTS,
    SECURITY_TABLES,
    delete_run_security_data,
    purge_run_security_evidence,
    security_run_stats,
)


def _snapshot_link_inventory(result: CrawlResult) -> list[DiscoveredLink]:
    """Return persisted links without widening the crawl frontier.

    ``result.discovered_links`` is intentionally scoped by the engine. The
    immutable run snapshot also needs external outbound links, but those must
    remain inventory evidence rather than candidates for fetching.
    """
    links = list(result.discovered_links or [])
    if not result.raw_html:
        return links
    source_host = urlparse(result.final_url).netloc.lower()
    present = {(link.href, link.xpath) for link in links}
    for link in extract_links(result.raw_html, result.final_url, same_host_only=False):
        if urlparse(link.href).netloc.lower() == source_host:
            continue
        key = (link.href, link.xpath)
        if key not in present:
            links.append(link)
            present.add(key)
    return links


# --- Query-row schemas (ticket 083) -----------------------------------------
# TypedDicts for the rows the intent-overlap query helpers return/consume,
# keyed by the actual SELECT column aliases.  These replace the
# ``list[dict[str, Any]]`` returns so mypy checks the column names/types again
# (persistence.py is deliberately outside the mypy ignore blanket — ticket 070).
# Nullability follows the schema and the LEFT JOINs: a column reached through a
# LEFT JOIN can be NULL even when its table declares it NOT NULL.


class SignatureEmbeddingRow(TypedDict):
    url_id: int
    url: str
    text: str | None
    signature_hash: str | None
    embedded_hash: str | None
    embedded_model: str | None


class SignaturePageRow(TypedDict):
    url_id: int
    url: str
    html: str
    title: str | None
    h1: str | None
    meta_description: str | None


class IntentSignatureRow(TypedDict):
    url_id: int
    main_text: str | None
    extraction_method: str | None
    signal_confidence: str | None
    signature_hash: str | None
    signature_model_input: str | None


class IdentityPageRow(TypedDict):
    url_id: int
    url: str
    html_lang: str | None
    status: int | None
    word_count: int | None
    final_url: str | None


class HreflangIdentityRow(TypedDict):
    url_id: int
    norm_url: str | None
    hreflang_group: str | None
    resolved_hreflang_code: str | None
    lang_bucket: str | None


class UrlVariantRow(TypedDict):
    url: str
    norm_url: str
    representative: str | None


class AnalysisRow(TypedDict):
    url_id: int
    url: str
    kind: str | None
    norm_url: str | None
    hreflang_group: str | None
    hreflang_code: str | None
    variant_of: str | None
    status: int | None
    title: str | None
    h1: str | None
    word_count: int | None
    main_text: str | None
    overall_indexable: bool | None
    signal_confidence: str | None
    extraction_method: str | None
    signature_model_input: str | None
    embedding: list[float] | None
    embedding_model: str | None
    canonical_url: str | None
    signature_hash: str | None
    variant_kind: str | None


class AmpHygieneRow(TypedDict):
    """One AMP variant's canonical-hygiene status (ticket 103), for
    ``amp_issues.csv``.  ``base_url`` is the paired non-AMP page when known
    (from ``rel="amphtml"`` or the URL shape); ``issue`` is empty for a healthy
    AMP page that canonicals to its base."""

    url: str
    base_url: str
    variant_kind: str
    confirmed_by: str
    canonical_url: str
    has_canonical: bool
    issue: str


DEFAULT_CRAWL_RUN_ID = "legacy"
_RENDER_COMPARISON_DOCUMENT_KEYS = frozenset({"raw_html", "rendered_html", "html", "html_document"})


class CrawlRunRecord(TypedDict):
    run_id: str
    mode: str
    status: str
    seed_urls: list[str]
    config_hash: str
    config: dict[str, Any]
    created_at: int
    updated_at: int


class RenderComparisonCandidate(TypedDict):
    """A successfully decoded HTML page eligible for a live render recheck."""

    url: str
    html_lang: str | None


SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS urls (
        id SERIAL PRIMARY KEY,
        url TEXT UNIQUE NOT NULL,
        kind TEXT CHECK (kind IN ('html','sitemap','sitemap_index','image','asset','other')),
        classification TEXT CHECK (classification IN ('internal','subdomain','network','external','social')),
        discovered_from_id INTEGER,
        is_from_sitemap BOOLEAN DEFAULT FALSE,
        is_from_hreflang BOOLEAN DEFAULT FALSE,
        first_seen INTEGER,
        last_seen INTEGER,
        headers_compressed BYTEA,
        FOREIGN KEY (discovered_from_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pages (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL UNIQUE,
        headers_json TEXT,
        html_compressed BYTEA,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS html_languages (
        id SERIAL PRIMARY KEY,
        language_code TEXT UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS meta_descriptions (
        id SERIAL PRIMARY KEY,
        description TEXT UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS content (
        url_id INTEGER PRIMARY KEY,
        title TEXT,
        meta_description_id INTEGER,
        h1_tags TEXT,
        h2_tags TEXT,
        word_count INTEGER,
        html_lang_id INTEGER,
        content_length INTEGER,
        content_hash_sha256 TEXT,
        content_hash_simhash BIGINT,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (meta_description_id) REFERENCES meta_descriptions (id),
        FOREIGN KEY (html_lang_id) REFERENCES html_languages (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS robots_directive_strings (
        id SERIAL PRIMARY KEY,
        directive TEXT UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS robots_directives (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL,
        source TEXT CHECK (source IN ('html_meta', 'http_header')) NOT NULL,
        directive_id INTEGER NOT NULL,
        value TEXT,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (directive_id) REFERENCES robots_directive_strings (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS canonical_urls (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL,
        canonical_url_id INTEGER NOT NULL,
        source TEXT CHECK (source IN ('html_head', 'http_header')) NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (canonical_url_id) REFERENCES urls (id)
    )
    """,
    # ticket 103: the page->AMP edge from <link rel="amphtml">, mirroring
    # canonical_urls.  url_id is the base page, amphtml_url_id its declared AMP
    # variant.  rel="amphtml" is an HTML-head-only signal, hence source fixed to
    # 'html_head' (kept as a column for symmetry / future header sources).
    """
    CREATE TABLE IF NOT EXISTS amphtml_urls (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL,
        amphtml_url_id INTEGER NOT NULL,
        source TEXT CHECK (source IN ('html_head', 'http_header')) NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (amphtml_url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hreflang_languages (
        id SERIAL PRIMARY KEY,
        language_code TEXT UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hreflang_http_header (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL,
        hreflang_id INTEGER NOT NULL,
        href_url_id INTEGER NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (hreflang_id) REFERENCES hreflang_languages (id),
        FOREIGN KEY (href_url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hreflang_html_head (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL,
        hreflang_id INTEGER NOT NULL,
        href_url_id INTEGER NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (hreflang_id) REFERENCES hreflang_languages (id),
        FOREIGN KEY (href_url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hreflang_sitemap (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL,
        hreflang_id INTEGER NOT NULL,
        href_url_id INTEGER NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (hreflang_id) REFERENCES hreflang_languages (id),
        FOREIGN KEY (href_url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS page_metadata (
        url_id INTEGER PRIMARY KEY,
        initial_status_code INTEGER,
        final_status_code INTEGER,
        final_url_id INTEGER,
        fetched_at INTEGER,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (final_url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS indexability (
        url_id INTEGER PRIMARY KEY,
        html_meta_allows BOOLEAN NOT NULL,
        http_header_allows BOOLEAN NOT NULL,
        overall_indexable BOOLEAN NOT NULL,
        FOREIGN KEY (url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS crawl_runs (
        run_id TEXT PRIMARY KEY,
        mode TEXT NOT NULL DEFAULT 'open',
        status TEXT NOT NULL DEFAULT 'created',
        seed_urls_json TEXT NOT NULL DEFAULT '[]',
        config_hash TEXT NOT NULL DEFAULT '',
        config_json TEXT NOT NULL DEFAULT '{}',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    # Observational only: mixed-version workers and crashes make history incomplete.
    """
    CREATE TABLE IF NOT EXISTS crawl_session_observations (
        session_id TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        event TEXT NOT NULL CHECK (event IN ('started', 'finished')),
        observed_at BIGINT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (session_id, event)
    )
    """,
    # Ticket 095: immutable fetch values.  The original tables remain the
    # latest-write-wins convenience projection; reporting/enrichment reads this
    # table (and its run-keyed derivatives) so a later crawl cannot rewrite a
    # historical run.  JSONB retains multi-valued extraction facts without
    # turning every lookup/deduplication table into a temporal table.
    """
    CREATE TABLE IF NOT EXISTS page_run_snapshots (
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        url_id INTEGER NOT NULL REFERENCES urls(id) ON DELETE CASCADE,
        final_url_id INTEGER REFERENCES urls(id),
        initial_status_code INTEGER,
        final_status_code INTEGER,
        fetched_at INTEGER NOT NULL,
        headers_json JSONB,
        html_compressed BYTEA,
        title TEXT,
        meta_description TEXT,
        h1_tags TEXT,
        h2_tags TEXT,
        word_count INTEGER,
        html_lang TEXT,
        content_length INTEGER,
        content_hash_sha256 TEXT,
        content_hash_simhash BIGINT,
        content_main_simhash BIGINT,
        content_main_word_count INTEGER,
        custom_data JSONB,
        html_meta_allows BOOLEAN,
        http_header_allows BOOLEAN,
        overall_indexable BOOLEAN,
        challenge TEXT,
        skip_reason TEXT,
        content_extracted BOOLEAN,
        ttfb_seconds DOUBLE PRECISION,
        total_duration_seconds DOUBLE PRECISION,
        lcp_ms DOUBLE PRECISION,
        cls DOUBLE PRECISION,
        inp_ms DOUBLE PRECISION,
        render_discovery_attempted BOOLEAN NOT NULL DEFAULT FALSE,
        render_discovery_complete BOOLEAN,
        render_discovery_skip_reason TEXT,
        canonical_urls_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        canonical_evidence_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        hreflang_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        robots_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        indexability_evidence_json JSONB,
        schema_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        links_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        redirect_chain_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        images_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        analytics_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        amphtml_url TEXT,
        variant_kind TEXT,
        PRIMARY KEY (run_id, url_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_page_run_snapshots_run_status
    ON page_run_snapshots(run_id, final_status_code)
    """,
    """
    CREATE TABLE IF NOT EXISTS language_probe_sessions (
        session_id TEXT PRIMARY KEY,
        session_order BIGSERIAL UNIQUE,
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        created_at INTEGER NOT NULL,
        record_count INTEGER NOT NULL,
        coverage_json JSONB NOT NULL DEFAULT '{}'::jsonb
    )
    """,
    """ALTER TABLE language_probe_sessions ADD COLUMN IF NOT EXISTS session_order BIGSERIAL""",
    """
    CREATE TABLE IF NOT EXISTS language_probe_records (
        session_id TEXT NOT NULL REFERENCES language_probe_sessions(session_id) ON DELETE CASCADE,
        record_order INTEGER NOT NULL,
        record_type TEXT NOT NULL,
        evidence_json JSONB NOT NULL,
        PRIMARY KEY (session_id, record_order)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_language_probe_sessions_run_created
    ON language_probe_sessions(run_id, created_at DESC)
    """,
    # Ticket 160: render parity is a live, same-navigation observation, so
    # retain only its bounded, already-redacted evidence. It is deliberately
    # not a second HTML store. Tying a session to its source crawl run makes
    # retention and run deletion unambiguous.
    """
    CREATE TABLE IF NOT EXISTS render_comparison_sessions (
        id BIGSERIAL PRIMARY KEY,
        source_crawl_run_id TEXT REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        schema_version TEXT NOT NULL,
        ruleset_version TEXT NOT NULL,
        input_json JSONB NOT NULL,
        summary_json JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS render_comparison_results (
        id BIGSERIAL PRIMARY KEY,
        session_id BIGINT NOT NULL REFERENCES render_comparison_sessions(id) ON DELETE CASCADE,
        result_ordinal INTEGER NOT NULL,
        url TEXT NOT NULL,
        state TEXT NOT NULL,
        state_reason TEXT,
        primary_summary TEXT NOT NULL,
        observed_at TEXT,
        evidence_json JSONB NOT NULL,
        UNIQUE (session_id, result_ordinal)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_render_comparison_results_session
    ON render_comparison_results(session_id, result_ordinal)
    """,
    """
    CREATE TABLE IF NOT EXISTS render_comparison_findings (
        id BIGSERIAL PRIMARY KEY,
        result_id BIGINT NOT NULL REFERENCES render_comparison_results(id) ON DELETE CASCADE,
        finding_ordinal INTEGER NOT NULL,
        code TEXT NOT NULL,
        severity TEXT NOT NULL,
        field TEXT NOT NULL,
        evidence_json JSONB NOT NULL,
        UNIQUE (result_id, finding_ordinal)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_render_comparison_findings_result
    ON render_comparison_findings(result_id, finding_ordinal)
    """,
    """
    CREATE TABLE IF NOT EXISTS javascript_url_candidates (
        id BIGSERIAL PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        source_url_id INTEGER NOT NULL REFERENCES urls(id) ON DELETE CASCADE,
        candidate_url TEXT NOT NULL,
        source_kind TEXT NOT NULL CHECK (source_kind IN ('inline_script', 'external_script')),
        script_source TEXT NOT NULL,
        script_index INTEGER NOT NULL DEFAULT -1,
        literal_kind TEXT NOT NULL CHECK (
            literal_kind IN ('absolute', 'protocol_relative', 'root_relative', 'path_relative', 'query_relative')
        ),
        classification TEXT NOT NULL CHECK (classification IN ('page', 'api', 'asset', 'action')),
        follow_eligible BOOLEAN NOT NULL,
        occurrence_count INTEGER NOT NULL DEFAULT 1,
        confidence TEXT NOT NULL DEFAULT 'low',
        confidence_weight DOUBLE PRECISION NOT NULL DEFAULT 0.15,
        resolution_base TEXT NOT NULL DEFAULT 'document'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_javascript_url_candidates_run_source
    ON javascript_url_candidates(run_id, source_url_id)
    """,
    """ALTER TABLE javascript_url_candidates ADD COLUMN IF NOT EXISTS confidence TEXT NOT NULL DEFAULT 'low'""",
    """ALTER TABLE javascript_url_candidates ADD COLUMN IF NOT EXISTS confidence_weight DOUBLE PRECISION NOT NULL DEFAULT 0.15""",
    """ALTER TABLE javascript_url_candidates ADD COLUMN IF NOT EXISTS resolution_base TEXT NOT NULL DEFAULT 'document'""",
    """
    CREATE TABLE IF NOT EXISTS css_url_candidates (
        id BIGSERIAL PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        source_url_id INTEGER NOT NULL REFERENCES urls(id) ON DELETE CASCADE,
        candidate_url TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        stylesheet_source TEXT NOT NULL,
        style_index INTEGER NOT NULL DEFAULT -1,
        token_kind TEXT NOT NULL,
        classification TEXT NOT NULL,
        follow_eligible BOOLEAN NOT NULL,
        occurrence_count INTEGER NOT NULL DEFAULT 1,
        confidence TEXT NOT NULL DEFAULT 'high',
        confidence_weight DOUBLE PRECISION NOT NULL DEFAULT 0.6,
        resolution_base TEXT NOT NULL DEFAULT 'asset'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_css_url_candidates_run_source
    ON css_url_candidates(run_id, source_url_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS render_url_candidates (
        id BIGSERIAL PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        source_url_id INTEGER NOT NULL REFERENCES urls(id) ON DELETE CASCADE,
        candidate_url TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        classification TEXT NOT NULL,
        follow_eligible BOOLEAN NOT NULL,
        resource_type TEXT,
        method TEXT NOT NULL,
        outcome TEXT,
        status INTEGER,
        occurrence_count INTEGER NOT NULL DEFAULT 1,
        confidence TEXT NOT NULL DEFAULT 'high'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_render_url_candidates_run_source
    ON render_url_candidates(run_id, source_url_id)
    """,
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS amphtml_url TEXT""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS ttfb_seconds DOUBLE PRECISION""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS total_duration_seconds DOUBLE PRECISION""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS lcp_ms DOUBLE PRECISION""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS cls DOUBLE PRECISION""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS inp_ms DOUBLE PRECISION""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS render_discovery_attempted BOOLEAN NOT NULL DEFAULT FALSE""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS render_discovery_complete BOOLEAN""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS render_discovery_skip_reason TEXT""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS canonical_urls_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS hreflang_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS robots_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS indexability_evidence_json JSONB""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS schema_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS links_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS redirect_chain_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS images_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS content_extracted BOOLEAN""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS analytics_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS variant_kind TEXT""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS canonical_evidence_json JSONB NOT NULL DEFAULT '[]'::jsonb""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS content_main_simhash BIGINT""",
    """ALTER TABLE page_run_snapshots ADD COLUMN IF NOT EXISTS content_main_word_count INTEGER""",
    """
    CREATE TABLE IF NOT EXISTS run_intent_signatures (
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        url_id INTEGER NOT NULL REFERENCES urls(id) ON DELETE CASCADE,
        main_text_compressed BYTEA,
        extraction_method TEXT,
        signal_confidence TEXT,
        signature_hash TEXT,
        signature_model_input TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (run_id, url_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_page_embeddings (
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        url_id INTEGER NOT NULL REFERENCES urls(id) ON DELETE CASCADE,
        embedding_json JSONB NOT NULL,
        model TEXT NOT NULL,
        text_length INTEGER,
        signature_hash TEXT,
        dim INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (run_id, url_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_url_identity (
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        url_id INTEGER NOT NULL REFERENCES urls(id) ON DELETE CASCADE,
        norm_url TEXT,
        hreflang_group TEXT,
        resolved_hreflang_code TEXT,
        lang_bucket TEXT,
        variant_of_url_id INTEGER REFERENCES urls(id),
        PRIMARY KEY (run_id, url_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_run_url_identity_group
    ON run_url_identity(run_id, hreflang_group)
    """,
    """
    CREATE TABLE IF NOT EXISTS frontier (
        id SERIAL PRIMARY KEY,
        run_id TEXT NOT NULL DEFAULT 'legacy',
        url_id INTEGER NOT NULL,
        depth INTEGER NOT NULL,
        parent_id INTEGER,
        status TEXT NOT NULL CHECK (status IN ('queued','pending','done')),
        discovery_kind TEXT NOT NULL DEFAULT 'standard',
        enqueued_at INTEGER,
        updated_at INTEGER,
        priority_score DOUBLE PRECISION DEFAULT 0.0,
        sitemap_priority DOUBLE PRECISION DEFAULT 0.5,
        inlinks_count INTEGER DEFAULT 0,
        content_type_score DOUBLE PRECISION DEFAULT 1.0,
        reset_count INTEGER DEFAULT 0,
        retry_count INTEGER DEFAULT 0,
        retry_at INTEGER DEFAULT 0,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (parent_id) REFERENCES urls (id),
        UNIQUE (run_id, url_id)
    )
    """,
    """ALTER TABLE frontier ADD COLUMN IF NOT EXISTS discovery_kind TEXT NOT NULL DEFAULT 'standard'""",
    """
    ALTER TABLE content ADD COLUMN IF NOT EXISTS content_hash_sha256 TEXT
    """,
    """
    ALTER TABLE content ADD COLUMN IF NOT EXISTS content_hash_simhash BIGINT
    """,
    """
    ALTER TABLE page_metadata ADD COLUMN IF NOT EXISTS ttfb_seconds DOUBLE PRECISION
    """,
    """
    ALTER TABLE page_metadata ADD COLUMN IF NOT EXISTS total_duration_seconds DOUBLE PRECISION
    """,
    """
    ALTER TABLE page_metadata ADD COLUMN IF NOT EXISTS lcp_ms DOUBLE PRECISION
    """,
    """
    ALTER TABLE page_metadata ADD COLUMN IF NOT EXISTS cls DOUBLE PRECISION
    """,
    """
    ALTER TABLE page_metadata ADD COLUMN IF NOT EXISTS inp_ms DOUBLE PRECISION
    """,
    """
    ALTER TABLE page_metadata ADD COLUMN IF NOT EXISTS challenge TEXT
    """,
    """
    ALTER TABLE page_metadata ADD COLUMN IF NOT EXISTS skip_reason TEXT
    """,
    """
    ALTER TABLE content ADD COLUMN IF NOT EXISTS custom_data JSONB
    """,
    """
    ALTER TABLE frontier ADD COLUMN IF NOT EXISTS run_id TEXT
    """,
    """
    UPDATE frontier SET run_id = 'legacy' WHERE run_id IS NULL
    """,
    """
    ALTER TABLE frontier ALTER COLUMN run_id SET DEFAULT 'legacy'
    """,
    """
    ALTER TABLE frontier ALTER COLUMN run_id SET NOT NULL
    """,
    """
    ALTER TABLE frontier DROP CONSTRAINT IF EXISTS frontier_url_id_key
    """,
    """
    ALTER TABLE frontier ADD COLUMN IF NOT EXISTS retry_count INTEGER DEFAULT 0
    """,
    """
    ALTER TABLE frontier ADD COLUMN IF NOT EXISTS retry_at INTEGER DEFAULT 0
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_frontier_status ON frontier(status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_frontier_priority ON frontier(priority_score DESC, enqueued_at ASC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_frontier_run_status ON frontier(run_id, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_frontier_run_priority ON frontier(run_id, priority_score DESC, enqueued_at ASC)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_frontier_run_url ON frontier(run_id, url_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS crawl_metadata (
        key TEXT PRIMARY KEY,
        run_id TEXT NOT NULL DEFAULT 'legacy',
        value_json TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    ALTER TABLE crawl_metadata ADD COLUMN IF NOT EXISTS run_id TEXT
    """,
    """
    UPDATE crawl_metadata SET run_id = 'legacy' WHERE run_id IS NULL
    """,
    """
    ALTER TABLE crawl_metadata ALTER COLUMN run_id SET DEFAULT 'legacy'
    """,
    """
    ALTER TABLE crawl_metadata ALTER COLUMN run_id SET NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS url_sources (
        url_id INTEGER NOT NULL REFERENCES urls(id),
        source TEXT NOT NULL CHECK (source IN ('seed', 'link', 'sitemap', 'archive_org', 'robots_sitemap')),
        detail TEXT,
        detail_key TEXT GENERATED ALWAYS AS (COALESCE(detail, '')) STORED,
        first_seen_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (url_id, source, detail_key)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_url_sources_source ON url_sources(source)
    """,
    """
    CREATE TABLE IF NOT EXISTS run_url_sources (
        run_id TEXT NOT NULL REFERENCES crawl_runs(run_id) ON DELETE CASCADE,
        url_id INTEGER NOT NULL REFERENCES urls(id) ON DELETE CASCADE,
        source TEXT NOT NULL CHECK (source IN ('seed', 'link', 'sitemap', 'archive_org', 'backlink', 'custom_check', 'robots_sitemap')),
        detail TEXT,
        detail_key TEXT GENERATED ALWAYS AS (COALESCE(detail, '')) STORED,
        first_seen_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (run_id, url_id, source, detail_key)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_run_url_sources_run_source
    ON run_url_sources(run_id, source, url_id)
    """,
    # The original source check predates backlink imports.  Recreate it during
    # initialisation so existing databases accept the same source vocabulary as
    # a fresh install.
    """ALTER TABLE url_sources DROP CONSTRAINT IF EXISTS url_sources_source_check""",
    """
    ALTER TABLE url_sources ADD CONSTRAINT url_sources_source_check
    CHECK (source IN ('seed', 'link', 'sitemap', 'archive_org', 'backlink', 'custom_check', 'robots_sitemap'))
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_types (
        id SERIAL PRIMARY KEY,
        type_name TEXT UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_instances (
        id SERIAL PRIMARY KEY,
        content_hash TEXT UNIQUE NOT NULL,
        schema_type_id INTEGER NOT NULL,
        format TEXT CHECK (format IN ('json-ld', 'microdata', 'rdfa')) NOT NULL,
        raw_data TEXT NOT NULL,
        parsed_data JSONB,
        is_valid BOOLEAN NOT NULL DEFAULT TRUE,
        validation_errors JSONB,
        severity TEXT CHECK (severity IN ('info', 'warning', 'error', 'critical')) DEFAULT 'info',
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (schema_type_id) REFERENCES schema_types (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS page_schema_references (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL,
        schema_instance_id INTEGER NOT NULL,
        position INTEGER,
        property_name TEXT,
        is_main_entity BOOLEAN DEFAULT FALSE,
        parent_entity_id INTEGER,
        discovered_at INTEGER NOT NULL,
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (schema_instance_id) REFERENCES schema_instances (id),
        FOREIGN KEY (parent_entity_id) REFERENCES page_schema_references (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_data (
        id SERIAL PRIMARY KEY,
        url_id INTEGER NOT NULL,
        schema_type_id INTEGER NOT NULL,
        format TEXT CHECK (format IN ('json-ld', 'microdata', 'rdfa')) NOT NULL,
        raw_data TEXT NOT NULL,
        parsed_data JSONB,
        parser_mode TEXT,
        compatibility_diagnostics JSONB NOT NULL DEFAULT '[]'::jsonb,
        position INTEGER,
        is_valid BOOLEAN NOT NULL DEFAULT TRUE,
        validation_errors JSONB,
        severity TEXT CHECK (severity IN ('info', 'warning', 'error', 'critical')) DEFAULT 'info',
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (url_id, schema_type_id, position),
        FOREIGN KEY (url_id) REFERENCES urls (id),
        FOREIGN KEY (schema_type_id) REFERENCES schema_types (id)
    )
    """,
    """ALTER TABLE schema_data ADD COLUMN IF NOT EXISTS parser_mode TEXT""",
    """
    ALTER TABLE schema_data
    ADD COLUMN IF NOT EXISTS compatibility_diagnostics JSONB NOT NULL DEFAULT '[]'::jsonb
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_schema_instances_content_hash ON schema_instances(content_hash)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_page_schema_references_url ON page_schema_references(url_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_schema_data_url ON schema_data(url_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS anchor_texts (
        id SERIAL PRIMARY KEY,
        text TEXT UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fragments (
        id SERIAL PRIMARY KEY,
        fragment TEXT UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS xpaths (
        id SERIAL PRIMARY KEY,
        xpath TEXT UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS internal_links (
        id SERIAL PRIMARY KEY,
        source_url_id INTEGER NOT NULL,
        target_url_id INTEGER,
        anchor_text_id INTEGER,
        xpath_id INTEGER,
        href_url_id INTEGER NOT NULL,
        fragment_id INTEGER,
        url_parameters TEXT,
        discovered_at INTEGER NOT NULL,
        UNIQUE (source_url_id, target_url_id, xpath_id),
        FOREIGN KEY (source_url_id) REFERENCES urls (id),
        FOREIGN KEY (target_url_id) REFERENCES urls (id),
        FOREIGN KEY (anchor_text_id) REFERENCES anchor_texts (id),
        FOREIGN KEY (xpath_id) REFERENCES xpaths (id),
        FOREIGN KEY (href_url_id) REFERENCES urls (id),
        FOREIGN KEY (fragment_id) REFERENCES fragments (id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_internal_links_source ON internal_links(source_url_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_internal_links_target ON internal_links(target_url_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS page_embeddings (
        url_id INTEGER PRIMARY KEY,
        embedding_json JSONB NOT NULL,
        model TEXT NOT NULL,
        text_length INTEGER,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_page_embeddings_model ON page_embeddings(model)
    """,
    """
    ALTER TABLE urls ADD COLUMN IF NOT EXISTS norm_url TEXT
    """,
    """
    ALTER TABLE urls ADD COLUMN IF NOT EXISTS hreflang_group TEXT
    """,
    """
    ALTER TABLE urls ADD COLUMN IF NOT EXISTS resolved_hreflang_code TEXT
    """,
    """
    ALTER TABLE urls ADD COLUMN IF NOT EXISTS lang_bucket TEXT
    """,
    """
    ALTER TABLE urls ADD COLUMN IF NOT EXISTS variant_of_id INTEGER
    """,
    # ticket 103: page-variant kind on the URL identity.  Extensible enum
    # ('amp' today; print/feed variants could follow) — deliberately plain TEXT
    # with no CHECK so new kinds need no further migration.
    """
    ALTER TABLE urls ADD COLUMN IF NOT EXISTS variant_kind TEXT
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_urls_variant_kind ON urls(variant_kind) WHERE variant_kind IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_urls_hreflang_group ON urls(hreflang_group)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_urls_norm_url ON urls(norm_url)
    """,
    """
    ALTER TABLE page_embeddings ADD COLUMN IF NOT EXISTS signature_hash TEXT
    """,
    """
    ALTER TABLE page_embeddings ADD COLUMN IF NOT EXISTS dim INTEGER
    """,
    """
    CREATE TABLE IF NOT EXISTS intent_signatures (
        url_id INTEGER PRIMARY KEY,
        main_text_compressed BYTEA,
        extraction_method TEXT,
        signal_confidence TEXT,
        signature_hash TEXT,
        signature_model_input TEXT,
        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (url_id) REFERENCES urls (id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_intent_signatures_hash ON intent_signatures(signature_hash)
    """,
    """
    CREATE TABLE IF NOT EXISTS crawl_comparison_sessions (
        id SERIAL PRIMARY KEY,
        baseline_label TEXT NOT NULL,
        candidate_label TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS crawl_comparison_urls (
        id SERIAL PRIMARY KEY,
        session_id INTEGER NOT NULL,
        path TEXT NOT NULL,
        baseline_url TEXT,
        candidate_url TEXT,
        exists_on_baseline BOOLEAN NOT NULL DEFAULT FALSE,
        exists_on_candidate BOOLEAN NOT NULL DEFAULT FALSE,
        baseline_title TEXT,
        candidate_title TEXT,
        baseline_h1 TEXT,
        candidate_h1 TEXT,
        baseline_meta_description TEXT,
        candidate_meta_description TEXT,
        baseline_word_count INTEGER,
        candidate_word_count INTEGER,
        is_moved_content BOOLEAN NOT NULL DEFAULT FALSE,
        moved_from_path TEXT,
        moved_to_path TEXT,
        redirect_chain TEXT,
        baseline_schema_types JSONB,
        candidate_schema_types JSONB,
        links_added JSONB,
        links_removed JSONB,
        content_verdict TEXT,
        simhash_distance INTEGER,
        UNIQUE (session_id, path),
        FOREIGN KEY (session_id) REFERENCES crawl_comparison_sessions (id)
    )
    """,
    # Added in ticket 122 — tolerate pre-122 comparison tables.
    """ALTER TABLE crawl_comparison_urls ADD COLUMN IF NOT EXISTS content_verdict TEXT""",
    """ALTER TABLE crawl_comparison_urls ADD COLUMN IF NOT EXISTS simhash_distance INTEGER""",
    """
    CREATE INDEX IF NOT EXISTS idx_crawl_comparison_urls_session ON crawl_comparison_urls(session_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS analytics_vendors (
        id SERIAL PRIMARY KEY,
        vendor TEXT UNIQUE NOT NULL,
        category TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS page_analytics_hits (
        id BIGSERIAL PRIMARY KEY,
        page_id INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
        vendor_id INTEGER NOT NULL REFERENCES analytics_vendors(id),
        identifier TEXT,
        evidence_type TEXT NOT NULL,
        evidence_snippet TEXT,
        confidence REAL NOT NULL,
        detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_page_analytics_hits_page ON page_analytics_hits(page_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_page_analytics_hits_vendor ON page_analytics_hits(vendor_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_page_analytics_hits_identifier ON page_analytics_hits(identifier) WHERE identifier IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_page_analytics_hits_page_vendor_id ON page_analytics_hits(page_id, vendor_id, identifier)
    """,
    """
    DELETE FROM robots_directives a
    USING robots_directives b
    WHERE a.ctid < b.ctid
      AND a.url_id = b.url_id
      AND a.source = b.source
      AND a.directive_id = b.directive_id
      AND a.value IS NOT DISTINCT FROM b.value
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_robots_directives_fact
    ON robots_directives(url_id, source, directive_id, value)
    """,
    """
    DELETE FROM canonical_urls a
    USING canonical_urls b
    WHERE a.ctid < b.ctid
      AND a.url_id = b.url_id
      AND a.canonical_url_id = b.canonical_url_id
      AND a.source = b.source
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_canonical_urls_fact
    ON canonical_urls(url_id, canonical_url_id, source)
    """,
    """
    DELETE FROM amphtml_urls a
    USING amphtml_urls b
    WHERE a.ctid < b.ctid
      AND a.url_id = b.url_id
      AND a.amphtml_url_id = b.amphtml_url_id
      AND a.source = b.source
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_amphtml_urls_fact
    ON amphtml_urls(url_id, amphtml_url_id, source)
    """,
    """
    DELETE FROM hreflang_http_header a
    USING hreflang_http_header b
    WHERE a.ctid < b.ctid
      AND a.url_id = b.url_id
      AND a.hreflang_id = b.hreflang_id
      AND a.href_url_id = b.href_url_id
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_hreflang_http_header_fact
    ON hreflang_http_header(url_id, hreflang_id, href_url_id)
    """,
    """
    DELETE FROM hreflang_html_head a
    USING hreflang_html_head b
    WHERE a.ctid < b.ctid
      AND a.url_id = b.url_id
      AND a.hreflang_id = b.hreflang_id
      AND a.href_url_id = b.href_url_id
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_hreflang_html_head_fact
    ON hreflang_html_head(url_id, hreflang_id, href_url_id)
    """,
    """
    DELETE FROM hreflang_sitemap a
    USING hreflang_sitemap b
    WHERE a.ctid < b.ctid
      AND a.url_id = b.url_id
      AND a.hreflang_id = b.hreflang_id
      AND a.href_url_id = b.href_url_id
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_hreflang_sitemap_fact
    ON hreflang_sitemap(url_id, hreflang_id, href_url_id)
    """,
    """
    DELETE FROM page_analytics_hits a
    USING page_analytics_hits b
    WHERE a.ctid < b.ctid
      AND a.page_id = b.page_id
      AND a.vendor_id = b.vendor_id
      AND a.evidence_type = b.evidence_type
      AND a.identifier IS NOT DISTINCT FROM b.identifier
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_page_analytics_hits_fact
    ON page_analytics_hits(page_id, vendor_id, evidence_type, COALESCE(identifier, ''))
    """,
]

COMPARISON_VIEW_STATEMENTS = [
    """
    CREATE OR REPLACE VIEW view_url_moves AS
    SELECT
        cu.session_id,
        s.baseline_label,
        s.candidate_label,
        cu.path,
        cu.moved_from_path,
        cu.moved_to_path,
        cu.redirect_chain,
        'Content moved via redirect' AS move_type
    FROM crawl_comparison_urls cu
    JOIN crawl_comparison_sessions s ON s.id = cu.session_id
    WHERE cu.is_moved_content = TRUE
    """,
    """
    CREATE OR REPLACE VIEW view_content_differences AS
    SELECT
        cu.session_id,
        s.baseline_label,
        s.candidate_label,
        cu.path,
        cu.baseline_title,
        cu.candidate_title,
        cu.baseline_h1,
        cu.candidate_h1,
        cu.baseline_meta_description,
        cu.candidate_meta_description,
        cu.baseline_word_count,
        cu.candidate_word_count,
        CASE WHEN cu.baseline_title IS NOT DISTINCT FROM cu.candidate_title THEN 'Match' ELSE 'Different' END AS title_match,
        CASE WHEN cu.baseline_h1 IS NOT DISTINCT FROM cu.candidate_h1 THEN 'Match' ELSE 'Different' END AS h1_match,
        CASE WHEN cu.baseline_meta_description IS NOT DISTINCT FROM cu.candidate_meta_description THEN 'Match' ELSE 'Different' END AS meta_description_match,
        CASE WHEN cu.baseline_word_count = cu.candidate_word_count THEN 'Match' ELSE 'Different' END AS word_count_match
    FROM crawl_comparison_urls cu
    JOIN crawl_comparison_sessions s ON s.id = cu.session_id
    WHERE cu.exists_on_baseline AND cu.exists_on_candidate
      AND (
        cu.baseline_title IS DISTINCT FROM cu.candidate_title
        OR cu.baseline_h1 IS DISTINCT FROM cu.candidate_h1
        OR cu.baseline_meta_description IS DISTINCT FROM cu.candidate_meta_description
        OR cu.baseline_word_count IS DISTINCT FROM cu.candidate_word_count
      )
    """,
    """
    CREATE OR REPLACE VIEW view_schema_comparison AS
    SELECT
        cu.session_id,
        s.baseline_label,
        s.candidate_label,
        cu.path,
        cu.baseline_schema_types,
        cu.candidate_schema_types,
        CASE
            WHEN cu.baseline_schema_types IS NOT DISTINCT FROM cu.candidate_schema_types THEN 'Match'
            ELSE 'Different'
        END AS schema_match
    FROM crawl_comparison_urls cu
    JOIN crawl_comparison_sessions s ON s.id = cu.session_id
    WHERE cu.exists_on_baseline AND cu.exists_on_candidate
    """,
]

# Ticket 153: the security finding/evidence tables are part of the same schema
# and the same retention story as the crawl tables. They are appended here (they
# reference crawl_runs, which is created above) rather than initialised
# separately, so that a database can never end up with crawl data but no place
# to record the security evidence retention decisions made for those runs.
SCHEMA_STATEMENTS.extend(SECURITY_SCHEMA_STATEMENTS)


# Tables owned by crawler_cli (used for truncate / row-count summaries).
CRAWL_TABLES: tuple[str, ...] = SECURITY_TABLES + (
    "language_probe_records",
    "language_probe_sessions",
    "render_comparison_findings",
    "render_comparison_results",
    "render_comparison_sessions",
    "run_page_embeddings",
    "run_intent_signatures",
    "run_url_identity",
    "page_run_snapshots",
    "render_url_candidates",
    "css_url_candidates",
    "javascript_url_candidates",
    "page_analytics_hits",
    "page_schema_references",
    "internal_links",
    "page_embeddings",
    "intent_signatures",
    "crawl_comparison_urls",
    "robots_directives",
    "canonical_urls",
    "amphtml_urls",
    "hreflang_http_header",
    "hreflang_html_head",
    "hreflang_sitemap",
    "page_metadata",
    "indexability",
    "content",
    "pages",
    "schema_data",
    "frontier",
    "run_url_sources",
    "url_sources",
    "urls",
    "html_languages",
    "meta_descriptions",
    "robots_directive_strings",
    "hreflang_languages",
    "anchor_texts",
    "fragments",
    "xpaths",
    "schema_instances",
    "schema_types",
    "analytics_vendors",
    "crawl_comparison_sessions",
    "crawl_metadata",
    "crawl_session_observations",
    "crawl_runs",
)


def database_name_from_dsn(dsn: str) -> str:
    """Return the database asyncpg connects to for ``dsn``; never a guess.

    Raises :class:`~crawler_cli.dsn.AmbiguousDatabaseError` (a ``ValueError``)
    when the DSN does not determine one database unambiguously. Used by the
    destructive and ``--confirm`` paths, so it never defaults to ``postgres``.
    """
    return resolve_dsn_database(dsn)


# Server databases a crawl drop must never target.
PROTECTED_DATABASES = frozenset({"postgres", "template0", "template1"})


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def encode_html_for_storage(text: str, *, compress: bool) -> bytes | None:
    if not text:
        return None
    if compress:
        return compress_html(text)
    return text.encode("utf-8")


def _redact_render_comparison_evidence(value: object, digest: CorrelationDigest) -> object:
    """Apply the ticket-153 projection contract before render evidence is stored."""
    if isinstance(value, str):
        try:
            parsed = urlparse(value)
        except ValueError:
            return scrub_text(value)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return project_url(value, digest=digest).redacted
        return scrub_text(value)
    if isinstance(value, list):
        return [_redact_render_comparison_evidence(item, digest) for item in value]
    if isinstance(value, tuple):
        return [_redact_render_comparison_evidence(item, digest) for item in value]
    if isinstance(value, dict):
        return {
            scrub_text(str(key)): _redact_render_comparison_evidence(item, digest)
            for key, item in value.items()
            if str(key).lower() not in _RENDER_COMPARISON_DOCUMENT_KEYS
        }
    return value


class MemoryStore:
    """Lightweight frontier store for local crawls that do not need Postgres."""

    def __init__(self) -> None:
        now = int(time.time())
        self.active_run_id = DEFAULT_CRAWL_RUN_ID
        self.frontier: dict[str, dict[str, Any]] = {}
        self.frontiers: dict[str, dict[str, dict[str, Any]]] = {DEFAULT_CRAWL_RUN_ID: self.frontier}
        self.saved_metadata: dict[str, dict[str, object]] = {}
        self.run_metadata: dict[tuple[str, str], dict[str, object]] = {}
        self.crawl_runs: dict[str, CrawlRunRecord] = {
            DEFAULT_CRAWL_RUN_ID: {
                "run_id": DEFAULT_CRAWL_RUN_ID,
                "mode": "open",
                "status": "legacy",
                "seed_urls": [],
                "config_hash": "",
                "config": {},
                "created_at": now,
                "updated_at": now,
            }
        }
        self.session_observations: list[dict[str, object]] = []
        self.sources: dict[str, set[tuple[str, str | None]]] = {}
        self.javascript_url_candidates: dict[tuple[str, str], list[JavaScriptUrlCandidate]] = {}
        self.css_url_candidates: dict[tuple[str, str], list[CssUrlCandidate]] = {}
        self.render_url_candidates: dict[tuple[str, str], list[RenderUrlCandidate]] = {}

    def _resolve_run_id(self, run_id: str | None = None) -> str:
        return run_id or self.active_run_id

    def _frontier_for(self, run_id: str | None = None) -> dict[str, dict[str, Any]]:
        resolved = self._resolve_run_id(run_id)
        if resolved == DEFAULT_CRAWL_RUN_ID:
            return self.frontier
        return self.frontiers.setdefault(resolved, {})

    def set_active_crawl_run(self, run_id: str) -> None:
        self.active_run_id = run_id
        self._frontier_for(run_id)

    async def create_crawl_run(
        self,
        run_id: str,
        *,
        seed_urls: Sequence[str],
        config_hash: str,
        config: dict[str, object],
        status: str = "running",
        mode: str = "open",
    ) -> None:
        if run_id in self.crawl_runs:
            raise ValueError(f"crawl run already exists: {run_id}")
        now = int(time.time())
        self.crawl_runs[run_id] = {
            "run_id": run_id,
            "mode": mode,
            "status": status,
            "seed_urls": list(seed_urls),
            "config_hash": config_hash,
            "config": dict(config),
            "created_at": now,
            "updated_at": now,
        }
        self.set_active_crawl_run(run_id)

    async def get_crawl_run(self, run_id: str) -> CrawlRunRecord | None:
        return self.crawl_runs.get(run_id)

    async def record_session_observation(
        self, run_id: str, session_id: str, event: str, payload: dict[str, object]
    ) -> None:
        if event not in {"started", "finished"} or run_id not in self.crawl_runs:
            raise ValueError("invalid crawl session observation")
        if any(row["session_id"] == session_id and row["event"] == event for row in self.session_observations):
            raise ValueError("duplicate crawl session observation")
        self.session_observations.append(
            {"run_id": run_id, "session_id": session_id, "event": event, "payload": dict(payload)}
        )

    async def update_crawl_run_status(self, run_id: str, status: str) -> None:
        run = self.crawl_runs.get(run_id)
        if run is None:
            return
        run["status"] = status
        run["updated_at"] = int(time.time())

    async def update_crawl_run_config(self, run_id: str, config: dict[str, object]) -> None:
        """Replace a run's recorded config (not its hash): collector bookkeeping only."""
        run = self.crawl_runs.get(run_id)
        if run is not None:
            run["config"] = dict(config)
            run["updated_at"] = int(time.time())

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def initialize(self) -> None:
        return None

    async def save_metadata(self, key: str, value: dict[str, object]) -> None:
        value = {**value, "run_id": self.active_run_id}
        self.saved_metadata[key] = value
        self.run_metadata[(self.active_run_id, key)] = value

    async def persist(self, result: CrawlResult) -> None:
        self.javascript_url_candidates[(self.active_run_id, result.final_url)] = list(result.javascript_url_candidates)
        self.css_url_candidates[(self.active_run_id, result.final_url)] = list(result.css_url_candidates)
        self.render_url_candidates[(self.active_run_id, result.final_url)] = list(result.render_url_candidates)
        return None

    async def enqueue_frontier(
        self,
        frontier_data: Sequence[tuple[str, int, str | None, float | None] | tuple[str, int, str | None]],
        *,
        source: str | None = None,
        source_detail: str | None = None,
        run_id: str | None = None,
    ) -> int:
        inserted = 0
        current_time = int(time.time())
        frontier = self._frontier_for(run_id)
        for item in frontier_data:
            url, depth, parent_url = item[0], item[1], item[2]
            priority_score = float(item[3]) if len(item) > 3 and item[3] is not None else 0.0
            if url in frontier:
                continue
            frontier[url] = {
                "depth": depth,
                "parent_url": parent_url,
                "status": "queued",
                "discovery_kind": (
                    "speculative" if source_detail in {"javascript_candidate", "css_candidate"} else "standard"
                ),
                "enqueued_at": current_time,
                "updated_at": current_time,
                "priority_score": priority_score,
                "reset_count": 0,
                "retry_count": 0,
                "retry_at": 0,
            }
            if source:
                await self.record_source_by_url(url, source, source_detail)
            inserted += 1
        return inserted

    async def frontier_speculative_outstanding_counts(self, *, run_id: str | None = None) -> dict[str, int]:
        counts: dict[str, int] = {}
        for url, state in self._frontier_for(run_id).items():
            if state.get("status") not in {"queued", "pending"}:
                continue
            if state.get("discovery_kind") != "speculative":
                continue
            host = urlparse(url).netloc.lower()
            counts[host] = counts.get(host, 0) + 1
        return counts

    async def frontier_next_batch(
        self, batch_size: int, *, run_id: str | None = None
    ) -> list[tuple[str, int, str | None, int]]:
        now = int(time.time())
        frontier = self._frontier_for(run_id)
        rows: list[tuple[str, int, str | None, int, float, int]] = []
        for url, state in frontier.items():
            if state["status"] != "queued" or int(state.get("retry_at", 0)) > now:
                continue
            rows.append(
                (
                    url,
                    int(state["depth"]),
                    cast(str | None, state.get("parent_url")),
                    int(state.get("retry_count", 0)),
                    float(state.get("priority_score", 0.0)),
                    int(state.get("enqueued_at", 0)),
                )
            )
        rows.sort(key=lambda row: (-row[4], row[5], row[0]))
        batch = rows[:batch_size]
        for url, *_ in batch:
            frontier[url]["status"] = "pending"
            frontier[url]["updated_at"] = now
        return [(url, depth, parent_url, retry_count) for url, depth, parent_url, retry_count, _, _ in batch]

    async def frontier_mark_retry(
        self, url: str, retry_count: int, delay_seconds: float, *, run_id: str | None = None
    ) -> None:
        frontier = self._frontier_for(run_id)
        state = frontier.setdefault(
            url,
            {
                "depth": 0,
                "parent_url": None,
                "status": "queued",
                "enqueued_at": int(time.time()),
                "updated_at": int(time.time()),
                "priority_score": 0.0,
                "reset_count": 0,
                "retry_count": 0,
                "retry_at": 0,
            },
        )
        state["status"] = "queued"
        state["retry_count"] = retry_count
        state["retry_at"] = int(time.time() + max(0.0, delay_seconds))
        state["updated_at"] = int(time.time())

    async def frontier_mark_done(self, urls: list[str], *, run_id: str | None = None) -> None:
        current_time = int(time.time())
        frontier = self._frontier_for(run_id)
        for url in urls:
            state = frontier.setdefault(
                url,
                {
                    "depth": 0,
                    "parent_url": None,
                    "status": "done",
                    "enqueued_at": current_time,
                    "updated_at": current_time,
                    "priority_score": 0.0,
                    "reset_count": 0,
                    "retry_count": 0,
                    "retry_at": 0,
                },
            )
            state["status"] = "done"
            state["updated_at"] = current_time
            state["retry_count"] = 0
            state["retry_at"] = 0

    async def frontier_reset_pending_to_queued(self, urls: list[str], *, run_id: str | None = None) -> None:
        current_time = int(time.time())
        frontier = self._frontier_for(run_id)
        for url in urls:
            state = frontier.get(url)
            if state is None or state["status"] != "pending":
                continue
            state["status"] = "queued"
            state["updated_at"] = current_time

    async def frontier_reset_all_pending_to_queued(self, *, run_id: str | None = None) -> int:
        reset = 0
        current_time = int(time.time())
        frontier = self._frontier_for(run_id)
        for state in frontier.values():
            if state["status"] != "pending":
                continue
            state["status"] = "queued"
            state["updated_at"] = current_time
            state["reset_count"] = int(state.get("reset_count", 0)) + 1
            reset += 1
        return reset

    async def record_source(self, url_id: int, source: str, detail: str | None = None) -> None:
        return None

    async def record_source_by_url(self, url: str, source: str, detail: str | None = None) -> None:
        self.sources.setdefault(url, set()).add((source, detail))

    async def record_sources_bulk(
        self,
        url_detail_pairs: list[tuple[str, str | None]],
        source: str,
    ) -> None:
        for url, detail in url_detail_pairs:
            await self.record_source_by_url(url, source, detail)

    async def persist_sitemap_hreflang_bulk(
        self,
        page_hreflang_pairs: list[tuple[str, list]],
    ) -> None:
        return None

    async def urls_fetched_since(self, urls: list[str], cutoff_epoch: int) -> set[str]:
        # MemoryStore keeps no fetch history, so nothing is ever "fresh".
        return set()

    async def frontier_stats(self, *, run_id: str | None = None) -> tuple[int, int, int]:
        frontier = self._frontier_for(run_id)
        queued = sum(1 for state in frontier.values() if state["status"] == "queued")
        pending = sum(1 for state in frontier.values() if state["status"] == "pending")
        done = sum(1 for state in frontier.values() if state["status"] == "done")
        return queued, pending, done


def _language_probe_evidence_row(value: object) -> dict[str, object]:
    """Decode one persisted evidence record; asyncpg returns JSONB as text unless a codec is set."""
    decoded = json.loads(value) if isinstance(value, (str, bytes)) else value
    if not isinstance(decoded, dict):
        raise ValueError("language probe evidence_json is not a JSON object")
    return dict(decoded)


class AsyncpgStore:
    def __init__(
        self,
        dsn: str,
        *,
        compress_html: bool = True,
        store_html: bool = True,
    ) -> None:
        self.dsn = dsn
        self.compress_html = compress_html
        self.store_html = store_html
        self.active_run_id = DEFAULT_CRAWL_RUN_ID
        self.pool: asyncpg.Pool | None = None

    def _resolve_run_id(self, run_id: str | None = None) -> str:
        return run_id or self.active_run_id

    def set_active_crawl_run(self, run_id: str) -> None:
        self.active_run_id = run_id

    async def connect(self) -> None:
        if self.pool is None:
            self.pool = await asyncpg.create_pool(dsn=self.dsn)

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    async def initialize(self) -> None:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            # The legacy projection is a one-time migration.  Capture whether
            # the snapshot table existed *before* this initialization: once a
            # database is already run-scoped, its mutable current-state tables
            # are merely a convenience projection and must never be copied
            # into a synthetic ``legacy`` run.
            snapshots_existed = bool(await conn.fetchval("SELECT to_regclass('page_run_snapshots') IS NOT NULL"))
            for statement in SCHEMA_STATEMENTS:
                await conn.execute(statement)
            if not snapshots_existed:
                # Existing installations had only current-state rows. Preserve
                # a one-time ``legacy`` snapshot rather than silently making
                # those rows disappear from the newly run-scoped readers. Do
                # not create an empty legacy run on a fresh database.
                has_legacy_state = bool(
                    await conn.fetchval(
                        """
                        SELECT EXISTS (SELECT 1 FROM pages)
                            OR EXISTS (SELECT 1 FROM intent_signatures)
                            OR EXISTS (SELECT 1 FROM page_embeddings)
                            OR EXISTS (SELECT 1 FROM frontier)
                            OR EXISTS (SELECT 1 FROM crawl_metadata)
                        """
                    )
                )
                if has_legacy_state:
                    await conn.execute(
                        """
                        INSERT INTO crawl_runs (
                            run_id, mode, status, seed_urls_json, config_hash,
                            config_json, created_at, updated_at
                        )
                        VALUES (
                            'legacy', 'open', 'legacy', '[]', '', '{}',
                            EXTRACT(EPOCH FROM NOW())::INTEGER,
                            EXTRACT(EPOCH FROM NOW())::INTEGER
                        )
                        ON CONFLICT (run_id) DO NOTHING
                        """
                    )
                    await conn.execute(
                        """
                INSERT INTO page_run_snapshots (
                    run_id, url_id, final_url_id, initial_status_code, final_status_code, fetched_at,
                    headers_json, html_compressed, title, meta_description, h1_tags, h2_tags,
                    word_count, html_lang, content_length, content_hash_sha256, content_hash_simhash,
                    custom_data, html_meta_allows, http_header_allows, overall_indexable, challenge,
                    skip_reason, canonical_urls_json, hreflang_json, analytics_json, variant_kind
                )
                SELECT 'legacy', p.url_id, pm.final_url_id, pm.initial_status_code, pm.final_status_code,
                       COALESCE(pm.fetched_at, EXTRACT(EPOCH FROM NOW())::INTEGER),
                       COALESCE(p.headers_json, '{}')::jsonb, p.html_compressed, c.title, md.description,
                       c.h1_tags, c.h2_tags, c.word_count, hl.language_code, c.content_length,
                       c.content_hash_sha256, c.content_hash_simhash, c.custom_data,
                       ix.html_meta_allows, ix.http_header_allows, ix.overall_indexable, pm.challenge,
                       pm.skip_reason,
                       COALESCE((SELECT jsonb_agg(cu.url ORDER BY cu.id) FROM canonical_urls ca
                                 JOIN urls cu ON cu.id = ca.canonical_url_id WHERE ca.url_id = p.url_id), '[]'::jsonb),
                       COALESCE((SELECT jsonb_agg(jsonb_build_object('href', hu.url, 'hreflang', h.language_code, 'source', e.source))
                                 FROM (SELECT url_id, href_url_id, hreflang_id, 'http_header'::text AS source FROM hreflang_http_header
                                       UNION ALL SELECT url_id, href_url_id, hreflang_id, 'html_head'::text FROM hreflang_html_head
                                       UNION ALL SELECT url_id, href_url_id, hreflang_id, 'sitemap'::text FROM hreflang_sitemap) e
                                 JOIN urls hu ON hu.id = e.href_url_id JOIN hreflang_languages h ON h.id = e.hreflang_id
                                 WHERE e.url_id = p.url_id), '[]'::jsonb),
                       COALESCE((SELECT jsonb_agg(jsonb_build_object(
                           'vendor', av.vendor, 'category', av.category,
                           'identifier', pah.identifier, 'evidence_type', pah.evidence_type,
                           'evidence_snippet', pah.evidence_snippet,
                           'confidence', pah.confidence
                       ))
                       FROM page_analytics_hits pah
                       JOIN analytics_vendors av ON av.id = pah.vendor_id
                       WHERE pah.page_id = p.id), '[]'::jsonb),
                       u.variant_kind
                FROM pages p
                JOIN urls u ON u.id = p.url_id
                LEFT JOIN page_metadata pm ON pm.url_id = p.url_id
                LEFT JOIN content c ON c.url_id = p.url_id
                LEFT JOIN meta_descriptions md ON md.id = c.meta_description_id
                LEFT JOIN html_languages hl ON hl.id = c.html_lang_id
                LEFT JOIN indexability ix ON ix.url_id = p.url_id
                ON CONFLICT (run_id, url_id) DO NOTHING
                """
                    )
                    # A pre-095 database may already have AMP labels on its
                    # mutable URL identity. Carry them into the one-time legacy
                    # projection so the snapshot-backed reader keeps the
                    # existing exclusion result.
                    await conn.execute(
                        """
                UPDATE page_run_snapshots snapshot
                SET variant_kind = urls.variant_kind
                FROM urls
                WHERE snapshot.run_id = 'legacy'
                  AND snapshot.url_id = urls.id
                  AND snapshot.variant_kind IS NULL
                  AND urls.variant_kind IS NOT NULL
                """
                    )
                    await conn.execute(
                        """
                INSERT INTO run_intent_signatures
                    (run_id, url_id, main_text_compressed, extraction_method, signal_confidence, signature_hash, signature_model_input)
                SELECT 'legacy', url_id, main_text_compressed, extraction_method, signal_confidence, signature_hash, signature_model_input
                FROM intent_signatures ON CONFLICT (run_id, url_id) DO NOTHING
                """
                    )
                    await conn.execute(
                        """
                INSERT INTO run_page_embeddings (run_id, url_id, embedding_json, model, text_length, signature_hash, dim)
                SELECT 'legacy', url_id, embedding_json, model, text_length, signature_hash, dim
                FROM page_embeddings ON CONFLICT (run_id, url_id) DO NOTHING
                """
                    )

    async def initialize_comparison_views(self) -> None:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            for statement in COMPARISON_VIEW_STATEMENTS:
                await conn.execute(statement)

    async def create_crawl_run(
        self,
        run_id: str,
        *,
        seed_urls: Sequence[str],
        config_hash: str,
        config: dict[str, object],
        status: str = "running",
        mode: str = "open",
    ) -> None:
        await self.connect()
        assert self.pool is not None
        now = int(time.time())
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                """
                INSERT INTO crawl_runs (
                    run_id, mode, status, seed_urls_json, config_hash, config_json, created_at, updated_at
                )
                VALUES ($1, $7, $2, $3, $4, $5, $6, $6)
                ON CONFLICT (run_id) DO NOTHING
                """,
                run_id,
                status,
                json.dumps(list(seed_urls), sort_keys=True),
                config_hash,
                json.dumps(config, sort_keys=True),
                now,
                mode,
            )
        if result.split()[-1] == "0":
            raise ValueError(f"crawl run already exists: {run_id}")
        self.set_active_crawl_run(run_id)

    async def get_crawl_run(self, run_id: str) -> CrawlRunRecord | None:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT run_id, mode, status, seed_urls_json, config_hash, config_json, created_at, updated_at
                FROM crawl_runs
                WHERE run_id = $1
                """,
                run_id,
            )
        if row is None:
            return None
        try:
            seed_urls = json.loads(str(row["seed_urls_json"]))
        except json.JSONDecodeError:
            seed_urls = []
        try:
            config = json.loads(str(row["config_json"]))
        except json.JSONDecodeError:
            config = {}
        return {
            "run_id": str(row["run_id"]),
            "mode": str(row["mode"]),
            "status": str(row["status"]),
            "seed_urls": [str(seed) for seed in seed_urls] if isinstance(seed_urls, list) else [],
            "config_hash": str(row["config_hash"]),
            "config": config if isinstance(config, dict) else {},
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    async def resolve_reporting_run_id(self, requested: str | None = None) -> str:
        """Choose a report/enrichment run without guessing across histories.

        An explicit id always wins.  With exactly one run (including a migrated
        legacy database) it is ergonomic to omit the flag; multiple runs are
        intentionally an error so no command quietly reports a mixed or
        newest-only state.
        """
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            if requested:
                exists = await conn.fetchval("SELECT 1 FROM crawl_runs WHERE run_id = $1", requested)
                if not exists:
                    raise ValueError(f"crawl run not found: {requested}")
                return requested
            rows = await conn.fetch("SELECT run_id FROM crawl_runs ORDER BY created_at, run_id")
        if len(rows) == 1:
            return str(rows[0]["run_id"])
        if not rows:
            raise ValueError("no crawl runs found")
        raise ValueError("multiple crawl runs exist; pass --crawl-run-id to select one")

    async def persist_language_probe_evidence(
        self, run_id: str, records: list[dict[str, object]], *, session_id: str
    ) -> None:
        """Persist a bounded language-probe session without touching crawl state."""
        await self.connect()
        assert self.pool is not None
        coverage = next((row for row in records if row.get("record_type") == "coverage"), {})
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                exists = await conn.fetchval("SELECT 1 FROM crawl_runs WHERE run_id = $1", run_id)
                if exists is None:
                    raise ValueError(f"crawl run not found: {run_id}")
                await conn.execute(
                    """
                    INSERT INTO language_probe_sessions (session_id, run_id, created_at, record_count, coverage_json)
                    VALUES ($1, $2, EXTRACT(EPOCH FROM NOW())::INTEGER, $3, $4::jsonb)
                    """,
                    session_id,
                    run_id,
                    len(records),
                    json.dumps(coverage, sort_keys=True, default=str),
                )
                await conn.executemany(
                    """
                    INSERT INTO language_probe_records (session_id, record_order, record_type, evidence_json)
                    VALUES ($1, $2, $3, $4::jsonb)
                    """,
                    [
                        (
                            session_id,
                            order,
                            str(record.get("record_type", "observation")),
                            json.dumps(record, sort_keys=True, default=str),
                        )
                        for order, record in enumerate(records)
                    ],
                )

    async def latest_language_probe_evidence(self, run_id: str) -> list[dict[str, object]]:
        """Return the latest persisted session for exactly one crawl run."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            exists = await conn.fetchval("SELECT to_regclass('language_probe_sessions') IS NOT NULL")
            if not exists:
                return []
            rows = await conn.fetch(
                """
                SELECT record.evidence_json
                FROM language_probe_sessions session
                JOIN language_probe_records record ON record.session_id = session.session_id
                WHERE session.run_id = $1
                  AND session.session_id = (
                    SELECT session_id FROM language_probe_sessions
                    WHERE run_id = $1 ORDER BY session_order DESC LIMIT 1
                  )
                ORDER BY record.record_order
                """,
                run_id,
            )
        return [_language_probe_evidence_row(row["evidence_json"]) for row in rows]

    async def fetch_render_comparison_candidates(self, *, run_id: str) -> list[RenderComparisonCandidate]:
        """Return only stored, successful HTML snapshots from one crawl run.

        Stored HTML is selection evidence only: callers must still perform a
        fresh same-navigation comparison, never compare this historical body
        with a current DOM.
        """
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT u.url, s.html_lang
                FROM page_run_snapshots s
                JOIN urls u ON u.id = s.url_id
                WHERE s.run_id = $1
                  AND s.final_status_code BETWEEN 200 AND 299
                  AND s.html_compressed IS NOT NULL
                  AND s.challenge IS NULL
                  AND s.skip_reason IS NULL
                ORDER BY u.url
                """,
                run_id,
            )
        return [
            {"url": str(row["url"]), "html_lang": str(row["html_lang"]) if row["html_lang"] else None} for row in rows
        ]

    async def persist_render_comparison_session(
        self,
        *,
        source_crawl_run_id: str | None,
        schema_version: str,
        ruleset_version: str,
        input_metadata: dict[str, object],
        summary: dict[str, object],
        results: list[dict[str, object]],
    ) -> int:
        """Persist bounded redacted render-parity evidence and typed findings."""
        await self.connect()
        assert self.pool is not None
        digest = CorrelationDigest.for_run(source_crawl_run_id or "")
        safe_input = _redact_render_comparison_evidence(input_metadata, digest)
        safe_summary = _redact_render_comparison_evidence(summary, digest)
        safe_results = _redact_render_comparison_evidence(results, digest)
        assert isinstance(safe_input, dict)
        assert isinstance(safe_summary, dict)
        assert isinstance(safe_results, list)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                session_id = await conn.fetchval(
                    """
                    INSERT INTO render_comparison_sessions
                        (source_crawl_run_id, schema_version, ruleset_version, input_json, summary_json)
                    VALUES ($1, $2, $3, $4::jsonb, $5::jsonb)
                    RETURNING id
                    """,
                    source_crawl_run_id,
                    schema_version,
                    ruleset_version,
                    json.dumps(safe_input, ensure_ascii=False),
                    json.dumps(safe_summary, ensure_ascii=False),
                )
                for ordinal, result in enumerate(safe_results):
                    assert isinstance(result, dict)
                    evidence = {key: value for key, value in result.items() if key != "findings"}
                    result_id = await conn.fetchval(
                        """
                        INSERT INTO render_comparison_results
                            (session_id, result_ordinal, url, state, state_reason, primary_summary, observed_at, evidence_json)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
                        RETURNING id
                        """,
                        session_id,
                        ordinal,
                        str(result["url"]),
                        str(result["state"]),
                        str(result.get("state_reason")) if result.get("state_reason") is not None else None,
                        str(result["primary_summary"]),
                        str(result.get("observed_at")) if result.get("observed_at") is not None else None,
                        json.dumps(evidence, ensure_ascii=False),
                    )
                    findings = cast("list[dict[str, object]]", result.get("findings", []))
                    if findings:
                        await conn.executemany(
                            """
                            INSERT INTO render_comparison_findings
                                (result_id, finding_ordinal, code, severity, field, evidence_json)
                            VALUES ($1, $2, $3, $4, $5, $6::jsonb)
                            """,
                            [
                                (
                                    result_id,
                                    finding_ordinal,
                                    str(finding["code"]),
                                    str(finding["severity"]),
                                    str(finding["field"]),
                                    json.dumps(finding, ensure_ascii=False),
                                )
                                for finding_ordinal, finding in enumerate(findings)
                            ],
                        )
        return int(session_id)

    async def record_session_observation(
        self, run_id: str, session_id: str, event: str, payload: dict[str, object]
    ) -> None:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO crawl_session_observations (run_id, session_id, event, observed_at, payload_json) VALUES ($1, $2, $3, $4, $5)",
                run_id,
                session_id,
                event,
                int(time.time()),
                json.dumps(payload, sort_keys=True),
            )

    async def update_crawl_run_status(self, run_id: str, status: str) -> None:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE crawl_runs
                SET status = $2,
                    updated_at = $3
                WHERE run_id = $1
                """,
                run_id,
                status,
                int(time.time()),
            )

    async def update_crawl_run_config(self, run_id: str, config: dict[str, object]) -> None:
        """Replace a run's recorded config (not its hash): collector bookkeeping only."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE crawl_runs SET config_json = $2, updated_at = $3 WHERE run_id = $1",
                run_id,
                json.dumps(config, sort_keys=True),
                int(time.time()),
            )

    async def save_metadata(self, key: str, value: dict[str, object]) -> None:
        await self.connect()
        assert self.pool is not None
        run_id = self.active_run_id
        metadata_key = key if run_id == DEFAULT_CRAWL_RUN_ID else f"{run_id}:{key}"
        value = {**value, "run_id": run_id}
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO crawl_metadata (key, run_id, value_json, updated_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (key) DO UPDATE
                SET value_json = EXCLUDED.value_json,
                    run_id = EXCLUDED.run_id,
                    updated_at = EXCLUDED.updated_at
                """,
                metadata_key,
                run_id,
                json.dumps(value, sort_keys=True),
                int(time.time()),
            )

    async def _get_or_create_url(
        self,
        conn: asyncpg.Connection,
        url: str,
        *,
        kind: str = "html",
        classification: str = "internal",
        is_from_hreflang: bool = False,
    ) -> int:
        query = """
            INSERT INTO urls (url, kind, classification, is_from_hreflang)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (url) DO UPDATE
            SET kind = EXCLUDED.kind,
                classification = EXCLUDED.classification,
                is_from_hreflang = urls.is_from_hreflang OR EXCLUDED.is_from_hreflang
            RETURNING id
        """
        row = await conn.fetchrow(query, url, kind, classification, is_from_hreflang)
        return int(row["id"])

    async def _get_or_create_lookup(self, conn: asyncpg.Connection, table: str, column: str, value: str) -> int:
        row = await conn.fetchrow(
            f"""
            INSERT INTO {table} ({column})
            VALUES ($1)
            ON CONFLICT ({column}) DO UPDATE SET {column} = EXCLUDED.{column}
            RETURNING id
            """,
            value,
        )
        return int(row["id"])

    async def _bulk_get_or_create_urls(self, conn: asyncpg.Connection, urls: list[str]) -> dict[str, int]:
        if not urls:
            return {}
        # Sorted (not just deduped) so the INSERT acquires `urls` row locks in a
        # stable order across concurrent transactions — prevents deadlocks when
        # multiple workers bulk-resolve overlapping URL sets (e.g. sitemap +
        # link discovery enqueueing the same catalog).
        unique_urls = sorted(set(urls))
        rows = await conn.fetch(
            """
            WITH input_urls AS (
                SELECT unnest($1::text[]) AS url
            ),
            inserted AS (
                INSERT INTO urls (url, kind, classification)
                SELECT url, 'html', 'internal' FROM input_urls
                ON CONFLICT (url) DO NOTHING
                RETURNING id, url
            )
            SELECT id, url FROM inserted
            UNION ALL
            SELECT u.id, u.url FROM urls u
            JOIN input_urls i ON u.url = i.url
            """,
            unique_urls,
        )
        return {str(r["url"]): int(r["id"]) for r in rows}

    async def _bulk_get_or_create_lookups(
        self, conn: asyncpg.Connection, table: str, column: str, values: list[str]
    ) -> dict[str, int]:
        if not values:
            return {}
        # Sorted (not just deduped) so concurrent transactions bulk-inserting
        # overlapping values (e.g. shared nav anchor texts/xpaths across pages)
        # acquire row locks in the same order — mirrors the fix in
        # _bulk_get_or_create_urls, which prevents DeadlockDetectedError.
        unique_values = sorted(set(values))
        rows = await conn.fetch(
            f"""
            WITH input_vals AS (
                SELECT unnest($1::text[]) AS val
            ),
            inserted AS (
                INSERT INTO {table} ({column})
                SELECT val FROM input_vals
                ON CONFLICT ({column}) DO NOTHING
                RETURNING id, {column} AS val
            )
            SELECT id, val FROM inserted
            UNION ALL
            SELECT t.id, t.{column} AS val FROM {table} t
            JOIN input_vals i ON t.{column} = i.val
            """,
            unique_values,
        )
        return {str(r["val"]): int(r["id"]) for r in rows}

    async def _retry_on_deadlock(self, op, *args, _attempts: int = 8, **kwargs):
        """Run an async store operation, retrying on Postgres deadlock /
        serialization failures with exponential backoff.

        Concurrent crawl workers upserting overlapping `urls` / `frontier` rows
        can deadlock even with deterministic lock ordering. Every wrapped op is
        a single self-contained transaction whose statements are idempotent
        (ON CONFLICT DO NOTHING / DO UPDATE), so re-running it is safe.
        """
        for attempt in range(_attempts):
            try:
                return await op(*args, **kwargs)
            except (asyncpg.DeadlockDetectedError, asyncpg.SerializationError):
                if attempt + 1 >= _attempts:
                    raise
                await asyncio.sleep(0.05 * (2**attempt))

    async def enqueue_frontier(
        self,
        frontier_data: Sequence[tuple[str, int, str | None, float | None] | tuple[str, int, str | None]],
        *,
        source: str | None = None,
        source_detail: str | None = None,
        run_id: str | None = None,
    ) -> int:
        """Lifted in shape from WIP batch_enqueue_frontier, narrowed to asyncpg only."""
        if not frontier_data:
            return 0

        await self.connect()
        assert self.pool is not None
        return await self._retry_on_deadlock(
            self._enqueue_frontier_once,
            frontier_data,
            source=source,
            source_detail=source_detail,
            run_id=self._resolve_run_id(run_id),
        )

    async def _enqueue_frontier_once(
        self,
        frontier_data: Sequence[tuple[str, int, str | None, float | None] | tuple[str, int, str | None]],
        *,
        source: str | None = None,
        source_detail: str | None = None,
        run_id: str | None = None,
    ) -> int:
        assert self.pool is not None
        resolved_run_id = self._resolve_run_id(run_id)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                urls_to_resolve: list[str] = []
                for item in frontier_data:
                    child_url = item[0]
                    parent_url = item[2] if len(item) > 2 else None
                    urls_to_resolve.append(child_url)
                    if parent_url:
                        urls_to_resolve.append(parent_url)

                # Resolve all URLs in ONE sorted, set-based statement rather than
                # a loop of individual INSERT ... ON CONFLICT upserts. The loop
                # form holds row locks across many statements and still deadlocks
                # under heavy concurrency (overlapping facet URLs from multiple
                # workers); _bulk_get_or_create_urls sorts internally and resolves
                # them in a single round-trip, which removes the interleaving.
                url_to_id = await self._bulk_get_or_create_urls(conn, urls_to_resolve)

                child_ids = [url_to_id[item[0]] for item in frontier_data]
                existing_rows = await conn.fetch(
                    """
                    SELECT url_id, status
                    FROM frontier
                    WHERE run_id = $1 AND url_id = ANY($2::int[])
                    """,
                    resolved_run_id,
                    child_ids,
                )
                existing_ids = {int(row["url_id"]) for row in existing_rows}
                filtered = [item for item in frontier_data if url_to_id[item[0]] not in existing_ids]
                if source:
                    # A URL may already be queued when it is found through a
                    # second channel. Preserve that channel's evidence too.
                    await self._insert_source_rows(
                        conn,
                        [(url_to_id[item[0]], source, source_detail) for item in frontier_data],
                        run_id=resolved_run_id,
                    )
                if not filtered:
                    return 0

                current_time = int(time.time())
                batch_data = []
                discovery_kind = (
                    "speculative" if source_detail in {"javascript_candidate", "css_candidate"} else "standard"
                )
                for item in filtered:
                    child_url, depth, parent_url = item[0], item[1], item[2]
                    priority_score = float(item[3]) if len(item) > 3 and item[3] is not None else 0.0
                    batch_data.append(
                        (
                            resolved_run_id,
                            url_to_id[child_url],
                            depth,
                            url_to_id[parent_url] if parent_url else None,
                            "queued",
                            discovery_kind,
                            current_time,
                            current_time,
                            priority_score,
                            0.5,
                            0,
                            1.0,
                            0,
                            0,
                            0,
                        )
                    )

                await conn.executemany(
                    """
                    INSERT INTO frontier (
                        run_id, url_id, depth, parent_id, status, discovery_kind, enqueued_at, updated_at,
                        priority_score, sitemap_priority, inlinks_count, content_type_score, reset_count,
                        retry_count, retry_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                    ON CONFLICT (run_id, url_id) DO NOTHING
                    """,
                    batch_data,
                )
                return len(batch_data)

    async def frontier_speculative_outstanding_counts(self, *, run_id: str | None = None) -> dict[str, int]:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT u.url
                FROM frontier f
                JOIN urls u ON u.id = f.url_id
                WHERE f.run_id = $1
                  AND f.status IN ('queued', 'pending')
                  AND f.discovery_kind = 'speculative'
                """,
                self._resolve_run_id(run_id),
            )
        counts: dict[str, int] = {}
        for row in rows:
            host = urlparse(str(row["url"])).netloc.lower()
            counts[host] = counts.get(host, 0) + 1
        return counts

    async def frontier_next_batch(
        self, batch_size: int, *, run_id: str | None = None
    ) -> list[tuple[str, int, str | None, int]]:
        """Lifted from WIP frontier_next_batch: atomically claim queued URLs as pending."""
        await self.connect()
        assert self.pool is not None
        resolved_run_id = self._resolve_run_id(run_id)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                rows = await conn.fetch(
                    """
                    SELECT f.url_id, u.url, f.depth, p.url AS parent_url, f.retry_count
                    FROM frontier f
                    JOIN urls u ON f.url_id = u.id
                    LEFT JOIN urls p ON f.parent_id = p.id
                    WHERE f.run_id = $2 AND f.status = 'queued' AND f.retry_at <= $3
                    ORDER BY f.priority_score DESC, f.enqueued_at ASC
                    LIMIT $1
                    FOR UPDATE OF f SKIP LOCKED
                    """,
                    batch_size * 2,
                    resolved_run_id,
                    int(time.time()),
                )
                if not rows:
                    return []

                unique_rows: list[asyncpg.Record] = []
                seen_urls: set[str] = set()
                for row in rows:
                    url = str(row["url"])
                    if url in seen_urls:
                        continue
                    seen_urls.add(url)
                    unique_rows.append(row)
                    if len(unique_rows) >= batch_size:
                        break

                claimed_ids = [int(row["url_id"]) for row in unique_rows]
                await conn.execute(
                    """
                    UPDATE frontier
                    SET status = 'pending', updated_at = $1
                    WHERE run_id = $2 AND url_id = ANY($3::int[])
                    """,
                    int(time.time()),
                    resolved_run_id,
                    claimed_ids,
                )
                return [
                    (
                        str(row["url"]),
                        int(row["depth"]),
                        str(row["parent_url"]) if row["parent_url"] else None,
                        int(row["retry_count"] or 0),
                    )
                    for row in unique_rows
                ]

    async def frontier_mark_retry(
        self, url: str, retry_count: int, delay_seconds: float, *, run_id: str | None = None
    ) -> None:
        await self.connect()
        assert self.pool is not None
        resolved_run_id = self._resolve_run_id(run_id)
        async with self.pool.acquire() as conn:
            url_id = await self._get_or_create_url(conn, url)
            retry_at = int(time.time() + max(0.0, delay_seconds))
            await conn.execute(
                """
                UPDATE frontier
                SET status = 'queued',
                    retry_count = $2,
                    retry_at = $3,
                    updated_at = $4
                WHERE run_id = $5 AND url_id = $1
                """,
                url_id,
                retry_count,
                retry_at,
                int(time.time()),
                resolved_run_id,
            )

    async def frontier_mark_done(self, urls: list[str], *, run_id: str | None = None) -> None:
        if not urls:
            return

        await self.connect()
        assert self.pool is not None
        resolved_run_id = self._resolve_run_id(run_id)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                url_ids = [await self._get_or_create_url(conn, url) for url in urls]
                current_time = int(time.time())
                await conn.execute(
                    """
                    INSERT INTO frontier (
                        run_id, url_id, depth, status, enqueued_at, updated_at,
                        priority_score, reset_count
                    )
                    SELECT $2, ids.url_id, 0, 'done', $1, $1, 0.0, 0
                    FROM UNNEST($3::int[]) AS ids(url_id)
                    ON CONFLICT (run_id, url_id) DO UPDATE
                    SET status = 'done',
                        updated_at = EXCLUDED.updated_at,
                        reset_count = 0,
                        retry_count = 0,
                        retry_at = 0
                    WHERE frontier.status IN ('pending', 'queued')
                    """,
                    current_time,
                    resolved_run_id,
                    url_ids,
                )

    async def frontier_reset_pending_to_queued(self, urls: list[str], *, run_id: str | None = None) -> None:
        if not urls:
            return
        await self.connect()
        assert self.pool is not None
        resolved_run_id = self._resolve_run_id(run_id)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                url_ids = [await self._get_or_create_url(conn, url) for url in urls]
                await conn.execute(
                    """
                    UPDATE frontier
                    SET status = 'queued', updated_at = $1
                    WHERE run_id = $2 AND url_id = ANY($3::int[]) AND status = 'pending'
                    """,
                    int(time.time()),
                    resolved_run_id,
                    url_ids,
                )

    async def frontier_reset_all_pending_to_queued(self, *, run_id: str | None = None) -> int:
        await self.connect()
        assert self.pool is not None
        resolved_run_id = self._resolve_run_id(run_id)
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE frontier
                SET status = 'queued', updated_at = $1, reset_count = reset_count + 1
                WHERE run_id = $2 AND status = 'pending'
                """,
                int(time.time()),
                resolved_run_id,
            )
        return int(result.split()[-1])

    async def _insert_source_rows(
        self,
        conn: asyncpg.Connection,
        rows: Sequence[tuple[int, str, str | None]],
        *,
        run_id: str,
    ) -> None:
        """Record source evidence globally and for one selected crawl run.

        Identity-level provenance remains available to existing consumers in
        ``url_sources``. The GUI reads ``run_url_sources`` so a later crawl
        cannot make an earlier run appear to have used a source it never saw.
        """
        if not rows:
            return
        ordered = sorted(set(rows), key=lambda row: (row[0], row[1], row[2] or ""))
        await conn.executemany(
            """
            INSERT INTO url_sources (url_id, source, detail)
            VALUES ($1, $2, $3)
            ON CONFLICT (url_id, source, detail_key) DO NOTHING
            """,
            ordered,
        )
        # Library callers can make a one-off request without creating a crawl
        # run. Keep its global provenance, while deliberately avoiding a made-up
        # run just to satisfy this run-scoped table's foreign key.
        await conn.executemany(
            """
            INSERT INTO run_url_sources (run_id, url_id, source, detail)
            SELECT $1, $2, $3, $4
            WHERE EXISTS (SELECT 1 FROM crawl_runs WHERE run_id = $1)
            ON CONFLICT (run_id, url_id, source, detail_key) DO NOTHING
            """,
            [(run_id, url_id, source, detail) for url_id, source, detail in ordered],
        )

    async def record_source(self, url_id: int, source: str, detail: str | None = None) -> None:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await self._insert_source_rows(conn, [(url_id, source, detail)], run_id=self.active_run_id)

    async def record_source_by_url(self, url: str, source: str, detail: str | None = None) -> None:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            url_id = await self._get_or_create_url(conn, url)
            await self._insert_source_rows(conn, [(url_id, source, detail)], run_id=self.active_run_id)

    async def record_sources_bulk(
        self,
        url_detail_pairs: list[tuple[str, str | None]],
        source: str,
    ) -> None:
        """Bulk-record url_sources rows using a single connection and executemany.

        *url_detail_pairs* is a list of (url, detail_or_None).  Duplicate
        (url_id, source, detail_key) combos are silently skipped via ON CONFLICT.
        """
        if not url_detail_pairs:
            return
        await self.connect()
        assert self.pool is not None
        await self._retry_on_deadlock(self._record_sources_bulk_once, url_detail_pairs, source)

    async def _record_sources_bulk_once(
        self,
        url_detail_pairs: list[tuple[str, str | None]],
        source: str,
    ) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            urls = [u for u, _ in url_detail_pairs]
            url_id_map = await self._bulk_get_or_create_urls(conn, urls)
            rows = [(url_id_map[url], source, detail) for url, detail in url_detail_pairs if url in url_id_map]
            # Same global + run-scoped write as record_source; it sorts by
            # url_id so concurrent inserts lock rows in a consistent order.
            await self._insert_source_rows(conn, rows, run_id=self.active_run_id)

    async def persist_sitemap_hreflang_bulk(
        self,
        page_hreflang_pairs: list[tuple[str, list]],
    ) -> None:
        """Persist sitemap-derived hreflang rows in a single bulk operation.

        *page_hreflang_pairs* is a list of (page_url, hreflang_links) where
        each hreflang_links item has .hreflang (language code) and .href.
        Uses bulk upserts to avoid N+1 round-trips (ticket-065).
        """
        if not page_hreflang_pairs:
            return
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            # Collect all distinct URLs and language codes for bulk upsert.
            page_urls = [u for u, _ in page_hreflang_pairs]
            href_urls = [link.href for _, links in page_hreflang_pairs for link in links]
            lang_codes = [link.hreflang for _, links in page_hreflang_pairs for link in links]

            all_urls = list(dict.fromkeys(page_urls + href_urls))
            url_id_map = await self._bulk_get_or_create_urls(conn, all_urls)
            lang_id_map = await self._bulk_get_or_create_lookups(
                conn, "hreflang_languages", "language_code", list(dict.fromkeys(lang_codes))
            )

            rows = []
            for page_url, links in page_hreflang_pairs:
                page_url_id = url_id_map.get(page_url)
                if page_url_id is None:
                    continue
                for link in links:
                    href_url_id = url_id_map.get(link.href)
                    lang_id = lang_id_map.get(link.hreflang)
                    if href_url_id is None or lang_id is None:
                        continue
                    rows.append((page_url_id, lang_id, href_url_id))

            if rows:
                await conn.executemany(
                    """
                    INSERT INTO hreflang_sitemap (url_id, hreflang_id, href_url_id)
                    VALUES ($1, $2, $3)
                    ON CONFLICT DO NOTHING
                    """,
                    rows,
                )

    async def urls_fetched_since(self, urls: list[str], cutoff_epoch: int) -> set[str]:
        """Return the subset of *urls* already fetched successfully (HTTP 200)
        at or after *cutoff_epoch* — the staleness filter for --refresh-days
        (ticket 080)."""
        if not urls:
            return set()
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT u.url
                FROM urls u
                JOIN page_metadata pm ON pm.url_id = u.id
                WHERE u.url = ANY($1::text[])
                  AND pm.final_status_code = 200
                  AND pm.fetched_at IS NOT NULL
                  AND pm.fetched_at >= $2
                """,
                urls,
                cutoff_epoch,
            )
        return {str(row["url"]) for row in rows}

    async def urls_with_source(self, source: str) -> list[str]:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT u.url
                FROM urls u
                JOIN url_sources us ON us.url_id = u.id
                WHERE us.source = $1
                ORDER BY u.url
                """,
                source,
            )
            return [str(row["url"]) for row in rows]

    async def simhash_neighbours(self, target: int, max_distance: int = 8) -> list[tuple[str, int]]:
        """Return URLs whose simhash is within Hamming distance of target."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT u.url, c.content_hash_simhash
                FROM content c
                JOIN urls u ON u.id = c.url_id
                WHERE c.content_hash_simhash IS NOT NULL
                """
            )
        results: list[tuple[str, int]] = []
        for row in rows:
            sim = row["content_hash_simhash"]
            if sim is None:
                continue
            try:
                sim_int = simhash_to_unsigned(int(sim))
            except (ValueError, TypeError):
                continue
            distance = bin(sim_int ^ int(target)).count("1")
            if distance <= max_distance:
                results.append((str(row["url"]), distance))
        results.sort(key=lambda x: x[1])
        return results

    async def frontier_stats(self, *, run_id: str | None = None) -> tuple[int, int, int]:
        await self.connect()
        assert self.pool is not None
        resolved_run_id = self._resolve_run_id(run_id)
        async with self.pool.acquire() as conn:
            queued = await conn.fetchval(
                "SELECT COUNT(*) FROM frontier WHERE run_id = $1 AND status = 'queued'", resolved_run_id
            )
            pending = await conn.fetchval(
                "SELECT COUNT(*) FROM frontier WHERE run_id = $1 AND status = 'pending'", resolved_run_id
            )
            done = await conn.fetchval(
                "SELECT COUNT(*) FROM frontier WHERE run_id = $1 AND status = 'done'", resolved_run_id
            )
        return int(queued or 0), int(pending or 0), int(done or 0)

    async def frontier_stats_all_runs(self) -> tuple[int, int, int]:
        """Explicit aggregate used by destructive-database reporting."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT status, COUNT(*) AS count FROM frontier GROUP BY status")
        counts = {str(r["status"]): int(r["count"]) for r in rows}
        return counts.get("queued", 0), counts.get("pending", 0), counts.get("done", 0)

    async def persist(self, result: CrawlResult) -> None:
        """Persist crawl result to database.

        Always stores page_metadata so we know the URL was fetched and what
        status it returned. Only stores content/extracted data when extraction
        succeeded (extracted is not None).

        IMPORTANT: When the final URL differs from the requested URL (e.g., JS
        redirect in Playwright), extracted data (canonical, hreflang, robots,
        content) is stored against the FINAL URL — the URL that actually served
        the content. The requested URL only gets page_metadata recording the
        redirect.
        """
        await self.connect()
        assert self.pool is not None
        await self._retry_on_deadlock(self._persist_once, result)

    async def _ensure_active_run_row(self, conn: asyncpg.Connection) -> None:
        """Guarantee ``crawl_runs`` holds a row for the active run id.

        Every run-scoped table carries a foreign key to ``crawl_runs``, so a row
        must exist before the first of them is written. Two situations reach
        persistence without one: ``truncate_crawl_tables`` intentionally clears
        ``crawl_runs`` as well, and a library caller may persist directly
        instead of going through ``CrawlEngine``. In both cases this recreates
        the compatibility run. When the engine already registered the real run,
        the conflict clause leaves that row untouched.
        """
        await conn.execute(
            """INSERT INTO crawl_runs (run_id, mode, status, seed_urls_json, config_hash, config_json, created_at, updated_at)
            VALUES ($1, 'open', 'legacy', '[]', '', '{}', EXTRACT(EPOCH FROM NOW())::INTEGER, EXTRACT(EPOCH FROM NOW())::INTEGER)
            ON CONFLICT (run_id) DO NOTHING""",
            self.active_run_id,
        )

    async def _clear_page_snapshot(
        self,
        conn: asyncpg.Connection,
        *,
        url_id: int,
        page_id: int | None,
    ) -> None:
        await conn.execute("DELETE FROM robots_directives WHERE url_id = $1", url_id)
        await conn.execute("DELETE FROM canonical_urls WHERE url_id = $1", url_id)
        await conn.execute("DELETE FROM hreflang_http_header WHERE url_id = $1", url_id)
        await conn.execute("DELETE FROM hreflang_html_head WHERE url_id = $1", url_id)
        await conn.execute("DELETE FROM hreflang_sitemap WHERE url_id = $1", url_id)
        await conn.execute("DELETE FROM page_schema_references WHERE url_id = $1", url_id)
        await conn.execute("DELETE FROM schema_data WHERE url_id = $1", url_id)
        await conn.execute("DELETE FROM internal_links WHERE source_url_id = $1", url_id)
        if page_id is not None:
            await conn.execute("DELETE FROM page_analytics_hits WHERE page_id = $1", page_id)

    async def _write_run_snapshot(
        self,
        conn: asyncpg.Connection,
        *,
        url_id: int,
        final_url_id: int,
        result: CrawlResult,
        html_blob: bytes | None = None,
        content_url: bool = False,
    ) -> None:
        """Store the immutable values observed for this URL in the active run.

        ``pages`` and friends deliberately stay latest-write-wins for existing
        callers.  This row is the historical source of truth: no reporting
        code is allowed to join mutable page/content/edge tables for a selected
        run (ticket 095).
        """
        extracted = result.extracted if content_url else None
        hreflang = []
        canonicals: list[str] = []
        canonical_evidence: list[dict[str, object]] = []
        robots: list[object] = []
        schema: list[object] = []
        links: list[dict[str, object]] = []
        images: list[dict[str, object]] = []
        indexability_evidence: list[dict[str, object]] | None = None
        analytics: list[dict[str, object]] = []
        if extracted is not None:
            canonicals = [u for u in (extracted.canonical, extracted.x_canonical) if u]
            canonical_evidence = list(extracted.canonical_evidence)
            hreflang = [
                {"href": link.href, "hreflang": link.hreflang, "source": link.source}
                for link in extracted.hreflang_links
                if link.href
            ]
            robots = [*extracted.meta_robots.raw, *extracted.x_robots_tag.raw]
            indexability_evidence = [
                {
                    "channel": item.channel,
                    "user_agent": item.user_agent,
                    "raw_value": item.raw_value,
                    "directives": item.directives,
                }
                for item in extracted.robots_directive_evidence
            ]
            schema = list(extracted.schema_data or [])
            links = [
                {
                    "href": link.href,
                    "original_href": link.original_href,
                    "anchor_text": link.anchor_text,
                    "xpath": link.xpath,
                    "is_image": link.is_image,
                    "fragment": link.fragment,
                    "url_parameters": link.url_parameters,
                    "rel": link.rel,
                    "discovery_source": "html_anchor",
                }
                for link in _snapshot_link_inventory(result)
                if link.href
            ]
            images = [
                {
                    "url": image.url,
                    "source": image.source,
                    "alt": image.alt,
                    "alt_present": image.alt_present,
                    "width": image.width,
                    "height": image.height,
                    "loading": image.loading,
                    "xpath": image.xpath,
                    "dimension_invalid": image.dimension_invalid,
                }
                for image in extracted.image_references
                if image.url
            ]
            detected = result.detected_analytics
            if detected is not None:
                analytics = [
                    {
                        "vendor": hit.vendor,
                        "category": hit.category,
                        "identifier": hit.identifier,
                        "evidence_type": hit.evidence_type,
                        "evidence_snippet": hit.evidence_snippet,
                        "confidence": hit.confidence,
                    }
                    for hit in detected.hits
                ]
        overall_indexable = (
            result.status == 200
            and extracted is not None
            and not extracted.meta_robots.noindex
            and not extracted.x_robots_tag.noindex
        )
        await self._ensure_active_run_row(conn)
        await conn.execute(
            """
            INSERT INTO page_run_snapshots (
                run_id, url_id, final_url_id, initial_status_code, final_status_code, fetched_at,
                headers_json, html_compressed, title, meta_description, h1_tags, h2_tags,
                word_count, html_lang, content_length, content_hash_sha256, content_hash_simhash,
                custom_data, html_meta_allows, http_header_allows, overall_indexable, challenge,
                skip_reason, content_extracted, ttfb_seconds, total_duration_seconds, lcp_ms, cls, inp_ms, canonical_urls_json, hreflang_json, robots_json, schema_json,
                links_json, images_json, analytics_json, indexability_evidence_json, amphtml_url, render_discovery_attempted,
                render_discovery_complete, render_discovery_skip_reason, redirect_chain_json, canonical_evidence_json,
                content_main_simhash, content_main_word_count
            ) VALUES (
                $1, $2, $3, $4, $5, EXTRACT(EPOCH FROM NOW())::INTEGER,
                $6::jsonb, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16,
                $17::jsonb, $18, $19, $20, $21, $22, $23, $24, $25, $26, $27, $28,
                $29::jsonb, $30::jsonb, $31::jsonb, $32::jsonb, $33::jsonb, $34::jsonb, $35::jsonb, $36::jsonb, $37, $38, $39, $40, $41::jsonb, $42::jsonb,
                $43, $44
            )
            ON CONFLICT (run_id, url_id) DO UPDATE SET
                final_url_id = EXCLUDED.final_url_id,
                initial_status_code = EXCLUDED.initial_status_code,
                final_status_code = EXCLUDED.final_status_code,
                fetched_at = EXCLUDED.fetched_at,
                headers_json = EXCLUDED.headers_json,
                html_compressed = EXCLUDED.html_compressed,
                title = EXCLUDED.title,
                meta_description = EXCLUDED.meta_description,
                h1_tags = EXCLUDED.h1_tags,
                h2_tags = EXCLUDED.h2_tags,
                word_count = EXCLUDED.word_count,
                html_lang = EXCLUDED.html_lang,
                content_length = EXCLUDED.content_length,
                content_hash_sha256 = EXCLUDED.content_hash_sha256,
                content_hash_simhash = EXCLUDED.content_hash_simhash,
                custom_data = EXCLUDED.custom_data,
                html_meta_allows = EXCLUDED.html_meta_allows,
                http_header_allows = EXCLUDED.http_header_allows,
                overall_indexable = EXCLUDED.overall_indexable,
                challenge = EXCLUDED.challenge,
                skip_reason = EXCLUDED.skip_reason,
                content_extracted = EXCLUDED.content_extracted,
                ttfb_seconds = EXCLUDED.ttfb_seconds,
                total_duration_seconds = EXCLUDED.total_duration_seconds,
                lcp_ms = EXCLUDED.lcp_ms,
                cls = EXCLUDED.cls,
                inp_ms = EXCLUDED.inp_ms,
                canonical_urls_json = EXCLUDED.canonical_urls_json,
                hreflang_json = EXCLUDED.hreflang_json,
                robots_json = EXCLUDED.robots_json,
                schema_json = EXCLUDED.schema_json,
                links_json = EXCLUDED.links_json,
                images_json = EXCLUDED.images_json,
                analytics_json = EXCLUDED.analytics_json
                , indexability_evidence_json = EXCLUDED.indexability_evidence_json
                , amphtml_url = EXCLUDED.amphtml_url
                , render_discovery_attempted = EXCLUDED.render_discovery_attempted
                , render_discovery_complete = EXCLUDED.render_discovery_complete
                , render_discovery_skip_reason = EXCLUDED.render_discovery_skip_reason
                , redirect_chain_json = EXCLUDED.redirect_chain_json
                , canonical_evidence_json = EXCLUDED.canonical_evidence_json
                , content_main_simhash = EXCLUDED.content_main_simhash
                , content_main_word_count = EXCLUDED.content_main_word_count
            """,
            self.active_run_id,
            url_id,
            final_url_id,
            (result.redirect_chain[0].get("status") if result.redirect_chain else result.status),
            result.status,
            json.dumps(result.headers, sort_keys=True),
            html_blob,
            extracted.title if extracted else None,
            extracted.meta_description if extracted else None,
            "\n".join(extracted.headings["h1"]) if extracted else None,
            "\n".join(extracted.headings["h2"]) if extracted else None,
            extracted.word_count if extracted else None,
            extracted.html_lang if extracted else None,
            len(result.raw_html or "") if extracted else None,
            result.content_hash_sha256 if extracted else None,
            simhash_to_signed(result.content_hash_simhash) if extracted else None,
            json.dumps(result.custom_data) if extracted and result.custom_data else None,
            (not extracted.meta_robots.noindex) if extracted else None,
            (not extracted.x_robots_tag.noindex) if extracted else None,
            overall_indexable if extracted else None,
            result.challenge,
            result.skip_reason,
            extracted is not None,
            result.ttfb_seconds,
            result.total_duration_seconds,
            result.lcp_ms,
            result.cls,
            result.inp_ms,
            json.dumps(canonicals),
            json.dumps(hreflang),
            json.dumps(robots),
            json.dumps(schema),
            json.dumps(links),
            json.dumps(images),
            json.dumps(analytics),
            json.dumps(indexability_evidence) if indexability_evidence is not None else None,
            extracted.amphtml if extracted else None,
            result.render_discovery_attempted,
            result.render_discovery_complete,
            result.render_discovery_skip_reason,
            json.dumps(result.redirect_chain),
            json.dumps(canonical_evidence),
            simhash_to_signed(result.content_main_simhash) if extracted else None,
            result.content_main_word_count if extracted else None,
        )

    async def _persist_once(self, result: CrawlResult) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # The run-scoped evidence tables written later in this
                # transaction all reference crawl_runs, and the candidate
                # tables are written before the page snapshot is, so the run
                # row has to exist first.
                await self._ensure_active_run_row(conn)
                # Pre-touch every `urls` row this transaction will create/update,
                # in sorted order, BEFORE doing per-URL work. This makes concurrent
                # persist() transactions acquire the shared `urls` row locks in the
                # same order, which is what prevents the DeadlockDetectedError seen
                # under multi-worker crawls (the later _get_or_create_url calls then
                # just re-lock rows this transaction already holds).
                prelock_urls = [result.requested_url, result.final_url]
                if result.extracted is not None:
                    if result.extracted.canonical:
                        prelock_urls.append(result.extracted.canonical)
                    if result.extracted.x_canonical:
                        prelock_urls.append(result.extracted.x_canonical)
                    if result.extracted.amphtml:
                        # ticket 103: the amphtml href gets a `urls` row too, so it
                        # MUST be folded into this same sorted bulk pre-lock rather
                        # than locked separately in _persist_amphtml, or concurrent
                        # persist() transactions can deadlock on the urls rows.
                        prelock_urls.append(result.extracted.amphtml)
                    prelock_urls.extend(link.href for link in result.extracted.hreflang_links if link.href)
                if result.discovered_links:
                    # Internal links are bulk-locked again later in
                    # _persist_internal_links; touching them here too means
                    # ALL url rows this transaction will ever lock go through
                    # one combined sorted bulk insert. Without this, two
                    # separate sorted-but-disjoint bulk calls (this one, then
                    # the internal-links one) can still deadlock against each
                    # other when their url sets overlap but are locked in two
                    # different statements.
                    prelock_urls.extend(link.href for link in result.discovered_links if link.href)
                await self._bulk_get_or_create_urls(conn, prelock_urls)

                requested_url_id = await self._get_or_create_url(conn, result.requested_url)
                final_url_id = await self._get_or_create_url(conn, result.final_url)

                # Always store page_metadata for the REQUESTED URL
                # so we know the fetch was attempted and where it landed.
                # Challenge/skip outcome columns let SQL consumers distinguish
                # bot-challenge interstitials from real content (ticket 089)
                # without overwriting a prior successful pages/content snapshot
                # when extracted is None.
                await conn.execute(
                    """
                    INSERT INTO page_metadata
                        (url_id, initial_status_code, final_status_code, final_url_id,
                         fetched_at, ttfb_seconds, total_duration_seconds, lcp_ms, cls, inp_ms,
                         challenge, skip_reason)
                    VALUES ($1, $2, $3, $4, EXTRACT(EPOCH FROM NOW())::INTEGER, $5, $6, $7, $8, $9, $10, $11)
                    ON CONFLICT (url_id) DO UPDATE
                    SET initial_status_code = EXCLUDED.initial_status_code,
                        final_status_code = EXCLUDED.final_status_code,
                        final_url_id = EXCLUDED.final_url_id,
                        fetched_at = EXCLUDED.fetched_at,
                        ttfb_seconds = EXCLUDED.ttfb_seconds,
                        total_duration_seconds = EXCLUDED.total_duration_seconds,
                        lcp_ms = EXCLUDED.lcp_ms,
                        cls = EXCLUDED.cls,
                        inp_ms = EXCLUDED.inp_ms,
                        challenge = EXCLUDED.challenge,
                        skip_reason = EXCLUDED.skip_reason
                    """,
                    requested_url_id,
                    result.status,
                    result.status,
                    final_url_id,
                    result.ttfb_seconds,
                    result.total_duration_seconds,
                    result.lcp_ms,
                    result.cls,
                    result.inp_ms,
                    result.challenge,
                    result.skip_reason,
                )

                if result.extracted is None:
                    # Fetch succeeded/failed but no extractable content (including
                    # unresolved bot challenges). page_metadata above retains the
                    # audit trail; pages/content/links from a prior successful
                    # crawl are left intact.
                    await self._write_run_snapshot(
                        conn,
                        url_id=requested_url_id,
                        final_url_id=final_url_id,
                        result=result,
                    )
                    return

                # Determine which URL should own the extracted content.
                # If final_url differs from requested_url (JS redirect), the
                # content was served by the final URL, so store against final_url.
                content_url_id = final_url_id if result.final_url != result.requested_url else requested_url_id

                # Also store page_metadata for the final URL if it's different
                # (so it has a metadata record even if never directly crawled)
                if content_url_id != requested_url_id:
                    await conn.execute(
                        """
                        INSERT INTO page_metadata
                            (url_id, initial_status_code, final_status_code, final_url_id, fetched_at,
                             challenge, skip_reason)
                        VALUES ($1, $2, $3, $4, EXTRACT(EPOCH FROM NOW())::INTEGER, $5, $6)
                        ON CONFLICT (url_id) DO UPDATE
                        SET initial_status_code = EXCLUDED.initial_status_code,
                            final_status_code = EXCLUDED.final_status_code,
                            final_url_id = EXCLUDED.final_url_id,
                            fetched_at = EXCLUDED.fetched_at,
                            challenge = EXCLUDED.challenge,
                            skip_reason = EXCLUDED.skip_reason
                        """,
                        content_url_id,
                        result.status,
                        result.status,
                        final_url_id,
                        result.challenge,
                        result.skip_reason,
                    )

                # Store full content against the URL that actually served it
                html_blob = None
                if self.store_html and result.raw_html:
                    html_blob = encode_html_for_storage(
                        result.raw_html,
                        compress=self.compress_html,
                    )
                page_id = await conn.fetchval(
                    """
                    INSERT INTO pages (url_id, headers_json, html_compressed)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (url_id) DO UPDATE
                    SET headers_json = EXCLUDED.headers_json,
                        html_compressed = EXCLUDED.html_compressed
                    RETURNING id
                    """,
                    content_url_id,
                    json.dumps(result.headers, sort_keys=True),
                    html_blob,
                )
                await self._clear_page_snapshot(
                    conn,
                    url_id=content_url_id,
                    page_id=int(page_id) if page_id is not None else None,
                )

                meta_description_id = None
                if result.extracted.meta_description:
                    meta_description_id = await self._get_or_create_lookup(
                        conn,
                        "meta_descriptions",
                        "description",
                        result.extracted.meta_description,
                    )

                html_lang_id = None
                if result.extracted.html_lang:
                    html_lang_id = await self._get_or_create_lookup(
                        conn,
                        "html_languages",
                        "language_code",
                        result.extracted.html_lang,
                    )

                await conn.execute(
                    """
                    INSERT INTO content (
                        url_id, title, meta_description_id, h1_tags, h2_tags, word_count, html_lang_id, content_length
                        , content_hash_sha256, content_hash_simhash, custom_data
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb)
                    ON CONFLICT (url_id) DO UPDATE
                    SET title = EXCLUDED.title,
                        meta_description_id = EXCLUDED.meta_description_id,
                        h1_tags = EXCLUDED.h1_tags,
                        h2_tags = EXCLUDED.h2_tags,
                        word_count = EXCLUDED.word_count,
                        html_lang_id = EXCLUDED.html_lang_id,
                        content_length = EXCLUDED.content_length,
                        content_hash_sha256 = EXCLUDED.content_hash_sha256,
                        content_hash_simhash = EXCLUDED.content_hash_simhash,
                        custom_data = EXCLUDED.custom_data
                    """,
                    content_url_id,
                    result.extracted.title,
                    meta_description_id,
                    "\n".join(result.extracted.headings["h1"]),
                    "\n".join(result.extracted.headings["h2"]),
                    result.extracted.word_count,
                    html_lang_id,
                    len(result.raw_html or ""),
                    result.content_hash_sha256,
                    simhash_to_signed(result.content_hash_simhash),
                    json.dumps(result.custom_data) if result.custom_data else None,
                )

                await self._persist_directives(conn, content_url_id, result)
                await self._persist_canonical(conn, content_url_id, result)
                await self._persist_amphtml(conn, content_url_id, result)
                await self._persist_hreflang(conn, content_url_id, result)
                if result.extracted.schema_data:
                    await self._persist_schema(conn, content_url_id, result.extracted.schema_data)
                if result.discovered_links:
                    await self._persist_internal_links(
                        conn,
                        content_url_id,
                        result.discovered_links,
                    )
                await self._persist_javascript_url_candidates(
                    conn,
                    content_url_id,
                    result.javascript_url_candidates,
                )
                await self._persist_css_url_candidates(
                    conn,
                    content_url_id,
                    result.css_url_candidates,
                )
                await self._persist_render_url_candidates(
                    conn,
                    content_url_id,
                    result.render_url_candidates,
                )
                if result.detected_analytics is not None and page_id is not None:
                    await self._persist_analytics(conn, int(page_id), result.detected_analytics)

                overall_indexable = (
                    result.status == 200
                    and not result.extracted.meta_robots.noindex
                    and not result.extracted.x_robots_tag.noindex
                )
                await conn.execute(
                    """
                    INSERT INTO indexability (url_id, html_meta_allows, http_header_allows, overall_indexable)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (url_id) DO UPDATE
                    SET html_meta_allows = EXCLUDED.html_meta_allows,
                        http_header_allows = EXCLUDED.http_header_allows,
                        overall_indexable = EXCLUDED.overall_indexable
                    """,
                    content_url_id,
                    not result.extracted.meta_robots.noindex,
                    not result.extracted.x_robots_tag.noindex,
                    overall_indexable,
                )
                await self._write_run_snapshot(
                    conn,
                    url_id=content_url_id,
                    final_url_id=final_url_id,
                    result=result,
                    html_blob=html_blob,
                    content_url=True,
                )
                if content_url_id != requested_url_id:
                    await self._write_run_snapshot(
                        conn,
                        url_id=requested_url_id,
                        final_url_id=final_url_id,
                        result=result,
                    )

    async def _persist_analytics(
        self,
        conn: asyncpg.Connection,
        page_id: int,
        detected: AnalyticsDetectionResult,
    ) -> None:
        """Persist analytics hits for a page inside the current transaction."""
        if not detected.hits:
            return

        # Seed vendors idempotently
        vendor_rows = [(hit.vendor, hit.category) for hit in detected.hits]
        await conn.executemany(
            """
            INSERT INTO analytics_vendors (vendor, category)
            VALUES ($1, $2)
            ON CONFLICT (vendor) DO NOTHING
            """,
            vendor_rows,
        )

        # Fetch vendor IDs
        vendor_names = [hit.vendor for hit in detected.hits]
        rows = await conn.fetch(
            "SELECT id, vendor FROM analytics_vendors WHERE vendor = ANY($1::text[])",
            vendor_names,
        )
        vendor_to_id = {str(r["vendor"]): int(r["id"]) for r in rows}

        batch = []
        for hit in detected.hits:
            vendor_id = vendor_to_id.get(hit.vendor)
            if vendor_id is None:
                continue
            batch.append(
                (
                    page_id,
                    vendor_id,
                    hit.identifier,
                    hit.evidence_type,
                    hit.evidence_snippet[:200],
                    hit.confidence,
                )
            )

        if batch:
            await conn.executemany(
                """
                INSERT INTO page_analytics_hits
                    (page_id, vendor_id, identifier, evidence_type, evidence_snippet, confidence)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT DO NOTHING
                """,
                batch,
            )

    async def _persist_directives(self, conn: asyncpg.Connection, url_id: int, result: CrawlResult) -> None:
        assert result.extracted is not None
        sources = {
            "html_meta": result.extracted.meta_robots.raw,
            "http_header": result.extracted.x_robots_tag.raw,
        }
        for source, directives in sources.items():
            for directive in directives:
                directive_id = await self._get_or_create_lookup(
                    conn,
                    "robots_directive_strings",
                    "directive",
                    directive,
                )
                await conn.execute(
                    """
                    INSERT INTO robots_directives (url_id, source, directive_id, value)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT DO NOTHING
                    """,
                    url_id,
                    source,
                    directive_id,
                    directive,
                )

    async def _persist_canonical(self, conn: asyncpg.Connection, url_id: int, result: CrawlResult) -> None:
        assert result.extracted is not None
        mappings = [
            ("html_head", result.extracted.canonical),
            ("http_header", result.extracted.x_canonical),
        ]
        for source, canonical_url in mappings:
            if not canonical_url:
                continue
            canonical_url_id = await self._get_or_create_url(conn, canonical_url)
            await conn.execute(
                """
                INSERT INTO canonical_urls (url_id, canonical_url_id, source)
                VALUES ($1, $2, $3)
                ON CONFLICT DO NOTHING
                """,
                url_id,
                canonical_url_id,
                source,
            )

    async def _persist_amphtml(self, conn: asyncpg.Connection, url_id: int, result: CrawlResult) -> None:
        """Persist the <link rel="amphtml"> edge (ticket 103), mirroring
        :meth:`_persist_canonical`.  The amphtml href already went through the
        sorted bulk pre-lock in _persist_once, so _get_or_create_url here just
        re-locks a row this transaction already holds."""
        assert result.extracted is not None
        amphtml_url = result.extracted.amphtml
        if not amphtml_url:
            return
        amphtml_url_id = await self._get_or_create_url(conn, amphtml_url)
        await conn.execute(
            """
            INSERT INTO amphtml_urls (url_id, amphtml_url_id, source)
            VALUES ($1, $2, 'html_head')
            ON CONFLICT DO NOTHING
            """,
            url_id,
            amphtml_url_id,
        )

    async def _persist_hreflang(self, conn: asyncpg.Connection, url_id: int, result: CrawlResult) -> None:
        assert result.extracted is not None
        for link in result.extracted.hreflang_links:
            hreflang_id = await self._get_or_create_lookup(
                conn,
                "hreflang_languages",
                "language_code",
                link.hreflang,
            )
            href_url_id = await self._get_or_create_url(
                conn,
                link.href,
                classification="network",
                is_from_hreflang=True,
            )
            table_map = {
                "http_header": "hreflang_http_header",
                "html_head": "hreflang_html_head",
                "sitemap": "hreflang_sitemap",
            }
            table = table_map[link.source]
            await conn.execute(
                f"""
                INSERT INTO {table} (url_id, hreflang_id, href_url_id)
                VALUES ($1, $2, $3)
                ON CONFLICT DO NOTHING
                """,
                url_id,
                hreflang_id,
                href_url_id,
            )

    @staticmethod
    def _parse_schema_position(position: object) -> int:
        # ``position`` arrives as a schema-item "position" value pulled from a
        # ``dict[str, object]`` (int index, "<n>-<m>" @graph string, or absent),
        # so its concrete static type at the call site is ``object`` — not an Any
        # widening.  The isinstance ladder narrows it defensively; keeping the
        # param ``object`` (rather than ``int | str | None``) is what lets the
        # ``dict[str, object]`` caller pass through without a cast (ticket 083).
        if position is None:
            return 0
        if isinstance(position, int):
            return position
        if isinstance(position, str):
            try:
                return int(position.split("-")[0])
            except (ValueError, AttributeError):
                return 0
        return 0

    @staticmethod
    def _normalize_schema_format(format_type: str) -> str:
        if format_type in {"json-ld", "microdata", "rdfa"}:
            return format_type
        return "json-ld"

    async def _persist_schema(
        self,
        conn: asyncpg.Connection,
        url_id: int,
        schema_items: list[dict[str, object]],
    ) -> None:
        valid_formats = {"json-ld", "microdata", "rdfa"}
        persistable = [
            item
            for item in schema_items
            if item.get("format") in valid_formats or item.get("format") not in {"meta", "comment"}
        ]
        if not persistable:
            return

        async def get_or_create_schema_type_id(schema_type: str) -> int:
            row = await conn.fetchrow(
                """
                INSERT INTO schema_types (type_name)
                VALUES ($1)
                ON CONFLICT (type_name) DO UPDATE SET type_name = EXCLUDED.type_name
                RETURNING id
                """,
                schema_type,
            )
            return int(row["id"])

        async def get_or_create_schema_instance(schema_data: dict[str, object]) -> int:
            parsed_raw = schema_data.get("parsed_data")
            if parsed_raw:
                parsed_obj = json.loads(parsed_raw) if isinstance(parsed_raw, str) else parsed_raw
            else:
                parsed_obj = {}
            # parsed_obj may be a dict or (for JSON-LD arrays) a list at
            # runtime; create_schema_content_hash normalises both.  The cast
            # documents that rather than narrowing behaviour (ticket-070).
            content_hash = schema_data.get("content_hash") or create_schema_content_hash(
                cast("dict[str, Any]", parsed_obj)
            )
            existing = await conn.fetchrow(
                "SELECT id FROM schema_instances WHERE content_hash = $1",
                content_hash,
            )
            if existing:
                return int(existing["id"])

            schema_type = str(schema_data.get("type", "Unknown"))
            schema_type_id = await get_or_create_schema_type_id(schema_type)
            format_type = self._normalize_schema_format(str(schema_data.get("format", "json-ld")))
            validation_errors = schema_data.get("validation_errors", [])
            row = await conn.fetchrow(
                """
                INSERT INTO schema_instances (
                    content_hash, schema_type_id, format, raw_data, parsed_data,
                    is_valid, validation_errors, severity
                )
                VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8)
                ON CONFLICT (content_hash) DO UPDATE SET content_hash = EXCLUDED.content_hash
                RETURNING id
                """,
                content_hash,
                schema_type_id,
                format_type,
                schema_data.get("raw_data", ""),
                json.dumps(parsed_obj) if parsed_obj else None,
                schema_data.get("is_valid", True),
                json.dumps(validation_errors),
                schema_data.get("severity", "info"),
            )
            return int(row["id"])

        relationships = identify_schema_relationships(persistable)
        main_entity = relationships["main_entity"]
        properties = relationships["properties"]
        related_entities = relationships["related_entities"]
        now_ts = int(time.time())

        async def insert_ref(
            schema_instance_id: int,
            *,
            position: int = 0,
            is_main: bool = False,
            property_name: str | None = None,
            parent_id: int | None = None,
        ) -> int:
            row = await conn.fetchrow(
                """
                INSERT INTO page_schema_references (
                    url_id, schema_instance_id, position, property_name,
                    is_main_entity, parent_entity_id, discovered_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                RETURNING id
                """,
                url_id,
                schema_instance_id,
                position,
                property_name,
                is_main,
                parent_id,
                now_ts,
            )
            return int(row["id"])

        main_ref_id: int | None = None
        if main_entity:
            main_id = await get_or_create_schema_instance(main_entity)
            main_ref_id = await insert_ref(
                main_id,
                position=self._parse_schema_position(main_entity.get("position", 0)),
                is_main=True,
            )

        for prop in properties:
            inst_id = await get_or_create_schema_instance(prop)
            prop_name = str(prop.get("type", "")).lower() if prop.get("type") else None
            await insert_ref(
                inst_id,
                position=self._parse_schema_position(prop.get("position", 0)),
                property_name=prop_name,
                parent_id=main_ref_id,
            )

        for rel in related_entities:
            inst_id = await get_or_create_schema_instance(rel)
            await insert_ref(
                inst_id,
                position=self._parse_schema_position(rel.get("position", 0)),
                parent_id=main_ref_id,
            )

        for item in persistable:
            schema_type = str(item.get("type", "Unknown"))
            schema_type_id = await get_or_create_schema_type_id(schema_type)
            format_type = self._normalize_schema_format(str(item.get("format", "json-ld")))
            parsed_raw = item.get("parsed_data")
            if parsed_raw:
                parsed_json = parsed_raw if isinstance(parsed_raw, str) else json.dumps(parsed_raw)
            else:
                parsed_json = None
            await conn.execute(
                """
                INSERT INTO schema_data (
                    url_id, schema_type_id, format, raw_data, parsed_data, parser_mode,
                    compatibility_diagnostics, position, is_valid, validation_errors, severity
                )
                VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8, $9, $10::jsonb, $11)
                ON CONFLICT (url_id, schema_type_id, position) DO UPDATE
                SET raw_data = EXCLUDED.raw_data,
                    parsed_data = EXCLUDED.parsed_data,
                    parser_mode = EXCLUDED.parser_mode,
                    compatibility_diagnostics = EXCLUDED.compatibility_diagnostics,
                    is_valid = EXCLUDED.is_valid,
                    validation_errors = EXCLUDED.validation_errors,
                    severity = EXCLUDED.severity
                """,
                url_id,
                schema_type_id,
                format_type,
                item.get("raw_data", ""),
                parsed_json,
                item.get("parser_mode"),
                json.dumps(item.get("compatibility_diagnostics", [])),
                self._parse_schema_position(item.get("position", 0)),
                item.get("is_valid", True),
                json.dumps(item.get("validation_errors", [])),
                item.get("severity", "info"),
            )

    async def _persist_internal_links(
        self,
        conn: asyncpg.Connection,
        source_url_id: int,
        links: list[DiscoveredLink],
    ) -> None:
        if not links:
            return

        now_ts = int(time.time())
        batch: list[tuple[int, int | None, int | None, int | None, int, int | None, str | None, int]] = []
        seen: set[tuple[int, int, int | None, int | None, int | None, str | None]] = set()

        hrefs = [link.href for link in links]
        anchors = [link.anchor_text for link in links if link.anchor_text]
        xpaths = [link.xpath for link in links if link.xpath]
        fragments = [link.fragment for link in links if link.fragment]

        href_map = await self._bulk_get_or_create_urls(conn, hrefs)
        anchor_map = await self._bulk_get_or_create_lookups(conn, "anchor_texts", "text", anchors)
        xpath_map = await self._bulk_get_or_create_lookups(conn, "xpaths", "xpath", xpaths)
        fragment_map = await self._bulk_get_or_create_lookups(conn, "fragments", "fragment", fragments)

        for link in links:
            href_url_id = href_map.get(link.href)
            if not href_url_id:
                continue
            target_url_id = href_url_id

            anchor_text_id = anchor_map.get(link.anchor_text) if link.anchor_text else None
            xpath_id = xpath_map.get(link.xpath) if link.xpath else None
            fragment_id = fragment_map.get(link.fragment) if link.fragment else None

            dedupe_key = (
                source_url_id,
                href_url_id,
                anchor_text_id,
                xpath_id,
                fragment_id,
                link.url_parameters,
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            batch.append(
                (
                    source_url_id,
                    target_url_id,
                    anchor_text_id,
                    xpath_id,
                    href_url_id,
                    fragment_id,
                    link.url_parameters,
                    now_ts,
                )
            )

        if batch:
            await conn.executemany(
                """
                INSERT INTO internal_links (
                    source_url_id, target_url_id, anchor_text_id, xpath_id,
                    href_url_id, fragment_id, url_parameters, discovered_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                ON CONFLICT (source_url_id, target_url_id, xpath_id) DO NOTHING
                """,
                batch,
            )

    async def _persist_javascript_url_candidates(
        self,
        conn: asyncpg.Connection,
        source_url_id: int,
        candidates: list[JavaScriptUrlCandidate],
    ) -> None:
        """Replace this run/page's bounded static-JS evidence snapshot."""
        await conn.execute(
            "DELETE FROM javascript_url_candidates WHERE run_id = $1 AND source_url_id = $2",
            self.active_run_id,
            source_url_id,
        )
        if not candidates:
            return
        rows = [
            (
                self.active_run_id,
                source_url_id,
                candidate.url,
                candidate.source_kind,
                candidate.script_source,
                candidate.script_index if candidate.script_index is not None else -1,
                candidate.literal_kind,
                candidate.classification,
                candidate.follow_eligible,
                candidate.occurrence_count,
                candidate.confidence,
                candidate.confidence_weight,
                candidate.resolution_base,
            )
            for candidate in candidates
        ]
        await conn.executemany(
            """
            INSERT INTO javascript_url_candidates (
                run_id, source_url_id, candidate_url, source_kind, script_source,
                script_index, literal_kind, classification, follow_eligible,
                occurrence_count, confidence, confidence_weight, resolution_base
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            """,
            rows,
        )

    async def _persist_css_url_candidates(
        self,
        conn: asyncpg.Connection,
        source_url_id: int,
        candidates: list[CssUrlCandidate],
    ) -> None:
        await conn.execute(
            "DELETE FROM css_url_candidates WHERE run_id = $1 AND source_url_id = $2",
            self.active_run_id,
            source_url_id,
        )
        if not candidates:
            return
        rows = [
            (
                self.active_run_id,
                source_url_id,
                candidate.url,
                candidate.source_kind,
                candidate.stylesheet_source,
                candidate.style_index if candidate.style_index is not None else -1,
                candidate.token_kind,
                candidate.classification,
                candidate.follow_eligible,
                candidate.occurrence_count,
                candidate.confidence,
                candidate.confidence_weight,
                candidate.resolution_base,
            )
            for candidate in candidates
        ]
        await conn.executemany(
            """
            INSERT INTO css_url_candidates (
                run_id, source_url_id, candidate_url, source_kind, stylesheet_source,
                style_index, token_kind, classification, follow_eligible,
                occurrence_count, confidence, confidence_weight, resolution_base
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            """,
            rows,
        )

    async def _persist_render_url_candidates(
        self,
        conn: asyncpg.Connection,
        source_url_id: int,
        candidates: list[RenderUrlCandidate],
    ) -> None:
        await conn.execute(
            "DELETE FROM render_url_candidates WHERE run_id = $1 AND source_url_id = $2",
            self.active_run_id,
            source_url_id,
        )
        if not candidates:
            return
        rows = [
            (
                self.active_run_id,
                source_url_id,
                candidate.url,
                candidate.source_kind,
                candidate.classification,
                candidate.follow_eligible,
                candidate.resource_type,
                candidate.method,
                candidate.outcome,
                candidate.status,
                candidate.occurrence_count,
                candidate.confidence,
            )
            for candidate in candidates
        ]
        await conn.executemany(
            """
            INSERT INTO render_url_candidates (
                run_id, source_url_id, candidate_url, source_kind, classification,
                follow_eligible, resource_type, method, outcome, status,
                occurrence_count, confidence
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
            """,
            rows,
        )

    async def fetch_pages_for_embeddings(
        self,
        *,
        urls: list[str] | None = None,
        run_id: str | None = None,
    ) -> list[tuple[int, str, str]]:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            if urls:
                rows = await conn.fetch(
                    """
                    SELECT s.url_id, u.url, s.html_compressed
                    FROM page_run_snapshots s JOIN urls u ON u.id = s.url_id
                    WHERE s.run_id = $1 AND u.url = ANY($2::text[]) AND s.html_compressed IS NOT NULL
                    """,
                    self._resolve_run_id(run_id),
                    urls,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT s.url_id, u.url, s.html_compressed
                    FROM page_run_snapshots s JOIN urls u ON u.id = s.url_id
                    WHERE s.run_id = $1 AND s.html_compressed IS NOT NULL
                    """,
                    self._resolve_run_id(run_id),
                )
        return [(int(row["url_id"]), str(row["url"]), decompress_html(bytes(row["html_compressed"]))) for row in rows]

    async def iter_run_html(
        self, *, run_id: str | None = None, batch_size: int = 200
    ) -> AsyncIterator[tuple[str, str]]:
        """Yield (url, raw HTML) for every stored page of one run, in URL order, without loading all pages."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn, conn.transaction():
            cursor = conn.cursor(
                """
                SELECT u.url, s.html_compressed
                FROM page_run_snapshots s JOIN urls u ON u.id = s.url_id
                WHERE s.run_id = $1 AND s.html_compressed IS NOT NULL
                ORDER BY u.url
                """,
                self._resolve_run_id(run_id),
                prefetch=batch_size,
            )
            async for row in cursor:
                yield str(row["url"]), decompress_html(bytes(row["html_compressed"]))

    async def embedding_url_ids(self, *, model: str, run_id: str | None = None) -> set[int]:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT url_id FROM run_page_embeddings WHERE run_id = $1 AND model = $2",
                self._resolve_run_id(run_id),
                model,
            )
        return {int(row["url_id"]) for row in rows}

    async def store_embedding(
        self,
        url_id: int,
        embedding: list[float],
        *,
        model: str,
        text_length: int,
        signature_hash: str | None = None,
        run_id: str | None = None,
    ) -> None:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO run_page_embeddings
                    (run_id, url_id, embedding_json, model, text_length, signature_hash, dim)
                VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7)
                ON CONFLICT (run_id, url_id) DO UPDATE SET
                    embedding_json = EXCLUDED.embedding_json, model = EXCLUDED.model,
                    text_length = EXCLUDED.text_length, signature_hash = EXCLUDED.signature_hash,
                    dim = EXCLUDED.dim, created_at = CURRENT_TIMESTAMP
                """,
                self._resolve_run_id(run_id),
                url_id,
                json.dumps(embedding),
                model,
                text_length,
                signature_hash,
                len(embedding),
            )
            await conn.execute(
                """
                INSERT INTO page_embeddings
                    (url_id, embedding_json, model, text_length, signature_hash, dim)
                VALUES ($1, $2::jsonb, $3, $4, $5, $6)
                ON CONFLICT (url_id) DO UPDATE
                SET embedding_json = EXCLUDED.embedding_json,
                    model = EXCLUDED.model,
                    text_length = EXCLUDED.text_length,
                    signature_hash = EXCLUDED.signature_hash,
                    dim = EXCLUDED.dim,
                    created_at = CURRENT_TIMESTAMP
                """,
                url_id,
                json.dumps(embedding),
                model,
                text_length,
                signature_hash,
                len(embedding),
            )

    async def fetch_signature_rows_for_embeddings(
        self,
        *,
        urls: list[str] | None = None,
        run_id: str | None = None,
    ) -> list[SignatureEmbeddingRow]:
        """Return intent-signature rows joined with any existing embedding, for
        hash-gated signature embedding (ticket 077).

        Each row carries the signature input text, its current ``signature_hash``,
        and the ``signature_hash``/``model`` recorded on the last embedding so
        the caller can skip unchanged pages.
        """
        await self.connect()
        assert self.pool is not None
        base_query = """
            SELECT s.url_id, u.url, s.signature_model_input AS text,
                   s.signature_hash,
                   e.signature_hash AS embedded_hash, e.model AS embedded_model
            FROM run_intent_signatures s
            JOIN urls u ON u.id = s.url_id
            LEFT JOIN run_page_embeddings e ON e.run_id = s.run_id AND e.url_id = s.url_id
            WHERE s.run_id = $1 AND s.signature_model_input IS NOT NULL
        """
        async with self.pool.acquire() as conn:
            if urls:
                rows = await conn.fetch(base_query + " AND u.url = ANY($2::text[])", self._resolve_run_id(run_id), urls)
            else:
                rows = await conn.fetch(base_query, self._resolve_run_id(run_id))
        return [
            {
                "url_id": int(row["url_id"]),
                "url": str(row["url"]),
                "text": row["text"],
                "signature_hash": row["signature_hash"],
                "embedded_hash": row["embedded_hash"],
                "embedded_model": row["embedded_model"],
            }
            for row in rows
        ]

    async def embedding_models(self, *, run_id: str | None = None) -> list[str]:
        """Distinct embedding models present in page_embeddings (mixed-model
        guard support, ticket 077 / enforced in 079)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT model FROM run_page_embeddings WHERE run_id = $1 ORDER BY model",
                self._resolve_run_id(run_id),
            )
        return [str(row["model"]) for row in rows]

    async def fetch_pages_for_signatures(
        self,
        *,
        urls: list[str] | None = None,
        run_id: str | None = None,
    ) -> list[SignaturePageRow]:
        """Return stored HTML pages joined with title/h1/meta for signature
        computation (ticket 076)."""
        await self.connect()
        assert self.pool is not None
        base_query = """
            SELECT s.url_id, u.url, s.html_compressed, s.title, s.h1_tags AS h1, s.meta_description
            FROM page_run_snapshots s JOIN urls u ON u.id = s.url_id
            WHERE s.run_id = $1 AND s.html_compressed IS NOT NULL
        """
        async with self.pool.acquire() as conn:
            if urls:
                rows = await conn.fetch(base_query + " AND u.url = ANY($2::text[])", self._resolve_run_id(run_id), urls)
            else:
                rows = await conn.fetch(base_query, self._resolve_run_id(run_id))
        return [
            {
                "url_id": int(row["url_id"]),
                "url": str(row["url"]),
                "html": decompress_html(bytes(row["html_compressed"])),
                "title": row["title"],
                "h1": row["h1"],
                "meta_description": row["meta_description"],
            }
            for row in rows
        ]

    async def existing_signature_hashes(self, *, run_id: str | None = None) -> dict[int, str]:
        """Map url_id -> stored signature_hash (ticket 076 gating)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT url_id, signature_hash FROM run_intent_signatures WHERE run_id = $1 AND signature_hash IS NOT NULL",
                self._resolve_run_id(run_id),
            )
        return {int(row["url_id"]): str(row["signature_hash"]) for row in rows}

    async def store_intent_signatures_bulk(self, rows: list[IntentSignatureRow], *, run_id: str | None = None) -> None:
        """Upsert intent-signature rows (ticket 076).

        Each row carries ``url_id``, ``main_text`` (compressed on write),
        ``extraction_method``, ``signal_confidence``, ``signature_hash`` and
        ``signature_model_input`` provenance.
        """
        if not rows:
            return
        await self.connect()
        assert self.pool is not None
        batch = [
            (
                int(r["url_id"]),
                compress_html(r["main_text"]) if r.get("main_text") is not None else None,
                r.get("extraction_method"),
                r.get("signal_confidence"),
                r.get("signature_hash"),
                r.get("signature_model_input"),
            )
            for r in rows
        ]
        async with self.pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO run_intent_signatures (run_id, url_id, main_text_compressed, extraction_method, signal_confidence, signature_hash, signature_model_input)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (run_id, url_id) DO UPDATE SET main_text_compressed = EXCLUDED.main_text_compressed,
                    extraction_method = EXCLUDED.extraction_method, signal_confidence = EXCLUDED.signal_confidence,
                    signature_hash = EXCLUDED.signature_hash, signature_model_input = EXCLUDED.signature_model_input, updated_at = NOW()
                """,
                [(self._resolve_run_id(run_id), *row) for row in batch],
            )
            await conn.executemany(
                """
                INSERT INTO intent_signatures
                    (url_id, main_text_compressed, extraction_method, signal_confidence,
                     signature_hash, signature_model_input, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, NOW())
                ON CONFLICT (url_id) DO UPDATE
                SET main_text_compressed = EXCLUDED.main_text_compressed,
                    extraction_method = EXCLUDED.extraction_method,
                    signal_confidence = EXCLUDED.signal_confidence,
                    signature_hash = EXCLUDED.signature_hash,
                    signature_model_input = EXCLUDED.signature_model_input,
                    updated_at = NOW()
                """,
                batch,
            )

    async def fetch_hreflang_edges(self, *, run_id: str | None = None) -> list[tuple[str, str, str | None]]:
        """All crawler-captured hreflang edges (url, alt_url, code) unioned from
        the three edge tables (ticket 078). 100% crawler-derived."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT su.url AS url, edge->>'href' AS alt_url, edge->>'hreflang' AS code
                FROM page_run_snapshots s
                JOIN urls su ON su.id = s.url_id
                CROSS JOIN LATERAL jsonb_array_elements(s.hreflang_json) edge
                WHERE s.run_id = $1
                """,
                self._resolve_run_id(run_id),
            )
        return [(str(r["url"]), str(r["alt_url"]), r["code"]) for r in rows]

    async def fetch_pages_for_identity(self, *, run_id: str | None = None) -> list[IdentityPageRow]:
        """Fetched pages with the fields needed for language + variant
        resolution (ticket 078)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT s.url_id, u.url, s.html_lang,
                       s.final_status_code AS status, s.word_count,
                       fu.url AS final_url
                FROM page_run_snapshots s JOIN urls u ON u.id = s.url_id
                LEFT JOIN urls fu ON fu.id = s.final_url_id
                WHERE s.run_id = $1
                """,
                self._resolve_run_id(run_id),
            )
        return [
            {
                "url_id": int(r["url_id"]),
                "url": str(r["url"]),
                "html_lang": r["html_lang"],
                "status": r["status"],
                "word_count": r["word_count"],
                "final_url": r["final_url"],
            }
            for r in rows
        ]

    async def fetch_pages_for_comparison(
        self,
        *,
        urls: Sequence[str] | None = None,
        run_id: str | None = None,
        include_html: bool = False,
    ) -> list[CrawlResult]:
        """Reconstruct comparison-grade :class:`CrawlResult` rows from a stored
        crawl run (ticket 122).

        Rebuilds the subset of fields the compare tooling diffs — final_url,
        status, title, h1, meta description, word_count, canonical, hreflang,
        and both content hashes — from ``page_run_snapshots`` so an existing
        Postgres crawl can serve as either side of a ``compare`` /
        ``compare-urls`` without re-exporting to a JSON artifact.

        With ``urls`` given, only those requested URLs are returned (any that
        the run never fetched are simply absent). Simhash fingerprints are
        mapped back to their unsigned form so :func:`hamming64` stays consistent
        with fetch-time values.

        ``include_html`` additionally pulls each snapshot's stored HTML into
        ``raw_html`` (ticket 123). Compare passes it when ``--replace`` is
        active: stored hashes were computed *without* replacements, so a remap
        can only take effect on a store-backed side if the HTML is available to
        re-hash. It is off by default because decompressing every page is
        expensive and pointless for a remap-free diff.
        """
        await self.connect()
        assert self.pool is not None
        resolved = self._resolve_run_id(run_id)
        html_column = ", s.html_compressed" if include_html else ""
        query = f"""
            SELECT u.url AS requested_url,
                   COALESCE(fu.url, u.url) AS final_url,
                   s.final_status_code AS status,
                   s.title, s.meta_description, s.h1_tags, s.h2_tags,
                   s.word_count, s.html_lang,
                   s.content_hash_sha256, s.content_hash_simhash,
                   s.canonical_urls_json ->> 0 AS canonical,
                   s.hreflang_json AS hreflang_json,
                   s.skip_reason, s.challenge{html_column}
            FROM page_run_snapshots s
            JOIN urls u ON u.id = s.url_id
            LEFT JOIN urls fu ON fu.id = s.final_url_id
            WHERE s.run_id = $1
        """
        params: list[Any] = [resolved]
        if urls is not None:
            query += " AND u.url = ANY($2::text[])"
            params.append(list(urls))
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, *params)

        results: list[CrawlResult] = []
        for r in rows:
            raw_hreflang = r["hreflang_json"]
            hreflang_payload = json.loads(raw_hreflang) if isinstance(raw_hreflang, str) else (raw_hreflang or [])
            hreflang_links = [
                HreflangLink(
                    hreflang=str(item.get("hreflang", "")),
                    href=str(item.get("href", "")),
                    source=item.get("source", "html_head"),
                )
                for item in hreflang_payload
                if isinstance(item, dict)
            ]
            h1_tags = str(r["h1_tags"]).split("\n") if r["h1_tags"] else []
            h2_tags = str(r["h2_tags"]).split("\n") if r["h2_tags"] else []
            extracted = ExtractedContent(
                title=r["title"],
                meta_description=r["meta_description"],
                meta_robots=RobotsDirectives(),
                x_robots_tag=RobotsDirectives(),
                canonical=r["canonical"],
                x_canonical=None,
                hreflang_links=hreflang_links,
                html_lang=r["html_lang"],
                headings={"h1": h1_tags, "h2": h2_tags},
                text="",
                word_count=int(r["word_count"]) if r["word_count"] is not None else 0,
                metadata={},
            )
            raw_html: str | None = None
            if include_html:
                blob = r["html_compressed"]
                # A run that was compacted (or crawled with --no-store-html) has
                # no HTML: leave raw_html None so the caller reports the remap
                # fallback rather than silently comparing un-remapped hashes.
                if blob:
                    raw_html = decompress_html(bytes(blob))
            results.append(
                CrawlResult(
                    requested_url=str(r["requested_url"]),
                    final_url=str(r["final_url"]),
                    status=int(r["status"]) if r["status"] is not None else 0,
                    headers={},
                    content_type="text/html",
                    fetch_backend="store",
                    extracted=extracted,
                    raw_html=raw_html,
                    content_hash_sha256=r["content_hash_sha256"],
                    content_hash_simhash=simhash_to_unsigned(r["content_hash_simhash"]),
                    skip_reason=r["skip_reason"],
                    challenge=r["challenge"],
                )
            )
        return results

    async def store_hreflang_identity(self, rows: list[HreflangIdentityRow], *, run_id: str | None = None) -> None:
        """Bulk-update urls with norm_url / hreflang_group / resolved code /
        lang_bucket (ticket 078)."""
        if not rows:
            return
        await self.connect()
        assert self.pool is not None
        batch = [
            (
                int(r["url_id"]),
                r.get("norm_url"),
                r.get("hreflang_group"),
                r.get("resolved_hreflang_code"),
                r.get("lang_bucket"),
            )
            for r in rows
        ]
        async with self.pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO run_url_identity (run_id, url_id, norm_url, hreflang_group, resolved_hreflang_code, lang_bucket)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (run_id, url_id) DO UPDATE SET norm_url = EXCLUDED.norm_url,
                    hreflang_group = EXCLUDED.hreflang_group, resolved_hreflang_code = EXCLUDED.resolved_hreflang_code,
                    lang_bucket = EXCLUDED.lang_bucket
                """,
                [(self._resolve_run_id(run_id), *row) for row in batch],
            )
            await conn.executemany(
                """
                UPDATE urls
                SET norm_url = $2,
                    hreflang_group = $3,
                    resolved_hreflang_code = $4,
                    lang_bucket = $5
                WHERE id = $1
                """,
                batch,
            )

    async def store_url_variants(self, variant_pairs: list[tuple[int, int]], *, run_id: str | None = None) -> None:
        """Set urls.variant_of_id for folded variants (ticket 078).  Reps and
        non-variants are reset to NULL first so a rebuild is idempotent."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE run_url_identity SET variant_of_url_id = NULL WHERE run_id = $1",
                    self._resolve_run_id(run_id),
                )
                if variant_pairs:
                    await conn.executemany(
                        "UPDATE run_url_identity SET variant_of_url_id = $3 WHERE run_id = $1 AND url_id = $2",
                        [(self._resolve_run_id(run_id), *pair) for pair in variant_pairs],
                    )
                await conn.execute("UPDATE urls SET variant_of_id = NULL WHERE variant_of_id IS NOT NULL")
                if variant_pairs:
                    await conn.executemany(
                        "UPDATE urls SET variant_of_id = $2 WHERE id = $1",
                        variant_pairs,
                    )

    async def fetch_url_variant_rows(self, *, run_id: str | None = None) -> list[UrlVariantRow]:
        """Variant groups (norm_url, representative, variants) for reporting
        (ticket 078; CSV written by ticket 079)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT u.url AS url, i.norm_url, r.url AS representative
                FROM run_url_identity i JOIN urls u ON u.id = i.url_id
                LEFT JOIN urls r ON r.id = i.variant_of_url_id
                WHERE i.run_id = $1 AND i.norm_url IS NOT NULL
                  AND EXISTS (
                    SELECT 1 FROM run_url_identity i2
                    WHERE i2.run_id = i.run_id AND i2.norm_url = i.norm_url AND i2.url_id <> i.url_id
                  )
                ORDER BY u.norm_url, u.url
                """,
                self._resolve_run_id(run_id),
            )
        return [
            {
                "url": str(r["url"]),
                "norm_url": str(r["norm_url"]),
                "representative": r["representative"],
            }
            for r in rows
        ]

    async def classify_amp_variants(self, *, run_id: str | None = None) -> list[AmpHygieneRow]:
        """Classify AMP variants structurally and record ``variant_kind='amp'``
        on their URL identity (tickets 103 / 108).

        Uses only crawler-captured evidence — the ``rel="amphtml"`` edges in
        ``amphtml_urls``, AMP URL shape, canonical edges and intent-signature
        hashes — via the pure :func:`crawler_cli.amp.classify_amp_variants`.
        Recomputes deterministically each run: clears prior ``'amp'`` labels
        then writes the current classification set, so stale AMP labels drop
        when a page no longer satisfies the classifier.

        Returns one :class:`AmpHygieneRow` per classified AMP page for the
        canonical-hygiene report (``amp_issues.csv``)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            page_rows = await conn.fetch(
                """
                SELECT snap.url_id, u.url, sig.signature_hash,
                       snap.canonical_urls_json ->> 0 AS canonical_url
                FROM page_run_snapshots snap JOIN urls u ON u.id = snap.url_id
                LEFT JOIN run_intent_signatures sig ON sig.run_id = snap.run_id AND sig.url_id = snap.url_id
                -- Only pages actually served (200) are AMP-hygiene candidates:
                -- a non-200 AMP URL is reported as non-200, not as a missing
                -- canonical, and compute_exclusion ranks non-200 first anyway.
                WHERE snap.run_id = $1 AND snap.final_status_code = 200
                """,
                self._resolve_run_id(run_id),
            )
            amphtml_rows = await conn.fetch(
                """
                SELECT target.id AS target_id, base.url AS base_url
                FROM page_run_snapshots snap
                JOIN urls base ON base.id = snap.url_id
                JOIN urls target ON target.url = snap.amphtml_url
                WHERE snap.run_id = $1 AND snap.amphtml_url IS NOT NULL
                """,
                self._resolve_run_id(run_id),
            )
            current_canonicals: dict[int, str | None] = {}
            if run_id is None:
                # Compatibility projection: callers that deliberately ask for
                # the current state retain the historical AMP recomputation
                # behaviour.  Explicit run-scoped analysis never enters this
                # branch and therefore reads snapshot values only.
                current_canonicals = {int(r["url_id"]): None for r in page_rows}
                canonical_rows = await conn.fetch(
                    """SELECT url_id, cu.url AS canonical_url FROM canonical_urls ca
                    JOIN urls cu ON cu.id = ca.canonical_url_id"""
                )
                current_canonicals.update({int(r["url_id"]): r["canonical_url"] for r in canonical_rows})

        pages = [
            {
                "url_id": int(r["url_id"]),
                "url": str(r["url"]),
                "canonical_url": current_canonicals.get(int(r["url_id"]), r["canonical_url"]),
                "signature_hash": r["signature_hash"],
            }
            for r in page_rows
        ]
        amphtml_base_by_target = {int(r["target_id"]): str(r["base_url"]) for r in amphtml_rows}
        canonical_by_id = {int(p["url_id"]): p["canonical_url"] for p in pages}

        classifications = classify_amp_variants(pages, amphtml_base_by_target)
        resolved_run_id = self._resolve_run_id(run_id)
        amp_ids = [c.url_id for c in classifications]
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # Analysis reads immutable per-run values, so AMP labels must
                # be attached to the selected snapshot rather than only to the
                # mutable URL convenience projection.
                await conn.execute(
                    "UPDATE page_run_snapshots SET variant_kind = NULL WHERE run_id = $1 AND variant_kind = $2",
                    resolved_run_id,
                    VARIANT_KIND_AMP,
                )
                if amp_ids:
                    await conn.execute(
                        "UPDATE page_run_snapshots SET variant_kind = $1 WHERE run_id = $2 AND url_id = ANY($3::int[])",
                        VARIANT_KIND_AMP,
                        resolved_run_id,
                        sorted(amp_ids),
                    )
                await conn.execute("UPDATE urls SET variant_kind = NULL WHERE variant_kind = $1", VARIANT_KIND_AMP)
                if amp_ids:
                    await conn.execute(
                        "UPDATE urls SET variant_kind = $1 WHERE id = ANY($2::int[])",
                        VARIANT_KIND_AMP,
                        sorted(amp_ids),
                    )
        if not classifications:
            return []

        hygiene: list[AmpHygieneRow] = []
        for c in classifications:
            canonical = canonical_by_id.get(c.url_id)
            if not canonical:
                issue = "missing-canonical"
            elif c.base_url and urls_match(str(canonical), c.base_url):
                issue = ""
            else:
                # Canonical present but not pointing at the detected base page.
                issue = "canonical-not-base"
            hygiene.append(
                {
                    "url": c.url,
                    "base_url": c.base_url or "",
                    "variant_kind": VARIANT_KIND_AMP,
                    "confirmed_by": c.confirmed_by,
                    "canonical_url": str(canonical) if canonical else "",
                    "has_canonical": bool(canonical),
                    "issue": issue,
                }
            )
        hygiene.sort(key=lambda row: row["url"])
        return hygiene

    async def fetch_analysis_rows(self, *, run_id: str | None = None) -> list[AnalysisRow]:
        """Load every fetched page with the fields the intent-overlap analysis
        needs, including its embedding vector (ticket 079)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT s.url_id, u.url, u.kind,
                       i.norm_url, i.hreflang_group, i.resolved_hreflang_code AS hreflang_code,
                       s.variant_kind,
                       vu.url AS variant_of,
                       s.final_status_code AS status, s.title, s.h1_tags AS h1, s.word_count,
                       sig.main_text_compressed, s.overall_indexable,
                       sig.signal_confidence, sig.extraction_method, sig.signature_hash,
                       sig.signature_model_input, e.embedding_json, e.model AS embedding_model,
                       s.canonical_urls_json ->> 0 AS canonical_url
                FROM page_run_snapshots s JOIN urls u ON u.id = s.url_id
                LEFT JOIN run_url_identity i ON i.run_id = s.run_id AND i.url_id = s.url_id
                LEFT JOIN urls vu ON vu.id = i.variant_of_url_id
                LEFT JOIN run_intent_signatures sig ON sig.run_id = s.run_id AND sig.url_id = s.url_id
                LEFT JOIN run_page_embeddings e ON e.run_id = s.run_id AND e.url_id = s.url_id
                WHERE s.run_id = $1
                """,
                self._resolve_run_id(run_id),
            )
        out: list[AnalysisRow] = []
        for r in rows:
            embedding = None
            raw = r["embedding_json"]
            if raw is not None:
                embedding = json.loads(raw) if isinstance(raw, str) else raw
            main_text = None
            raw_main_text = r["main_text_compressed"]
            if raw_main_text is not None:
                main_text = decompress_html(bytes(raw_main_text))
            out.append(
                {
                    "url_id": int(r["url_id"]),
                    "url": str(r["url"]),
                    "kind": r["kind"],
                    "norm_url": r["norm_url"],
                    "hreflang_group": r["hreflang_group"],
                    "hreflang_code": r["hreflang_code"],
                    "variant_of": r["variant_of"],
                    "status": r["status"],
                    "title": r["title"],
                    "h1": r["h1"],
                    "word_count": r["word_count"],
                    "main_text": main_text,
                    "overall_indexable": r["overall_indexable"],
                    "signal_confidence": r["signal_confidence"],
                    "extraction_method": r["extraction_method"],
                    "signature_model_input": r["signature_model_input"],
                    "embedding": embedding,
                    "embedding_model": r["embedding_model"],
                    "canonical_url": r["canonical_url"],
                    "signature_hash": r["signature_hash"],
                    "variant_kind": r["variant_kind"],
                }
            )
        return out

    async def hreflang_group_summary(self, *, run_id: str | None = None) -> dict[str, int]:
        """Counts of groups and grouped URLs (ticket 078)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            groups = await conn.fetchval(
                "SELECT COUNT(DISTINCT hreflang_group) FROM run_url_identity WHERE run_id = $1 AND hreflang_group IS NOT NULL",
                self._resolve_run_id(run_id),
            )
            grouped_urls = await conn.fetchval(
                "SELECT COUNT(*) FROM run_url_identity WHERE run_id = $1 AND hreflang_group IS NOT NULL",
                self._resolve_run_id(run_id),
            )
        return {"groups": int(groups or 0), "grouped_urls": int(grouped_urls or 0)}

    async def persist_comparison_session(
        self,
        *,
        baseline_label: str,
        candidate_label: str,
        rows: list[dict[str, object]],
    ) -> int:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                session_id = await conn.fetchval(
                    """
                    INSERT INTO crawl_comparison_sessions (baseline_label, candidate_label)
                    VALUES ($1, $2)
                    RETURNING id
                    """,
                    baseline_label,
                    candidate_label,
                )
                batch = [
                    (
                        session_id,
                        row["path"],
                        row.get("baseline_url"),
                        row.get("candidate_url"),
                        row.get("exists_on_baseline", False),
                        row.get("exists_on_candidate", False),
                        row.get("baseline_title"),
                        row.get("candidate_title"),
                        row.get("baseline_h1"),
                        row.get("candidate_h1"),
                        row.get("baseline_meta_description"),
                        row.get("candidate_meta_description"),
                        row.get("baseline_word_count"),
                        row.get("candidate_word_count"),
                        row.get("is_moved_content", False),
                        row.get("moved_from_path"),
                        row.get("moved_to_path"),
                        row.get("redirect_chain"),
                        json.dumps(row.get("baseline_schema_types", [])),
                        json.dumps(row.get("candidate_schema_types", [])),
                        json.dumps(row.get("links_added", [])),
                        json.dumps(row.get("links_removed", [])),
                        row.get("content_verdict"),
                        row.get("simhash_distance"),
                    )
                    for row in rows
                ]
                if batch:
                    await conn.executemany(
                        """
                        INSERT INTO crawl_comparison_urls (
                            session_id, path, baseline_url, candidate_url,
                            exists_on_baseline, exists_on_candidate,
                            baseline_title, candidate_title,
                            baseline_h1, candidate_h1,
                            baseline_meta_description, candidate_meta_description,
                            baseline_word_count, candidate_word_count,
                            is_moved_content, moved_from_path, moved_to_path, redirect_chain,
                            baseline_schema_types, candidate_schema_types,
                            links_added, links_removed,
                            content_verdict, simhash_distance
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14,
                            $15, $16, $17, $18, $19::jsonb, $20::jsonb, $21::jsonb, $22::jsonb,
                            $23, $24
                        )
                        ON CONFLICT (session_id, path) DO UPDATE
                        SET baseline_url = EXCLUDED.baseline_url,
                            candidate_url = EXCLUDED.candidate_url,
                            exists_on_baseline = EXCLUDED.exists_on_baseline,
                            exists_on_candidate = EXCLUDED.exists_on_candidate,
                            baseline_title = EXCLUDED.baseline_title,
                            candidate_title = EXCLUDED.candidate_title,
                            baseline_h1 = EXCLUDED.baseline_h1,
                            candidate_h1 = EXCLUDED.candidate_h1,
                            baseline_meta_description = EXCLUDED.baseline_meta_description,
                            candidate_meta_description = EXCLUDED.candidate_meta_description,
                            baseline_word_count = EXCLUDED.baseline_word_count,
                            candidate_word_count = EXCLUDED.candidate_word_count,
                            is_moved_content = EXCLUDED.is_moved_content,
                            moved_from_path = EXCLUDED.moved_from_path,
                            moved_to_path = EXCLUDED.moved_to_path,
                            redirect_chain = EXCLUDED.redirect_chain,
                            baseline_schema_types = EXCLUDED.baseline_schema_types,
                            candidate_schema_types = EXCLUDED.candidate_schema_types,
                            links_added = EXCLUDED.links_added,
                            links_removed = EXCLUDED.links_removed,
                            content_verdict = EXCLUDED.content_verdict,
                            simhash_distance = EXCLUDED.simhash_distance
                        """,
                        batch,
                    )
                return int(session_id)

    async def table_row_counts(self) -> dict[str, int]:
        await self.connect()
        assert self.pool is not None
        counts: dict[str, int] = {}
        async with self.pool.acquire() as conn:
            for table in CRAWL_TABLES:
                value = await conn.fetchval(f"SELECT COUNT(*) FROM {table}")
                counts[table] = int(value or 0)
        return counts

    async def pages_relation_bytes(self) -> int:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            value = await conn.fetchval("SELECT COALESCE(pg_total_relation_size('pages'::regclass), 0)")
        return int(value or 0)

    async def html_storage_stats(self) -> dict[str, int]:
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            total = await conn.fetchval("SELECT COUNT(*) FROM pages WHERE html_compressed IS NOT NULL")
            legacy = await conn.fetchval(
                """
                SELECT COUNT(*) FROM pages
                WHERE html_compressed IS NOT NULL
                  AND (length(html_compressed) = 0 OR get_byte(html_compressed, 0) <> 1)
                """
            )
            with_html = await conn.fetchval(
                """
                SELECT COUNT(*) FROM pages p
                JOIN page_metadata pm ON pm.url_id = p.url_id
                WHERE p.html_compressed IS NOT NULL
                """
            )
            missing_hash = await conn.fetchval(
                """
                SELECT COUNT(*) FROM pages p
                WHERE p.html_compressed IS NOT NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM content c
                    WHERE c.url_id = p.url_id AND c.content_hash_sha256 IS NOT NULL
                  )
                """
            )
        return {
            "pages_with_html": int(total or 0),
            "pages_legacy_uncompressed": int(legacy or 0),
            "pages_with_metadata_and_html": int(with_html or 0),
            "pages_with_html_missing_hash": int(missing_hash or 0),
        }

    async def run_snapshot_html_stats(self, *, run_id: str) -> dict[str, int]:
        """Storage guard values for one immutable run, used by compaction."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM page_run_snapshots WHERE run_id = $1 AND html_compressed IS NOT NULL", run_id
            )
            missing = await conn.fetchval(
                """SELECT COUNT(*) FROM page_run_snapshots
                WHERE run_id = $1 AND html_compressed IS NOT NULL AND content_hash_sha256 IS NULL""",
                run_id,
            )
        return {"pages_with_html": int(total or 0), "pages_with_html_missing_hash": int(missing or 0)}

    async def purge_run_snapshot_html(
        self, *, run_id: str, drop_headers: bool = False, dry_run: bool = False
    ) -> dict[str, int]:
        """Purge only a selected run's retained HTML; never another run's."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM page_run_snapshots WHERE run_id = $1 AND html_compressed IS NOT NULL", run_id
            )
            if not dry_run:
                if drop_headers:
                    await conn.execute(
                        "UPDATE page_run_snapshots SET html_compressed = NULL, headers_json = NULL WHERE run_id = $1",
                        run_id,
                    )
                else:
                    await conn.execute("UPDATE page_run_snapshots SET html_compressed = NULL WHERE run_id = $1", run_id)
        return {"rows_updated": int(count or 0)}

    async def security_evidence_stats(self, *, run_id: str) -> dict[str, int]:
        """Row counts for one run's security tables (ticket 153).

        Mirrors ``run_snapshot_html_stats``: the compaction and delete commands
        print these counts before asking for confirmation so an operator sees
        exactly what is about to be removed.
        """
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            return await security_run_stats(conn, run_id=run_id)

    async def purge_run_security_evidence(
        self, *, run_id: str, drop_findings: bool = False, dry_run: bool = False
    ) -> dict[str, int]:
        """Purge one run's raw security evidence; never another run's (ticket 153)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            return await purge_run_security_evidence(conn, run_id=run_id, drop_findings=drop_findings, dry_run=dry_run)

    async def delete_run_security_data(self, *, run_id: str, dry_run: bool = False) -> dict[str, int]:
        """Delete every security row belonging to exactly one run (ticket 153)."""
        await self.connect()
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            return await delete_run_security_data(conn, run_id=run_id, dry_run=dry_run)

    async def truncate_crawl_tables(self) -> None:
        await self.connect()
        assert self.pool is not None
        table_list = ", ".join(CRAWL_TABLES)
        async with self.pool.acquire() as conn:
            await conn.execute(f"TRUNCATE TABLE {table_list} RESTART IDENTITY CASCADE")

    async def drop_crawl_database(self, *, maintenance_dsn: str | None = None) -> None:
        """DROP exactly the database asyncpg connects to with ``self.dsn``.

        Refuses (``ValueError``) before connecting anywhere when that database
        is ambiguous, is a server maintenance database, or is the database the
        maintenance DSN itself targets.
        """
        db_name = database_name_from_dsn(self.dsn)
        if db_name in PROTECTED_DATABASES:
            raise ValueError(f"refusing to drop protected database {db_name!r}")
        if maintenance_dsn is None:
            # Same server: keep host/port/sslmode query parameters (a socket
            # host given as ?host= would otherwise switch servers), drop only
            # the database selectors.
            parsed = urlparse(self.dsn)
            kept = [
                (key, value)
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                if key not in DSN_DATABASE_PARAMS
            ]
            maintenance_dsn = f"{parsed.scheme}://{parsed.netloc}/postgres"
            if kept:
                maintenance_dsn += "?" + urlencode(kept)
        try:
            maintenance_name = database_name_from_dsn(maintenance_dsn)
        except AmbiguousDatabaseError as exc:
            raise AmbiguousDatabaseError(f"maintenance {exc}") from None
        if maintenance_name == db_name:
            raise ValueError(f"refusing to drop {db_name!r}: the maintenance DSN connects to that same database")
        admin = await asyncpg.connect(maintenance_dsn)
        try:
            await admin.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = $1 AND pid <> pg_backend_pid()
                """,
                db_name,
            )
            await admin.execute(f"DROP DATABASE IF EXISTS {_quote_identifier(db_name)}")
        finally:
            await admin.close()
        await self.close()

    async def compact_html_storage(
        self,
        *,
        batch_size: int = 500,
        dry_run: bool = False,
    ) -> dict[str, int]:
        await self.connect()
        assert self.pool is not None
        bytes_before = await self.pages_relation_bytes()
        updated = 0
        skipped = 0
        async with self.pool.acquire() as conn:
            while True:
                rows = await conn.fetch(
                    """
                    SELECT url_id, html_compressed
                    FROM pages
                    WHERE html_compressed IS NOT NULL
                      AND (length(html_compressed) = 0 OR get_byte(html_compressed, 0) <> $1)
                    ORDER BY url_id
                    LIMIT $2
                    """,
                    1,
                    batch_size,
                )
                if not rows:
                    break
                for row in rows:
                    raw = bytes(row["html_compressed"])
                    if is_compressed(raw):
                        skipped += 1
                        continue
                    text = decompress_html(raw)
                    compressed = compress_html(text)
                    if dry_run:
                        updated += 1
                        continue
                    await conn.execute(
                        "UPDATE pages SET html_compressed = $2 WHERE url_id = $1",
                        int(row["url_id"]),
                        compressed,
                    )
                    updated += 1
                if dry_run:
                    # dry-run does not mutate rows; a second SELECT would return the
                    # same set forever. Count this pass and stop.
                    break
        bytes_after = bytes_before if dry_run else await self.pages_relation_bytes()
        return {
            "rows_updated": updated,
            "rows_skipped_already_compressed": skipped,
            "pages_bytes_before": bytes_before,
            "pages_bytes_after": bytes_after,
        }

    async def backfill_content_hashes(
        self,
        *,
        batch_size: int = 500,
        dry_run: bool = False,
    ) -> dict[str, int]:
        await self.connect()
        assert self.pool is not None
        updated = 0
        async with self.pool.acquire() as conn:
            while True:
                rows = await conn.fetch(
                    """
                    SELECT p.url_id, p.html_compressed
                    FROM pages p
                    WHERE p.html_compressed IS NOT NULL
                      AND NOT EXISTS (
                        SELECT 1 FROM content c
                        WHERE c.url_id = p.url_id AND c.content_hash_sha256 IS NOT NULL
                      )
                    ORDER BY p.url_id
                    LIMIT $1
                    """,
                    batch_size,
                )
                if not rows:
                    break
                for row in rows:
                    html = decompress_html(bytes(row["html_compressed"]))
                    sha = sha256_hash(html)
                    sim = simhash64(html)
                    if dry_run:
                        updated += 1
                        continue
                    await conn.execute(
                        """
                        INSERT INTO content (url_id, content_hash_sha256, content_hash_simhash, content_length)
                        VALUES ($1, $2, $3, $4)
                        ON CONFLICT (url_id) DO UPDATE
                        SET content_hash_sha256 = EXCLUDED.content_hash_sha256,
                            content_hash_simhash = EXCLUDED.content_hash_simhash,
                            content_length = COALESCE(content.content_length, EXCLUDED.content_length)
                        """,
                        int(row["url_id"]),
                        sha,
                        sim,
                        len(html),
                    )
                    updated += 1
                if dry_run:
                    # dry-run does not write hashes; stop after one pass.
                    break
        return {"rows_updated": updated}

    async def purge_stored_html(
        self,
        *,
        drop_headers: bool = False,
        vacuum: bool = False,
        dry_run: bool = False,
    ) -> dict[str, int]:
        await self.connect()
        assert self.pool is not None
        bytes_before = await self.pages_relation_bytes()
        async with self.pool.acquire() as conn:
            with_html = await conn.fetchval("SELECT COUNT(*) FROM pages WHERE html_compressed IS NOT NULL")
            if dry_run:
                bytes_after = bytes_before
            else:
                if drop_headers:
                    await conn.execute(
                        """
                        UPDATE pages
                        SET html_compressed = NULL, headers_json = NULL
                        WHERE html_compressed IS NOT NULL OR headers_json IS NOT NULL
                        """
                    )
                else:
                    await conn.execute("UPDATE pages SET html_compressed = NULL WHERE html_compressed IS NOT NULL")
                if vacuum:
                    await conn.execute("VACUUM ANALYZE pages")
                bytes_after = await self.pages_relation_bytes()
        return {
            "pages_cleared": int(with_html or 0),
            "pages_bytes_before": bytes_before,
            "pages_bytes_after": bytes_after,
        }
