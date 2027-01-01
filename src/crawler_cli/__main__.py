from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import html
import json
import logging
import os
import sys
import uuid
import asyncpg
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Required, TypedDict, cast
from urllib.parse import quote as _urlquote, urlsplit

if TYPE_CHECKING:
    from .models import CrawlJobResult, CrawlResult
    from .google_sheets import PublishReceipt

from .adaptive_rate import format_pressure_summary
from .archive import audit_archive_urls
from .auth import AuthConfig, AuthType
from .compare_urls import build_pair_rows, load_url_pairs, rows_failing
from .compare_renders import (
    RENDER_COMPARISON_RULESET_VERSION,
    RenderParityComparison,
    compare_rendered_sample,
)
from .comparison import DEFAULT_SIMHASH_THRESHOLD, compare_deep, comparison_rows
from .config import (
    set_header,
    CB_ENABLED_DEFAULT,
    CB_RECOVERY_SECONDS_DEFAULT,
    CB_THRESHOLD_DEFAULT,
    DEFAULT_OPEN_CRAWL_LIMIT,
    MAX_CSS_BYTES_DEFAULT,
    MAX_CSS_CANDIDATES_PER_PAGE_DEFAULT,
    MAX_CSS_FILES_PER_PAGE_DEFAULT,
    MAX_CSS_IMPORT_DEPTH_DEFAULT,
    MAX_JAVASCRIPT_BYTES_DEFAULT,
    MAX_JAVASCRIPT_CANDIDATES_PER_PAGE_DEFAULT,
    MAX_JAVASCRIPT_FILES_PER_PAGE_DEFAULT,
    MAX_OUTSTANDING_SPECULATIVE_PER_HOST_DEFAULT,
    MAX_RENDER_DISCOVERY_PAGES_DEFAULT,
    MAX_RENDER_LINKS_PER_PAGE_DEFAULT,
    MAX_RENDER_REQUESTS_PER_PAGE_DEFAULT,
    MAX_REQUESTS_DEFAULT,
    MAX_RESPONSE_BYTES_DEFAULT,
    MAX_BYTES_DEFAULT,
    BackendName,
    CrawlConfig,
    _env_bool,
    _env_float,
    _env_int,
)
from .cookies import (
    load_cookies_file,
    load_scoped_cookies_file,
    parse_cookie_pairs,
    scoped_cookies_from_pairs,
)
from .csv_urls import load_labelled_urls_from_csv, load_urls_from_csv
from .destination_policy import DestinationPolicy, destination_capabilities
from .exposure_inventory import (
    DEFAULT_NONPROD_LABELS,
    authorise_candidates,
    build_inventory_artifact,
    derive_candidate_hosts,
    host_from_url,
    normalise_labels,
    probe_candidates,
    resolve_candidates,
)
from .embeddings import generate_embeddings_for_store
from .engine import CrawlEngine, CrawlRunSelectionError
from .current_site_files import build_site_file_scope, collect_current_site_files, project_current_site_files
from .ai_governance import collect_ai_governance
from .accept_language_audit import (
    collect_accept_language_evidence,
    select_accept_language_targets,
)
from .exit_codes import EXIT_FAILURE, EXIT_FINDINGS, EXIT_SUCCESS, EXIT_VALIDATION, resolve_crawl_exit_code
from .intent_signature import DEFAULT_THIN_SIGNATURE_WORDS
from .persistence import AsyncpgStore, MemoryStore, database_name_from_dsn
from .cli_parser import SafeArgumentParser
from .cli_secrets import register_header, register_proxy, register_run_secrets, register_url_secrets
from .redaction import (
    CorrelationDigest,
    SECRETS,
    project_url,
    redact_traceback,
    install_cli_redaction,
    scrub_text,
)
from .remap import Remap
from .response_headers import ResponseHeaders
from .reports import TECHNICAL_AUDIT_REPORT_CAPABILITIES, CrawlReports, mark_heading_wrapping_links
from .technical_audit import TECHNICAL_AUDIT_REPORTS, audit_sheet_tables, build_technical_audit
from .url_arguments import SITE_ARGUMENTS
from .url_credentials import ADVICE, CredentialsInURLError, has_userinfo, host_and_port, refuse_userinfo
from .technical_audit_tickets import (
    TicketLanguageError,
    build_ticket_register,
    load_ticket_language,
    ticketed_check_ids,
)
from .validators import (
    non_negative_float,
    non_negative_int,
    percentage,
    positive_float,
    positive_int,
    probability,
    require_non_negative_int,
    require_positive_float,
    require_positive_int,
    require_probability,
)

logger = logging.getLogger(__name__)


def _err(message: str) -> None:
    """Print an error or status message to stderr with credentials removed."""
    print(scrub_text(message), file=sys.stderr)


COMPARE_SCHEMA_VERSION = "crawler-cli/compare/1"
"""Schema identifier for ``compare --output`` JSON and its stdout summary (ticket 3344)."""

COMPARE_URLS_SCHEMA_VERSION = "crawler-cli/compare-urls/1"
"""Schema identifier for ``compare-urls --output`` JSON/CSV and its stdout summary (ticket 3344)."""

RENDER_COMPARISON_SCHEMA_VERSION = "crawler-cli/render-comparison/1"
"""Schema identifier for same-navigation raw-versus-rendered audit output."""


def _env_or_default(prefix: str, key: str, default: str | None = None) -> str | None:
    for p in (prefix, "CRAWLER_CLI", "PostgreSQLCrawler"):
        val = os.environ.get(f"{p}_{key}")
        if val:
            return val
    return default


def _build_dsn(args: argparse.Namespace) -> str:
    # Ticket 153: whichever source supplies the DSN, register its embedded
    # password as a literal secret so it cannot survive into a log line, an
    # exception message, or a saved artifact. Use ``sanitize_dsn`` whenever a
    # DSN has to be displayed.
    if getattr(args, "postgres_dsn", None):
        register_url_secrets(args.postgres_dsn, label="postgres-password")
        return args.postgres_dsn
    for prefix in ("CRAWLER_CLI", "PostgreSQLCrawler"):
        dsn = os.environ.get(f"{prefix}_POSTGRES_DSN")
        if dsn:
            register_url_secrets(dsn, label="postgres-password")
            return dsn
    host = args.postgres_host or _env_or_default("CRAWLER_CLI", "POSTGRES_HOST", "localhost")
    port = args.postgres_port or _env_or_default("CRAWLER_CLI", "POSTGRES_PORT", "5432")
    user = args.postgres_user or _env_or_default("CRAWLER_CLI", "POSTGRES_USER", "crawler")
    password = args.postgres_password or _env_or_default("CRAWLER_CLI", "POSTGRES_PASSWORD", "")
    dbname = args.postgres_db or _env_or_default("CRAWLER_CLI", "POSTGRES_DB", "crawler")
    # Percent-encode credentials so special chars (@, :, /, #) don't break the DSN.
    safe_user = _urlquote(user, safe="")
    safe_password = _urlquote(password, safe="")
    SECRETS.register(password, label="postgres-password")
    return f"postgresql://{safe_user}:{safe_password}@{host}:{port}/{dbname}"


_STORE_ENV_PREFIXES = ("CRAWLER_CLI", "PostgreSQLCrawler")


def store_dsn_env_vars(side: str) -> tuple[str, ...]:
    """Well-known env vars holding the store DSN for one compare side (ticket 122).

    Mirrors the prefixes :func:`_build_dsn` already accepts, e.g.
    ``CRAWLER_CLI_BASELINE_POSTGRES_DSN`` / ``PostgreSQLCrawler_BASELINE_POSTGRES_DSN``.
    """
    return tuple(f"{prefix}_{side.upper()}_POSTGRES_DSN" for prefix in _STORE_ENV_PREFIXES)


def _resolve_store_dsn(args: argparse.Namespace, side: str) -> str | None:
    """Resolve the PostgreSQL DSN for one compare side (ticket 122).

    Precedence: ``--<side>-store DSN`` > ``--<side>-store-env VAR`` > the
    well-known :func:`store_dsn_env_vars` variables. Sourcing the DSN from the
    environment keeps credentials out of shell history and the process list;
    the inline flag stays available as an override for local one-offs.

    Returns ``None`` when no DSN is configured for this side (the side then
    falls back to a JSON artifact).
    """
    inline = getattr(args, f"{side}_store", None)
    if inline:
        return str(inline)
    env_var = getattr(args, f"{side}_store_env", None)
    if env_var:
        value = os.environ.get(env_var)
        if not value:
            raise ValueError(f"Environment variable {env_var!r} for --{side}-store-env is not set or is empty")
        return value
    for name in store_dsn_env_vars(side):
        value = os.environ.get(name)
        if value:
            return value
    return None


def _resolve_secret_sources(*, value: str, env_var: str, file_path: str, label: str) -> str:
    sources = [bool(value), bool(env_var), bool(file_path)]
    if sum(sources) > 1:
        raise ValueError(f"Provide only one of --{label}, --{label}-env, or --{label}-file")
    if env_var:
        secret = os.environ.get(env_var)
        if not secret:
            raise ValueError(f"Environment variable {env_var!r} for --{label}-env is not set or is empty")
        return secret
    if file_path:
        path = Path(file_path)
        try:
            secret = path.read_text(encoding="utf-8").rstrip("\r\n")
            SECRETS.register(secret, label=label)
            return secret
        except OSError as exc:
            raise ValueError(f"Unable to read --{label}-file {file_path!r}: {exc}") from exc
    return value


def _password_source_flag(args: argparse.Namespace) -> str | None:
    """Return the CLI flag name for the supplied auth-password source, if any."""
    if getattr(args, "auth_password", "") or "":
        return "--auth-password"
    if getattr(args, "auth_password_env", "") or "":
        return "--auth-password-env"
    if getattr(args, "auth_password_file", "") or "":
        return "--auth-password-file"
    return None


def _parse_header_line(line: str, *, source: str) -> tuple[str, str]:
    """Parse one ``Name: Value`` request header, rejecting anything malformed."""
    name, sep, value = line.partition(":")
    name = name.strip()
    value = value.strip()
    # Registered before validation: the error below quotes the line.
    register_header(name, value) if sep else SECRETS.register(line, label="request-header")
    if not sep or not name:
        raise ValueError(f"{source}: expected 'Name: Value', got {line!r}")
    if any(ch.isspace() for ch in name) or "\n" in value or "\r" in value:
        raise ValueError(f"{source}: invalid header name or value in {line!r}")
    return name, value


def _collect_request_headers(args: argparse.Namespace) -> dict[str, str]:
    """Merge ``--header`` and ``--headers-file`` into one case-preserving map.

    The file is either a JSON object or ``Name: Value`` lines (blank lines and
    ``#`` comments ignored). Explicit ``--header`` flags win over the file so a
    one-off override never requires editing a shared credentials file.
    """
    headers: dict[str, str] = {}
    file_path = getattr(args, "request_headers_file", "") or ""
    if file_path:
        path = Path(file_path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Unable to read --headers-file {file_path!r}: {exc}") from exc
        if text.lstrip().startswith("{"):
            try:
                loaded = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"--headers-file {file_path!r} is not valid JSON: {exc}") from exc
            if not isinstance(loaded, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in loaded.items()
            ):
                raise ValueError(f"--headers-file {file_path!r} must be a JSON object of string values")
            for name, value in loaded.items():
                set_header(headers, *_parse_header_line(f"{name}: {value}", source=f"--headers-file {file_path!r}"))
        else:
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                set_header(headers, *_parse_header_line(line, source=f"--headers-file {file_path!r}"))
    for line in getattr(args, "request_header", None) or []:
        set_header(headers, *_parse_header_line(line, source="--header"))
    return headers


def _primary_seed_host(args: argparse.Namespace) -> str:
    """Host that --header/--headers-file credentials are scoped to.

    Without a positional seed (``--csv-file`` list or seed mode) the CSV must
    name a single host; credentials are never left unscoped.
    """
    seeds = _collect_seed_urls(args)
    if seeds:
        return urlsplit(seeds[0]).netloc.lower()
    csv_file = getattr(args, "csv_file", None)
    hosts: set[str] = set()
    if csv_file:
        hosts = {
            urlsplit(url).netloc.lower()
            for url in load_urls_from_csv(csv_file, column=getattr(args, "csv_column", None), refuse_credentials=True)
            if urlsplit(url).netloc
        }
    if len(hosts) == 1:
        return hosts.pop()
    raise ValueError(
        "--header/--headers-file need a single host to scope them to: pass the site's URL as the seed"
        + (f" (the CSV spans {len(hosts)} hosts)" if hosts else "")
    )


def _build_auth(args: argparse.Namespace) -> AuthConfig | None:
    auth_type = getattr(args, "auth_type", "") or ""
    username = getattr(args, "auth_username", "") or ""
    # Bearer tokens accept the same secret sources as basic-auth passwords so
    # automation can keep tokens out of process argv (ticket 3344).
    token = _resolve_secret_sources(
        value=getattr(args, "auth_token", "") or "",
        env_var=getattr(args, "auth_token_env", "") or "",
        file_path=getattr(args, "auth_token_file", "") or "",
        label="auth-token",
    )
    password_flag = _password_source_flag(args)
    password = _resolve_secret_sources(
        value=getattr(args, "auth_password", "") or "",
        env_var=getattr(args, "auth_password_env", "") or "",
        file_path=getattr(args, "auth_password_file", "") or "",
        label="auth-password",
    )
    if not password:
        password = token
    # Static per-request headers (ticket: Shopify Web Bot Auth signatures and
    # similar pre-issued credentials). They ride on AuthConfig so the existing
    # host scoping and redirect-stripping apply; only a User-Agent among them is
    # sent to robots.txt.
    custom_headers = _collect_request_headers(args)
    if not auth_type and not username and not token:
        if password_flag is not None:
            raise ValueError(f"{password_flag} requires --auth-username or --auth-type basic")
        if not custom_headers:
            return None
    if not auth_type and (username or token):
        auth_type = "basic" if username else "bearer"
    # Ticket 153: register the literal credential values so every scrubber can
    # remove them verbatim from logs, exceptions and artifacts. The registry is
    # in-memory only and never renders the values it holds.
    SECRETS.register(token, label="auth-token")
    SECRETS.register(password, label="auth-password")
    if username and password:
        SECRETS.register_basic_credentials(username, password)
    return AuthConfig(
        # argparse --auth-type choices constrain this to the AuthType literal set.
        auth_type=cast("AuthType", auth_type),
        username=username,
        password=password,
        token=token,
        # Custom headers are scoped to the primary seed host so a per-domain
        # credential is never offered to a third-party host.
        domain=_primary_seed_host(args) if custom_headers else "",
        custom_headers=custom_headers,
    )


def _collect_seed_urls(args: argparse.Namespace) -> list[str]:
    seeds: list[str] = []
    primary = getattr(args, "url", None)
    if primary:
        seeds.extend(primary if isinstance(primary, list) else [primary])
    extra = getattr(args, "seed_urls", None) or []
    seeds.extend(extra)
    return list(dict.fromkeys(seeds))


def _store_from_args(args: argparse.Namespace) -> AsyncpgStore:
    compress_html = not getattr(args, "no_html_compression", False)
    store_html = not getattr(args, "no_store_html", False)
    return AsyncpgStore(
        _build_dsn(args),
        compress_html=compress_html,
        store_html=store_html,
    )


def _postgres_config_supplied(args: argparse.Namespace) -> bool:
    if getattr(args, "postgres_dsn", None):
        return True
    arg_names = (
        "postgres_host",
        "postgres_port",
        "postgres_user",
        "postgres_password",
        "postgres_db",
    )
    if any(getattr(args, name, None) for name in arg_names):
        return True
    for prefix in ("CRAWLER_CLI", "PostgreSQLCrawler"):
        if os.environ.get(f"{prefix}_POSTGRES_DSN"):
            return True
        for key in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"):
            if f"{prefix}_{key}" in os.environ:
                return True
    return False


def _add_confirm_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--confirm",
        metavar="DATABASE",
        help="Must match the database name in --postgres-dsn before mutating data",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without writing",
    )


def _require_confirm(args: argparse.Namespace, dsn: str) -> int | None:
    if args.dry_run:
        return None
    try:
        # The database asyncpg actually connects to; refuses ambiguous DSNs.
        db_name = database_name_from_dsn(dsn)
    except ValueError as exc:
        _err(f"Refusing to modify the database: {exc}")
        return 2
    if getattr(args, "confirm", None) != db_name:
        _err(f"Refusing to modify database {db_name!r} without --confirm {db_name}")
        return 2
    return None


def _validate_obscura_args(args: argparse.Namespace) -> None:
    """Validate Obscura-related CLI arguments and raise SystemExit on errors."""
    has_obscura = getattr(args, "obscura", False)
    has_obscura_port = hasattr(args, "obscura_port")
    has_obscura_host = hasattr(args, "obscura_host")
    has_obscura_binary = hasattr(args, "obscura_binary")
    has_obscura_proxy = hasattr(args, "obscura_proxy")
    has_obscura_workers = hasattr(args, "obscura_workers")
    has_obscura_stealth = getattr(args, "obscura_stealth", False)
    has_no_obscura_stealth = getattr(args, "no_obscura_stealth", False)
    has_obscura_unmanaged = getattr(args, "obscura_unmanaged", False)

    any_obscura_flag = (
        has_obscura_port
        or has_obscura_host
        or has_obscura_binary
        or has_obscura_proxy
        or has_obscura_workers
        or has_obscura_stealth
        or has_no_obscura_stealth
        or has_obscura_unmanaged
    )

    if not has_obscura and any_obscura_flag:
        _err("Error: --obscura-* flags require --obscura")
        sys.exit(2)

    if has_obscura_stealth and has_no_obscura_stealth:
        _err("Error: --obscura-stealth and --no-obscura-stealth are mutually exclusive")
        sys.exit(2)

    if has_obscura and any(
        (
            getattr(args, "playwright_cdp_endpoint", None),
            getattr(args, "playwright_cdp_host", None),
            getattr(args, "playwright_cdp_port", None),
            getattr(args, "playwright_channel", None),
            getattr(args, "playwright_executable_path", None),
            getattr(args, "playwright_user_data_dir", None),
            getattr(args, "playwright_profile_directory", None),
        )
    ):
        _err("Error: --obscura cannot be combined with Playwright CDP/profile launch flags")
        sys.exit(2)


def _validate_playwright_args(args: argparse.Namespace) -> None:
    channel = getattr(args, "playwright_channel", None)
    executable_path = getattr(args, "playwright_executable_path", None)
    user_data_dir = getattr(args, "playwright_user_data_dir", None)
    profile_directory = getattr(args, "playwright_profile_directory", None)
    cdp_endpoint = getattr(args, "playwright_cdp_endpoint", None)
    cdp_host = getattr(args, "playwright_cdp_host", None)
    cdp_port = getattr(args, "playwright_cdp_port", None)

    if channel and executable_path:
        _err("Error: --playwright-channel and --playwright-executable-path are mutually exclusive")
        sys.exit(2)

    if profile_directory and not user_data_dir:
        _err("Error: --playwright-profile-directory requires --playwright-user-data-dir")
        sys.exit(2)

    if cdp_host and cdp_port is None:
        _err("Error: --playwright-cdp-host requires --playwright-cdp-port")
        sys.exit(2)

    if cdp_endpoint and any((cdp_host, cdp_port)):
        _err("Error: --playwright-cdp-endpoint cannot be combined with --playwright-cdp-host/--playwright-cdp-port")
        sys.exit(2)

    if (cdp_endpoint or cdp_port is not None) and any((channel, executable_path, user_data_dir, profile_directory)):
        _err("Error: --playwright-cdp-endpoint cannot be combined with local Playwright launch/profile flags")
        sys.exit(2)


def _resolve_playwright_cdp_endpoint(args: argparse.Namespace) -> str:
    endpoint = getattr(args, "playwright_cdp_endpoint", "") or ""
    if endpoint:
        return endpoint
    cdp_port = getattr(args, "playwright_cdp_port", None)
    if cdp_port is None:
        return ""
    cdp_host = getattr(args, "playwright_cdp_host", None) or "127.0.0.1"
    return f"http://{cdp_host}:{cdp_port}"


def _resolve_obscura_stealth(args: argparse.Namespace) -> bool | None:
    """Resolve explicit stealth flags into tri-state."""
    if getattr(args, "obscura_stealth", False):
        return True
    if getattr(args, "no_obscura_stealth", False):
        return False
    return None


def _resolve_circuit_breaker(args: argparse.Namespace) -> tuple[bool, int, float]:
    """Resolve circuit-breaker settings with CLI > env var > default precedence.

    CLI flags use ``default=None`` (numeric) / a dedicated ``--no-circuit-breaker``
    store_true so we can tell "not passed" from an explicit value.
    """
    # enabled: --no-circuit-breaker forces off; otherwise env then default.
    if getattr(args, "no_circuit_breaker", False):
        enabled = False
    else:
        env_enabled = _env_bool("CRAWLER_CLI_CB_ENABLED")
        enabled = env_enabled if env_enabled is not None else CB_ENABLED_DEFAULT

    cli_threshold = getattr(args, "circuit_breaker_threshold", None)
    if cli_threshold is not None:
        threshold = cli_threshold
    else:
        env_threshold = _env_int("CRAWLER_CLI_CB_THRESHOLD")
        threshold = env_threshold if env_threshold is not None else CB_THRESHOLD_DEFAULT
    threshold = require_positive_int(threshold, field="circuit breaker threshold")

    cli_recovery = getattr(args, "circuit_breaker_recovery_seconds", None)
    if cli_recovery is not None:
        recovery = cli_recovery
    else:
        env_recovery = _env_float("CRAWLER_CLI_CB_RECOVERY_SECONDS")
        recovery = env_recovery if env_recovery is not None else CB_RECOVERY_SECONDS_DEFAULT
    recovery = require_positive_float(recovery, field="circuit breaker recovery seconds")

    return enabled, threshold, recovery


def _resolve_concurrency(args: argparse.Namespace) -> int:
    """Resolve ``--max-workers`` / ``--concurrency`` aliases (ticket 093).

    Both flags are equivalent; disagreeing explicit values are rejected rather
    than silently preferring one.
    """
    max_workers = getattr(args, "max_workers", None)
    concurrency = getattr(args, "concurrency", None)
    if max_workers is not None and concurrency is not None and max_workers != concurrency:
        raise ValueError(
            f"--max-workers ({max_workers}) and --concurrency ({concurrency}) disagree; "
            "pass only one alias, or the same value for both"
        )
    if max_workers is not None:
        return max_workers
    if concurrency is not None:
        return concurrency
    return 15


def _validate_memory_watermarks(args: argparse.Namespace) -> None:
    high = getattr(args, "memory_high_watermark", None)
    recovery = getattr(args, "memory_recovery_watermark", None)
    if high is None or recovery is None:
        return
    if recovery >= high:
        raise ValueError(f"--memory-recovery-watermark ({recovery}) must be below --memory-high-watermark ({high})")


def _validate_intent_overlap_numeric_args(args: argparse.Namespace) -> None:
    """Reject invalid overlap/ANN numerics before store init or output mkdir."""
    threshold = require_probability(args.threshold, field="--threshold")
    dup_threshold = require_probability(args.dup_threshold, field="--dup-threshold")
    if dup_threshold < threshold:
        raise ValueError(f"--dup-threshold ({dup_threshold}) must be >= --threshold ({threshold})")
    require_positive_int(args.ann_min_pages, field="--ann-min-pages")
    require_positive_int(args.ann_k, field="--ann-k")
    require_non_negative_int(args.thin_signature_words, field="--thin-signature-words")


def _build_config(args: argparse.Namespace) -> CrawlConfig:
    _validate_obscura_args(args)
    _validate_playwright_args(args)
    _validate_memory_watermarks(args)
    playwright_cdp_endpoint = _resolve_playwright_cdp_endpoint(args)
    wants_playwright = bool(
        args.js
        or playwright_cdp_endpoint
        or getattr(args, "playwright_channel", None)
        or getattr(args, "playwright_executable_path", None)
        or getattr(args, "playwright_user_data_dir", None)
    )
    backend: str = "playwright" if wants_playwright else (args.http_backend or "aiohttp")
    headers: dict[str, str] = {}
    if args.custom_ua:
        headers["User-Agent"] = args.custom_ua

    allowed_hosts = [h.strip() for h in args.allowed_hosts.split(",") if h.strip()] if args.allowed_hosts else []
    path_exclude = (
        [p.strip() for p in args.path_exclude.split(",") if p.strip()] if getattr(args, "path_exclude", None) else []
    )
    csv_urls: list[str] = []
    if getattr(args, "csv_file", None):
        csv_urls = load_urls_from_csv(args.csv_file, column=args.csv_column, refuse_credentials=True)

    obscura_enabled = getattr(args, "obscura", False)
    obscura_stealth = _resolve_obscura_stealth(args)

    # Resolve the obscura binary: an explicit --obscura-binary wins, otherwise
    # auto-discover (install dir from `install-obscura`, OBSCURA_BINARY env,
    # PATH, sibling checkout). Falls back to the bare name so the spawn still
    # produces a clear "not found" error if nothing is installed.
    obscura_binary = getattr(args, "obscura_binary", None)
    if obscura_enabled:
        from .obscura_install import find_obscura_binary

        obscura_binary = find_obscura_binary(obscura_binary) or (obscura_binary or "obscura")
    else:
        obscura_binary = obscura_binary or "obscura"

    if obscura_enabled:
        backend = "playwright"
        args.js = True
        analytics = getattr(args, "analytics_detection", False)
        if analytics and obscura_stealth is None:
            _err(
                "Error: --obscura --analytics-detection requires an explicit stealth choice "
                "(--obscura-stealth or --no-obscura-stealth)"
            )
            sys.exit(2)

    # Core Web Vitals need an in-page PerformanceObserver, so they're only
    # measurable on the Playwright backend (ticket 046). Warn rather than fail:
    # the columns simply stay null on HTTP backends.
    if getattr(args, "collect_web_vitals", False) and backend != "playwright":
        logger.warning(
            "--web-vitals requires the JS backend (--js or --obscura); "
            "Core Web Vitals will not be collected on the %s backend.",
            backend,
        )

    cb_enabled, cb_threshold, cb_recovery = _resolve_circuit_breaker(args)

    extraction_rules: list = []
    if getattr(args, "extraction_rules", None):
        from .custom_extract import load_extraction_rules

        extraction_rules = load_extraction_rules(args.extraction_rules)

    # Cookies: a cookies-file carries domain/path attributes, so it produces
    # scoped cookies that are matched per-request (ticket 048). CLI --cookie
    # pairs have no domain and are kept as all-host cookies so the original
    # single-host login-wall behaviour (ticket 028) is preserved. Passing
    # --no-cookie-scoping forces the legacy flat all-hosts map even for files.
    cookies: dict[str, str] = {}
    scoped_cookies: list = []
    use_scoping = not getattr(args, "no_cookie_scoping", False)
    if getattr(args, "cookies_file", None):
        if use_scoping:
            scoped_cookies.extend(load_scoped_cookies_file(args.cookies_file))
        else:
            cookies.update(load_cookies_file(args.cookies_file))
    if getattr(args, "cookies", None):
        if use_scoping:
            scoped_cookies.extend(scoped_cookies_from_pairs(args.cookies))
        else:
            # CLI --cookie pairs override file values on name collision.
            cookies.update(parse_cookie_pairs(args.cookies))
    for value in [*cookies.values(), *(cookie.value for cookie in scoped_cookies)]:
        SECRETS.register(value, label="cookie")

    # Proxy pool (ticket 045): one URL per line, blanks and #comments skipped.
    proxies: list[str] = []
    if getattr(args, "proxy_file", None):
        for line in Path(args.proxy_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                proxies.append(line)
                register_proxy(line)

    # Resolve proxy mode (ticket 072): explicit flag wins; otherwise default to
    # gateway when only a single --proxy is given (no list), else list.
    _proxy_mode = getattr(args, "proxy_mode", None)
    if _proxy_mode is None:
        _proxy_mode = "gateway" if (getattr(args, "proxy", "") and not proxies) else "list"

    # --max-workers and --concurrency are aliases; disagreeing values are rejected.
    _concurrency = _resolve_concurrency(args)

    curl_impersonate = getattr(args, "curl_impersonate", "") or ""
    # When impersonating, the curl_cffi profile supplies the UA; only override
    # it if the operator explicitly passed --custom-ua.
    if curl_impersonate and curl_impersonate != "none" and not args.custom_ua:
        _user_agent = ""
    else:
        _user_agent = args.custom_ua or "canonicalbot/0.1"

    user_data_dir = getattr(args, "playwright_user_data_dir", "") or ""
    if user_data_dir:
        user_data_dir = str(Path(user_data_dir).expanduser())
    executable_path = getattr(args, "playwright_executable_path", "") or ""
    if executable_path:
        executable_path = str(Path(executable_path).expanduser())
    using_real_profile = bool(user_data_dir)
    headed = getattr(args, "headed", False)
    playwright_headless = False if using_real_profile and not headed else not headed

    from .authorisation import assert_cli_narrows_scope, compile_scope_predicate, load_scope_manifest
    from .config import parse_ua_map
    from .portal_policy import load_connection_policy

    ua_map = parse_ua_map(getattr(args, "ua", None) or [])
    policy_spec = getattr(args, "portal_url_policy", "") or ""
    portal_connection_policy = load_connection_policy(policy_spec) if policy_spec else None

    # Ticket 148: load and time-validate the authorisation manifest, then
    # compile the one predicate this run will use. Both happen here, well
    # before a backend or a store exists, so an invalid or expired manifest
    # cannot have produced any DNS or HTTP activity.
    manifest_path = getattr(args, "scope_manifest", "") or ""
    scope_predicate = compile_scope_predicate(load_scope_manifest(manifest_path)) if manifest_path else None
    destination_guard = getattr(args, "destination_guard", "resolver")
    allow_private_network = bool(getattr(args, "allow_private_network", False))
    allow_network_cidrs = tuple(getattr(args, "allow_network_cidrs", []) or [])
    if allow_private_network or allow_network_cidrs:
        if not allow_private_network:
            raise ValueError("--allow-network-cidr requires --allow-private-network for explicit invocation intent")
        if scope_predicate is None:
            raise ValueError("--allow-private-network requires --scope-manifest")
        if not scope_predicate.manifest.allow_private_network:
            raise ValueError("scope manifest sets allow_private_network to false")
    assert_cli_narrows_scope(
        scope_predicate,
        allowed_hosts=allowed_hosts,
        offsite=bool(getattr(args, "offsite", False)),
        ignore_robots=bool(getattr(args, "ignore_robots", False)),
        ignore_robots_confirmed=bool(getattr(args, "confirm_ignore_robots", False)),
        seed_from_archive=bool(getattr(args, "archive_org_check", False)),
    )

    return CrawlConfig(
        # backend is built from the --http-backend choices plus the "playwright"
        # literal, so it is always a valid BackendName.
        backend=cast("BackendName", backend),
        user_agent=_user_agent,
        ua_map=ua_map,
        refresh_days=getattr(args, "refresh_days", 0) or 0,
        max_concurrency=_concurrency,
        max_requests_per_context=args.max_requests_per_context,
        default_open_crawl_limit=args.max_pages,
        max_response_bytes=getattr(args, "max_response_bytes", MAX_RESPONSE_BYTES_DEFAULT),
        max_requests=getattr(args, "max_requests", MAX_REQUESTS_DEFAULT),
        max_bytes=getattr(args, "max_bytes", MAX_BYTES_DEFAULT),
        timeout_seconds=args.timeout,
        rate_limit_per_second=getattr(args, "rate_limit_per_second", 5.0),
        playwright_network_idle_timeout_seconds=(
            args.wait_for_network_idle
            if getattr(args, "wait_for_network_idle", None) is not None
            else args.playwright_network_idle_timeout
        ),
        playwright_wait_for_selector=getattr(args, "wait_for_selector", "") or "",
        playwright_wait_for_selector_timeout_seconds=getattr(args, "wait_for_selector_timeout", 10.0),
        playwright_cdp_endpoint=playwright_cdp_endpoint,
        playwright_browser_channel=getattr(args, "playwright_channel", "") or "",
        playwright_executable_path=executable_path,
        playwright_user_data_dir=user_data_dir,
        playwright_profile_directory=getattr(args, "playwright_profile_directory", "") or "",
        playwright_headless=playwright_headless,
        collect_web_vitals=getattr(args, "collect_web_vitals", False),
        memory_high_watermark_percent=args.memory_high_watermark,
        memory_recovery_watermark_percent=args.memory_recovery_watermark,
        respect_robots_txt=not args.ignore_robots,
        same_host_only=not args.offsite,
        seed_from_archive=args.archive_org_check,
        request_headers=headers,
        cookies=cookies,
        scoped_cookies=scoped_cookies,
        proxy=getattr(args, "proxy", "") or "",
        proxy_auth=getattr(args, "proxy_auth", "") or "",
        proxies=proxies,
        proxy_mode=_proxy_mode,
        proxy_rotation=getattr(args, "proxy_rotation", "round-robin"),
        proxy_max_failures=getattr(args, "proxy_max_failures", 3),
        proxy_cooldown_seconds=getattr(args, "proxy_cooldown_seconds", 60.0),
        proxy_gateway_max_retries=getattr(args, "proxy_gateway_max_retries", 2),
        detect_challenges=not getattr(args, "no_challenge_detection", False),
        # The policy covers HTTP only; never let its guarded crawl silently
        # escape into an unguarded browser challenge escalation.
        challenge_escalate_to_browser=(
            False if portal_connection_policy is not None else not getattr(args, "no_challenge_escalation", False)
        ),
        portal_connection_policy=portal_connection_policy,
        destination_guard=cast("Literal['off', 'resolver', 'pinned']", destination_guard),
        allow_private_network=allow_private_network,
        allow_network_cidrs=allow_network_cidrs,
        extraction_rules=extraction_rules,
        discover_sitemaps=not args.skip_sitemaps,
        allowed_hosts=allowed_hosts,
        path_restriction=getattr(args, "path_restriction", "") or "",
        path_exclude=path_exclude,
        auth=_build_auth(args),
        csv_urls=csv_urls,
        csv_seed_mode=bool(getattr(args, "csv_seed", False)),
        cms_detection=getattr(args, "cms_detection", False),
        analytics_detection=getattr(args, "analytics_detection", False),
        skip_amp_variants=getattr(args, "skip_amp_variants", False),
        follow_asset_links=getattr(args, "follow_asset_links", False),
        analytics_expected_ids=getattr(args, "analytics_expected_id", []) or [],
        discover_javascript_urls=(getattr(args, "discover_js_urls", False) or getattr(args, "follow_js_urls", False)),
        follow_javascript_urls=getattr(args, "follow_js_urls", False),
        max_javascript_files_per_page=getattr(
            args,
            "max_js_files_per_page",
            MAX_JAVASCRIPT_FILES_PER_PAGE_DEFAULT,
        ),
        max_javascript_bytes=getattr(
            args,
            "max_js_bytes",
            MAX_JAVASCRIPT_BYTES_DEFAULT,
        ),
        max_javascript_candidates_per_page=getattr(
            args,
            "max_js_candidates_per_page",
            MAX_JAVASCRIPT_CANDIDATES_PER_PAGE_DEFAULT,
        ),
        javascript_relative_base=getattr(args, "js_relative_base", "document"),
        discover_css_urls=(
            getattr(args, "discover_css_urls", False)
            or getattr(args, "discover_style_attributes", False)
            or getattr(args, "follow_speculative_urls", False)
        ),
        discover_style_attributes=getattr(args, "discover_style_attributes", False),
        follow_speculative_urls=getattr(args, "follow_speculative_urls", False),
        max_css_files_per_page=getattr(
            args,
            "max_css_files_per_page",
            MAX_CSS_FILES_PER_PAGE_DEFAULT,
        ),
        max_css_bytes=getattr(args, "max_css_bytes", MAX_CSS_BYTES_DEFAULT),
        max_css_candidates_per_page=getattr(
            args,
            "max_css_candidates_per_page",
            MAX_CSS_CANDIDATES_PER_PAGE_DEFAULT,
        ),
        max_css_import_depth=getattr(
            args,
            "max_css_import_depth",
            MAX_CSS_IMPORT_DEPTH_DEFAULT,
        ),
        max_outstanding_speculative_per_host=getattr(
            args,
            "max_outstanding_speculative_per_host",
            MAX_OUTSTANDING_SPECULATIVE_PER_HOST_DEFAULT,
        ),
        discover_render_urls=(getattr(args, "render_discover", False) or getattr(args, "follow_rendered_links", False)),
        follow_rendered_links=getattr(args, "follow_rendered_links", False),
        render_discovery_max_raw_links=getattr(args, "render_discover_max_raw_links", 4),
        render_discovery_min_scripts=getattr(args, "render_discover_min_scripts", 3),
        max_render_discovery_pages=getattr(
            args,
            "max_render_discovery_pages",
            MAX_RENDER_DISCOVERY_PAGES_DEFAULT,
        ),
        max_render_discovery_concurrency=getattr(args, "max_render_discovery_concurrency", 1),
        max_render_requests_per_page=getattr(
            args,
            "max_render_requests_per_page",
            MAX_RENDER_REQUESTS_PER_PAGE_DEFAULT,
        ),
        max_render_links_per_page=getattr(
            args,
            "max_render_links_per_page",
            MAX_RENDER_LINKS_PER_PAGE_DEFAULT,
        ),
        circuit_breaker_enabled=cb_enabled,
        circuit_breaker_failure_threshold=cb_threshold,
        circuit_breaker_recovery_seconds=cb_recovery,
        enable_content_hashing=getattr(args, "content_hashing", False),
        compress_html=not getattr(args, "no_html_compression", False),
        store_html=not getattr(args, "no_store_html", False),
        obscura_enabled=obscura_enabled,
        obscura_binary=obscura_binary,
        obscura_host=getattr(args, "obscura_host", "127.0.0.1"),
        obscura_port=getattr(args, "obscura_port", 9222),
        obscura_proxy=getattr(args, "obscura_proxy", ""),
        obscura_workers=getattr(args, "obscura_workers", 1),
        obscura_managed=not getattr(args, "obscura_unmanaged", False),
        obscura_stealth=obscura_stealth,
        obscura_fetch_subprocess=getattr(args, "obscura_fetch", False),
        curl_impersonate=curl_impersonate,
        per_host_concurrency=getattr(args, "per_host_concurrency", 4),
        adaptive_rate=bool(getattr(args, "adaptive_rate", False)),
        adaptive_calibration_requests=getattr(args, "adaptive_calibration_requests", 5),
        adaptive_ttfb_degradation_factor=getattr(args, "adaptive_ttfb_factor", 2.5),
        adaptive_max_retry_after_seconds=getattr(args, "adaptive_max_retry_after", 60.0),
        scope_predicate=scope_predicate,
    )


def _probe_engine_config(
    args: argparse.Namespace, seed_origins: list[str], allowed_hosts: set[str], scope_delegate: Any = None
) -> CrawlConfig:
    """Guarded engine config for the live observation probes (ticket 427).

    Takes the same transport and identity options as ``crawl`` (``--http-backend``,
    ``--impersonate``, ``--custom-ua``, ``--no-challenge-detection``) plus a
    per-request delay, so a protected site can be probed the way it was crawled.
    As in ``crawl``, an impersonated fingerprint keeps the profile's own
    User-Agent unless ``--custom-ua`` is given.  The address-pinned destination
    guard only reaches aiohttp sockets, so curl_cffi probes use the resolver
    guard, which is what ``crawl`` uses by default.
    """
    impersonate = getattr(args, "curl_impersonate", "") or ""
    custom_ua = getattr(args, "custom_ua", None)
    requested_backend = getattr(args, "http_backend", None)
    backend: BackendName
    if requested_backend in ("aiohttp", "curl_cffi"):
        backend = requested_backend
    elif requested_backend:
        raise ValueError("--http-backend must be aiohttp or curl_cffi")
    else:
        backend = "curl_cffi" if impersonate and impersonate != "none" else "aiohttp"
    if impersonate and impersonate != "none" and backend != "curl_cffi":
        raise ValueError("--impersonate needs --http-backend curl_cffi")
    if impersonate and impersonate != "none" and not custom_ua:
        user_agent = ""
    else:
        user_agent = custom_ua or "canonicalbot/0.1"
    delay = getattr(args, "probe_delay", 1.0)
    if delay is None or delay < 0:
        raise ValueError("--probe-delay must be zero or more seconds")
    return CrawlConfig(
        backend=backend,
        user_agent=user_agent,
        curl_impersonate=impersonate,
        # 0 rate means no limiter; a delay is the minimum gap between requests.
        rate_limit_per_second=(1.0 / delay) if delay > 0 else 0.0,
        detect_challenges=not getattr(args, "no_challenge_detection", False),
        same_host_only=True,
        allowed_hosts=sorted(allowed_hosts),
        respect_robots_txt=True,
        max_concurrency=2,
        per_host_concurrency=1,
        max_response_bytes=MAX_RESPONSE_BYTES_DEFAULT,
        destination_guard="pinned" if backend == "aiohttp" else "resolver",
        challenge_escalate_to_browser=False,
        scope_predicate=cast(Any, build_site_file_scope(seed_origins, allowed_hosts, scope_delegate)),
    )


def _locale_probe_scope(
    evidence: list[dict[str, object]], records: list[dict[str, object]], target_count: int, population: int
) -> tuple[str, str]:
    """Scope text and coverage state for the locale-probe collection (ticket 426).

    Complete only when every eligible root was probed and every baseline,
    repeat and variant request was answered; a challenged, rate-limited,
    refused or failed request leaves the collection partial.
    """
    coverage = next((row for row in evidence if row.get("record_type") == "coverage"), {})
    unanswered = coverage.get("unanswered_probe_outcomes")
    unanswered = unanswered if isinstance(unanswered, dict) else {}
    incomparable = sum(1 for record in records if record.get("baseline_failure") or record.get("variant_failure"))
    scope = f"{target_count} of {population} eligible roots; {len(records)} header variants"
    if unanswered:
        reasons = ", ".join(f"{outcome} {count}" for outcome, count in sorted(unanswered.items()))
        scope += f"; {sum(unanswered.values())} probe requests unanswered ({reasons})"
    if incomparable:
        scope += f"; {incomparable} of {len(records)} comparisons lack an answered baseline or variant"
    complete = bool(population) and target_count >= population and not unanswered and not incomparable
    return scope, "complete" if complete else "partial"


def _add_postgres_args(parser: argparse.ArgumentParser) -> None:
    pg = parser.add_argument_group("PostgreSQL connection")
    pg.add_argument("--postgres-dsn", help="Full PostgreSQL DSN string")
    pg.add_argument("--postgres-host", help="PostgreSQL host")
    pg.add_argument("--postgres-port", help="PostgreSQL port")
    pg.add_argument("--postgres-user", help="PostgreSQL user")
    pg.add_argument("--postgres-password", help="PostgreSQL password")
    pg.add_argument("--postgres-db", help="PostgreSQL database name")


def _add_reporting_run_selector(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--crawl-run-id",
        help="Crawl run whose immutable snapshots to read. Required when the database contains multiple runs.",
    )


def _add_crawl_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("url", nargs="?", help="Seed URL to crawl")
    parser.add_argument(
        "--seed-url",
        dest="seed_urls",
        action="append",
        default=[],
        help="Additional seed URL. Repeat to crawl multiple hosts in one run.",
    )
    run_group = parser.add_argument_group("Crawl run/resume")
    run_group.add_argument(
        "--resume",
        metavar="RUN_ID",
        help="Resume the selected crawl run id; pending rows from other runs are never claimed.",
    )
    run_group.add_argument(
        "--crawl-run-id",
        help="Run id to assign to a new open crawl. Defaults to a generated crawl-YYYYMMDDTHHMMSSZ-xxxxxxxx id.",
    )
    run_group.add_argument(
        "--allow-run-config-mismatch",
        action="store_true",
        help="Allow --resume when the saved seed/scope/config fingerprint differs from this invocation.",
    )
    parser.add_argument(
        "--intent-signatures",
        action="store_true",
        help="After the crawl, compute intent signatures over crawled HTML (ticket 076).",
    )
    parser.add_argument(
        "--refresh-days",
        type=non_negative_int,
        default=0,
        help="Skip URLs already fetched successfully within N days (0 = refetch all).",
    )
    parser.add_argument(
        "--ua",
        action="append",
        default=[],
        metavar="DOMAIN=UA",
        help='Per-domain User-Agent, e.g. --ua "casino.org=Screaming Frog/1.0" '
        "(repeatable; matches subdomains). Falls back to --custom-ua/--user-agent.",
    )
    parser.add_argument(
        "--max-workers",
        type=positive_int,
        default=None,
        help="Max concurrent workers (default 15). Alias: --concurrency.",
    )
    parser.add_argument(
        "--concurrency",
        type=positive_int,
        default=None,
        help="Alias for --max-workers.",
    )
    parser.add_argument(
        "--per-host-concurrency",
        type=non_negative_int,
        default=4,
        help="Max simultaneous requests to any single host (0 = unlimited, default 4).",
    )
    parser.add_argument(
        "--max-pages",
        type=non_negative_int,
        default=DEFAULT_OPEN_CRAWL_LIMIT,
        help=(
            "Max URLs to crawl during open crawls "
            f"(default {DEFAULT_OPEN_CRAWL_LIMIT}; 0 = unlimited and can expand aggressively via links/sitemaps)."
        ),
    )
    parser.add_argument(
        "--max-response-bytes",
        type=positive_int,
        default=MAX_RESPONSE_BYTES_DEFAULT,
        help=(
            "Max bytes read per response before truncation (default "
            f"{MAX_RESPONSE_BYTES_DEFAULT}). Raise it for sites with very "
            "large sitemaps so they parse intact; lower it to cap downloads."
        ),
    )
    parser.add_argument(
        "--max-requests",
        type=non_negative_int,
        default=MAX_REQUESTS_DEFAULT,
        help="Maximum network requests for this crawl run (0 = unlimited).",
    )
    parser.add_argument(
        "--max-bytes",
        type=non_negative_int,
        default=MAX_BYTES_DEFAULT,
        help=(
            "Maximum aggregate response-body bytes for this crawl run (0 = unlimited). "
            "Requires --portal-url-policy; charges actual streamed wire bytes "
            "and ends with a typed partial-result stop reason when exhausted."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=positive_float,
        default=30.0,
        help="Per-request timeout in seconds",
    )
    parser.add_argument(
        "--rate-limit",
        dest="rate_limit_per_second",
        type=non_negative_float,
        default=5.0,
        help="Max requests per second for the crawl (default 5.0; 0 disables the limiter)",
    )
    parser.add_argument("--js", action="store_true", help="Use Playwright (JS-enabled) backend")
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Launch the Playwright browser headed instead of headless",
    )
    parser.add_argument(
        "--max-requests-per-context",
        type=non_negative_int,
        default=50,
        help="Recycle Playwright browser contexts after this many page loads (0 disables recycling)",
    )
    parser.add_argument(
        "--playwright-network-idle-timeout",
        type=non_negative_float,
        default=5.0,
        help="Additional Playwright network-idle settle timeout in seconds",
    )
    parser.add_argument(
        "--playwright-cdp-endpoint",
        help="Connect Playwright to an existing CDP browser such as Obscura or a locally launched Chrome/Edge",
    )
    parser.add_argument(
        "--playwright-cdp-host",
        help="CDP host for an already-running Chrome/Edge launched with --remote-debugging-port (default 127.0.0.1)",
    )
    parser.add_argument(
        "--playwright-cdp-port",
        type=positive_int,
        help="CDP port for an already-running Chrome/Edge launched with --remote-debugging-port",
    )
    parser.add_argument(
        "--playwright-channel",
        help="Launch a branded browser channel with Playwright, e.g. chrome or msedge",
    )
    parser.add_argument(
        "--playwright-executable-path",
        help="Launch this Chrome/Edge/Chromium executable with Playwright",
    )
    parser.add_argument(
        "--playwright-user-data-dir",
        help="Launch a persistent Playwright browser against this Chromium user-data directory",
    )
    parser.add_argument(
        "--playwright-profile-directory",
        help="Profile directory inside --playwright-user-data-dir, e.g. Default or 'Profile 1'",
    )
    parser.add_argument(
        "--wait-for-selector",
        help="JS backend only: wait for this CSS selector before snapshotting the DOM "
        "(for SPAs that hydrate content async). Times out gracefully.",
    )
    parser.add_argument(
        "--wait-for-selector-timeout",
        type=positive_float,
        default=10.0,
        help="Timeout in seconds for --wait-for-selector (default 10)",
    )
    parser.add_argument(
        "--wait-for-network-idle",
        type=non_negative_float,
        metavar="SECONDS",
        help="JS backend only: override the network-idle settle timeout in seconds "
        "(alias for --playwright-network-idle-timeout; 0 disables the idle wait)",
    )
    parser.add_argument(
        "--web-vitals",
        action="store_true",
        dest="collect_web_vitals",
        help="JS backend only: capture lab Core Web Vitals (LCP/CLS/INP) per page "
        "via a PerformanceObserver shim (ticket 046). No effect on HTTP backends.",
    )
    parser.add_argument(
        "--no-challenge-detection",
        action="store_true",
        help="Disable bot-challenge (Cloudflare/Datadome/...) detection (ticket 074). "
        "By default challenges are detected and not stored as content.",
    )
    parser.add_argument(
        "--no-challenge-escalation",
        action="store_true",
        help="Detect challenges but do not escalate HTTP fetches to the browser "
        "backend; just record them as blocked (ticket 074).",
    )
    parser.add_argument(
        "--portal-url-policy",
        metavar="MODULE:FACTORY",
        help=(
            "Load this local Portal-owned async connection-policy factory. It pins every initial, "
            "redirect and sitemap HTTP connection; browser navigation, browser subresources and "
            "live comparisons are unsupported, and challenge browser escalation is disabled."
        ),
    )
    parser.add_argument(
        "--memory-high-watermark",
        type=percentage,
        default=85.0,
        help="Reduce worker concurrency when system memory usage reaches this percent",
    )
    parser.add_argument(
        "--memory-recovery-watermark",
        type=percentage,
        default=70.0,
        help="Restore worker concurrency once system memory usage drops to this percent",
    )
    parser.add_argument("--http-backend", choices=["aiohttp", "curl_cffi"], help="HTTP backend")
    parser.add_argument(
        "--impersonate",
        dest="curl_impersonate",
        default="",
        metavar="TARGET",
        help="curl_cffi only: browser TLS/HTTP fingerprint to present (e.g. chrome, safari, "
        "firefox). Pass 'none' to disable. For authorised measurement of how a CDN or origin "
        "treats a browser-like client; not a bypass kit. When set, the User-Agent is not "
        "overridden unless --custom-ua is also given, and robots.txt is matched against the "
        "'*' group only; --custom-ua sets the token.",
    )
    parser.add_argument(
        "--custom-ua",
        "--user-agent",
        dest="custom_ua",
        help="User-Agent to send, for authorised measurement of how a site treats a given "
        "client. A spoofed search-engine User-Agent is NOT evidence of how that search "
        "engine actually treats the site.",
    )
    authorisation = parser.add_argument_group("Authorisation and scope manifest")
    authorisation.add_argument(
        "--scope-manifest",
        metavar="PATH",
        help=(
            "Path to a crawler-cli/scope-manifest/1 JSON document declaring the operator's asserted "
            "authorisation: exact origins, path prefixes, methods, and a mandatory UTC validity window. "
            "The manifest is read and validated before any network activity, and every URL class "
            "(seed, discovered link, sitemap, robots.txt, redirect hop, probe) is checked against it. "
            "Existing scope flags may narrow it and can never widen it. This records operator "
            "ATTESTATION only: it is not proof of legal permission and does not replace organisational "
            "approval. Ordinary technical-SEO crawling does not require it."
        ),
    )
    destination = parser.add_argument_group("Destination-network safety")
    destination.add_argument(
        "--destination-guard",
        choices=["off", "resolver", "pinned"],
        default="resolver",
        help="Destination-address guard (default: resolver). Use off only for a trusted environment.",
    )
    destination.add_argument(
        "--allow-private-network",
        action="store_true",
        help="Permit private destinations explicitly authorised by the scope manifest.",
    )
    destination.add_argument(
        "--allow-network-cidr",
        dest="allow_network_cidrs",
        action="append",
        default=[],
        metavar="CIDR",
        help="Permit this exact private or loopback CIDR (repeatable; also requires --allow-private-network).",
    )
    authorisation.add_argument(
        "--confirm-ignore-robots",
        action="store_true",
        help=(
            "Explicit confirmation that accompanies --ignore-robots when a scope manifest is active. "
            "The manifest's allow_ignore_robots permits the choice; this flag makes it. Both are "
            "required, and the default remains to honour robots.txt and its crawl-delay."
        ),
    )
    parser.add_argument(
        "--ignore-robots",
        action="store_true",
        help=(
            "Explicit robots.txt override for an authorised job. The default remains to honour robots "
            "and crawl-delay. With --scope-manifest, this is accepted only when the manifest sets "
            "allow_ignore_robots and --confirm-ignore-robots are also supplied."
        ),
    )
    parser.add_argument("--offsite", action="store_true", help="Follow off-site links")
    parser.add_argument(
        "--allowed-hosts",
        default="",
        help="Comma-separated additional hosts, including CDN Sitemap: hosts",
    )
    parser.add_argument("--path-restriction", help="Restrict crawl to paths containing this string")
    parser.add_argument(
        "--path-exclude",
        help="Comma-separated path prefixes to exclude (e.g. /news/,/admin/)",
    )
    cb = parser.add_argument_group("Circuit breaker (per-host)")
    cb.add_argument(
        "--circuit-breaker-threshold",
        type=positive_int,
        default=None,
        help=(
            "Consecutive per-host failures before the breaker opens "
            f"(default {CB_THRESHOLD_DEFAULT}; env CRAWLER_CLI_CB_THRESHOLD)"
        ),
    )
    cb.add_argument(
        "--circuit-breaker-recovery-seconds",
        type=positive_float,
        default=None,
        help=(
            "Seconds an open breaker waits before a half-open retry "
            f"(default {CB_RECOVERY_SECONDS_DEFAULT}; env CRAWLER_CLI_CB_RECOVERY_SECONDS)"
        ),
    )
    cb.add_argument(
        "--no-circuit-breaker",
        action="store_true",
        help="Disable the per-host circuit breaker entirely (env CRAWLER_CLI_CB_ENABLED=0)",
    )
    adaptive = parser.add_argument_group("Adaptive rate control (ticket 261)")
    adaptive.add_argument(
        "--adaptive-rate",
        action="store_true",
        help=(
            "Calibrate origin TTFB before crawling, then slow down (never speed up past the "
            "configured concurrency/rate) on 429, 503, Retry-After or TTFB degradation, and "
            "report crawl-budget pressure in the run summary."
        ),
    )
    adaptive.add_argument(
        "--adaptive-calibration-requests",
        type=non_negative_int,
        default=5,
        help="Pre-crawl probe requests per seed origin (0-20, default 5; 0 learns the baseline at runtime).",
    )
    adaptive.add_argument(
        "--adaptive-ttfb-factor",
        type=positive_float,
        default=2.5,
        help="Throttle when rolling median TTFB exceeds this multiple of baseline (default 2.5).",
    )
    adaptive.add_argument(
        "--adaptive-max-retry-after",
        type=positive_float,
        default=60.0,
        help="Cap on a single Retry-After or backoff pause in seconds (default 60).",
    )
    parser.add_argument("--archive-org-check", action="store_true", help="Seed from archive.org + run audit")
    parser.add_argument("--skip-sitemaps", action="store_true", help="Skip sitemap discovery")
    js_discovery = parser.add_argument_group("Static JavaScript URL discovery")
    js_discovery.add_argument(
        "--discover-js-urls",
        action="store_true",
        help=(
            "Inventory static URL-like string literals from inline and linked JavaScript. "
            "Candidates are evidence only and are not crawled."
        ),
    )
    js_discovery.add_argument(
        "--follow-js-urls",
        action="store_true",
        help=(
            "Also enqueue strict page-like JavaScript URL candidates in open crawls; "
            "implies --discover-js-urls. API, action and asset candidates remain inventory only."
        ),
    )
    js_discovery.add_argument(
        "--max-js-files-per-page",
        type=non_negative_int,
        default=MAX_JAVASCRIPT_FILES_PER_PAGE_DEFAULT,
        help=(
            "Maximum linked JavaScript files fetched per HTML page "
            f"(default {MAX_JAVASCRIPT_FILES_PER_PAGE_DEFAULT}; 0 = inline only)."
        ),
    )
    js_discovery.add_argument(
        "--max-js-bytes",
        type=positive_int,
        default=MAX_JAVASCRIPT_BYTES_DEFAULT,
        help=(f"Maximum bytes scanned from each linked JavaScript response (default {MAX_JAVASCRIPT_BYTES_DEFAULT})."),
    )
    js_discovery.add_argument(
        "--max-js-candidates-per-page",
        type=positive_int,
        default=MAX_JAVASCRIPT_CANDIDATES_PER_PAGE_DEFAULT,
        help=(
            "Maximum JavaScript URL evidence records retained per page "
            f"(default {MAX_JAVASCRIPT_CANDIDATES_PER_PAGE_DEFAULT})."
        ),
    )
    js_discovery.add_argument(
        "--js-relative-base",
        choices=("document", "document-and-asset"),
        default="document",
        help=(
            "Resolve relative JS candidates against the document (default), or against both "
            "document and linked asset for maximum recall and more likely phantom paths."
        ),
    )
    static_discovery = parser.add_argument_group("Static CSS and speculative URL discovery")
    static_discovery.add_argument(
        "--discover-css-urls",
        action="store_true",
        help="Inventory URL tokens from inline, linked and bounded imported CSS; do not crawl them.",
    )
    static_discovery.add_argument(
        "--discover-style-attributes",
        action="store_true",
        help="Also scan style attributes; implies --discover-css-urls.",
    )
    static_discovery.add_argument(
        "--follow-speculative-urls",
        action="store_true",
        help=(
            "Enqueue strict page-like JS/CSS candidates in open crawls; implies both discovery modes. "
            "API, action and asset candidates remain inventory only."
        ),
    )
    static_discovery.add_argument(
        "--max-css-files-per-page",
        type=non_negative_int,
        default=MAX_CSS_FILES_PER_PAGE_DEFAULT,
        help=f"Maximum linked/imported stylesheets fetched per page (default {MAX_CSS_FILES_PER_PAGE_DEFAULT}).",
    )
    static_discovery.add_argument(
        "--max-css-bytes",
        type=positive_int,
        default=MAX_CSS_BYTES_DEFAULT,
        help=f"Maximum bytes scanned from each linked stylesheet (default {MAX_CSS_BYTES_DEFAULT}).",
    )
    static_discovery.add_argument(
        "--max-css-candidates-per-page",
        type=positive_int,
        default=MAX_CSS_CANDIDATES_PER_PAGE_DEFAULT,
        help=f"Maximum CSS URL evidence records retained per page (default {MAX_CSS_CANDIDATES_PER_PAGE_DEFAULT}).",
    )
    static_discovery.add_argument(
        "--max-css-import-depth",
        type=non_negative_int,
        default=MAX_CSS_IMPORT_DEPTH_DEFAULT,
        help=f"Maximum linked @import traversal depth (default {MAX_CSS_IMPORT_DEPTH_DEFAULT}).",
    )
    static_discovery.add_argument(
        "--max-outstanding-speculative-per-host",
        type=non_negative_int,
        default=MAX_OUTSTANDING_SPECULATIVE_PER_HOST_DEFAULT,
        help=(
            "Maximum queued/pending speculative page candidates per host "
            f"(default {MAX_OUTSTANDING_SPECULATIVE_PER_HOST_DEFAULT}; 0 disables admission)."
        ),
    )
    render_discovery = parser.add_argument_group("Render-time URL discovery")
    render_discovery.add_argument(
        "--render-discover",
        action="store_true",
        help=(
            "Inventory browser network requests and hydrated-only anchors. HTTP backends render only "
            "link-poor/script-heavy pages; network observations are never crawled."
        ),
    )
    render_discovery.add_argument(
        "--follow-rendered-links",
        action="store_true",
        help="Enqueue hydrated-only <a href> deltas in open crawls; implies --render-discover.",
    )
    render_discovery.add_argument(
        "--render-discover-max-raw-links",
        type=non_negative_int,
        default=4,
        help="Maximum raw crawlable links for selective HTTP rendering (default 4).",
    )
    render_discovery.add_argument(
        "--render-discover-min-scripts",
        type=non_negative_int,
        default=3,
        help="Minimum raw script elements for selective HTTP rendering (default 3).",
    )
    render_discovery.add_argument(
        "--max-render-discovery-pages",
        type=non_negative_int,
        default=MAX_RENDER_DISCOVERY_PAGES_DEFAULT,
        help=f"Maximum auxiliary render passes per run (default {MAX_RENDER_DISCOVERY_PAGES_DEFAULT}).",
    )
    render_discovery.add_argument(
        "--max-render-discovery-concurrency",
        type=positive_int,
        default=1,
        help="Maximum simultaneous auxiliary render passes (default 1).",
    )
    render_discovery.add_argument(
        "--max-render-requests-per-page",
        type=positive_int,
        default=MAX_RENDER_REQUESTS_PER_PAGE_DEFAULT,
        help=f"Maximum browser request evidence records per page (default {MAX_RENDER_REQUESTS_PER_PAGE_DEFAULT}).",
    )
    render_discovery.add_argument(
        "--max-render-links-per-page",
        type=positive_int,
        default=MAX_RENDER_LINKS_PER_PAGE_DEFAULT,
        help=f"Maximum hydrated-only link evidence records per page (default {MAX_RENDER_LINKS_PER_PAGE_DEFAULT}).",
    )
    parser.add_argument(
        "--extraction-rules",
        help="Path to a JSON file of custom extraction rules (CSS/XPath/regex). "
        "Results are stored in the content.custom_data JSONB column.",
    )
    parser.add_argument(
        "--skip-amp-variants",
        action="store_true",
        help="Do not enqueue AMP-shaped URLs (a /amp path tail or amp=1 query param) at "
        "discovery time, saving crawl budget (ticket 103). Default OFF: crawl-and-classify "
        "so AMP canonical-hygiene reporting keeps working.",
    )
    parser.add_argument(
        "--follow-asset-links",
        action="store_true",
        help="Fetch <a href> links to static assets (images, CSS/JS, fonts, media) as if they were pages. "
        "Default OFF: they are recorded as discovered but not fetched. PDFs are always crawled.",
    )
    parser.add_argument("--cms-detection", action="store_true", help="Enable CMS platform detection")
    parser.add_argument(
        "--analytics-detection", action="store_true", help="Enable analytics / tag manager / pixel detection"
    )
    parser.add_argument(
        "--analytics-expected-id",
        action="append",
        default=[],
        help="Expected analytics identifier (e.g. GTM-ABC123, G-XYZ). Repeatable.",
    )
    obscura = parser.add_argument_group("Obscura browser backend")
    obscura.add_argument("--obscura", action="store_true", help="Use Obscura as the JS backend (implies --js)")
    obscura.add_argument("--obscura-binary", default=argparse.SUPPRESS, help="Path to the obscura binary")
    obscura.add_argument("--obscura-host", default=argparse.SUPPRESS, help="Obscura host")
    obscura.add_argument("--obscura-port", type=positive_int, default=argparse.SUPPRESS, help="Obscura port")
    obscura.add_argument("--obscura-proxy", default=argparse.SUPPRESS, help="Proxy URL for Obscura")
    obscura.add_argument("--obscura-workers", type=positive_int, default=argparse.SUPPRESS, help="Obscura worker count")
    obscura.add_argument(
        "--obscura-stealth",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Explicitly enable Obscura stealth, so the browser presents as an ordinary "
        "browser client. For authorised measurement of how a CDN or origin treats such a "
        "client; not a bypass kit.",
    )
    obscura.add_argument(
        "--no-obscura-stealth",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Explicitly disable Obscura stealth",
    )
    obscura.add_argument(
        "--obscura-unmanaged",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Connect to an already-running Obscura instance; do not spawn/kill it",
    )
    obscura.add_argument(
        "--obscura-fetch",
        action="store_true",
        default=argparse.SUPPRESS,
        help=(
            "Fetch via the one-shot 'obscura fetch' subprocess per request "
            "instead of a persistent CDP browser connection. More robust where "
            "connect_over_cdp/goto can hang; no obscura serve / port needed."
        ),
    )
    parser.add_argument("--output-dir", type=Path, help="Directory for CSV/JSON output")
    parser.add_argument(
        "--save-to",
        help="Path to save portable crawl results (.ndjson or .json; companion metadata sidecar written alongside)",
    )
    parser.add_argument(
        "--allow-persist-failures",
        action="store_true",
        help=(
            "Best-effort durability: exit 0 even when some pages failed to persist "
            "(ticket 092). Default is non-zero so automation notices incomplete DB writes."
        ),
    )
    parser.add_argument("--csv-file", help="CSV file containing URLs to crawl")
    parser.add_argument("--csv-column", default="url", help="CSV column containing URLs")
    parser.add_argument(
        "--csv-seed",
        action="store_true",
        help="Treat CSV URLs as seeds for an open crawl (follow links/sitemaps)",
    )
    parser.add_argument(
        "--content-hashing",
        action="store_true",
        help="Store SHA256 + SimHash fingerprints of normalized page text in content table",
    )
    parser.add_argument(
        "--no-html-compression",
        action="store_true",
        help="Store page HTML as raw UTF-8 bytes instead of gzip",
    )
    parser.add_argument(
        "--no-store-html",
        action="store_true",
        help="Skip persisting raw HTML (structured extraction + hashes still stored)",
    )
    proxy = parser.add_argument_group(
        "Proxy",
        description="Egress selection for authorised crawls: choose where requests come "
        "from, and observe how a CDN or origin treats a browser-like client from that "
        "egress. Not a bypass kit; egress is never changed in a loop until a blocked "
        "request returns 200.",
    )
    proxy.add_argument(
        "--proxy",
        help="Proxy URL routed through all backends (e.g. http://host:8080, "
        "socks5://host:1080), selecting the egress for an authorised crawl. "
        "Credentials may be embedded or passed via --proxy-auth.",
    )
    proxy.add_argument(
        "--proxy-auth",
        metavar="USER:PASSWORD",
        help="Proxy credentials when not embedded in --proxy.",
    )
    proxy.add_argument(
        "--proxy-file",
        help="File with one proxy URL per line; rotated across requests in list "
        "mode (ticket 045) to spread load across the operator's own egress. Not for "
        "evading rate limits or bot management. Takes precedence over --proxy.",
    )
    proxy.add_argument(
        "--proxy-mode",
        choices=["list", "gateway"],
        default=None,
        help="'gateway' = a single residential rotating-gateway endpoint (set "
        "via --proxy) whose IP rotates server-side per request; never evicted, "
        "retried on failure (ticket 072). 'list' = client-side pool from "
        "--proxy-file/--proxy (ticket 045). Default: gateway when only --proxy "
        "is set, else list.",
    )
    proxy.add_argument(
        "--proxy-gateway-max-retries",
        type=non_negative_int,
        default=2,
        help="gateway mode: extra retries through the gateway on a failed fetch "
        "(each retry gets a fresh exit IP). Default 2.",
    )
    proxy.add_argument(
        "--proxy-rotation",
        choices=["round-robin", "per-host"],
        default="round-robin",
        help="list mode: rotation strategy: round-robin (per request) or "
        "per-host (sticky per target host). Default round-robin.",
    )
    proxy.add_argument(
        "--proxy-max-failures",
        type=non_negative_int,
        default=3,
        help="Consecutive failures before a pool proxy is put on cooldown (default 3).",
    )
    proxy.add_argument(
        "--proxy-cooldown",
        type=non_negative_float,
        default=60.0,
        dest="proxy_cooldown_seconds",
        help="Seconds an evicted pool proxy stays out of rotation (default 60).",
    )
    cookies = parser.add_argument_group("Session cookies")
    cookies.add_argument(
        "--cookie",
        action="append",
        default=[],
        dest="cookies",
        metavar="NAME=VALUE",
        help="Session cookie to send with every crawled URL. Repeatable; a single value may also contain "
        "';'-joined pairs. A redirect keeps it only within the registrable domain first requested and "
        "never from https to http. The configured value wins over a same-named cookie the site sets. "
        "A --header Cookie is merged by name: both keep their own scope, --cookie wins a clash. Of "
        "configured cookies with one name, the longest path wins, then the most specific domain (one "
        "with no domain ranks last), then the last given.",
    )
    cookies.add_argument(
        "--cookies-file",
        help="Load cookies from a JSON (dev-tools / storageState) or Netscape "
        "cookies.txt file. Domain/path attributes are honoured per-request "
        "(see --no-cookie-scoping).",
    )
    cookies.add_argument(
        "--no-cookie-scoping",
        action="store_true",
        help="Send all cookies to every host as one flat Cookie header, "
        "ignoring their domain/path attributes (legacy ticket-028 behaviour). Redirects are scoped as "
        "for --cookie.",
    )
    auth = parser.add_argument_group("HTTP authentication")
    auth.add_argument("--auth-type", choices=["basic", "bearer"], help="Authentication type")
    auth.add_argument("--auth-username", help="Username for basic auth")
    auth.add_argument("--auth-password", help="Password for basic auth")
    auth.add_argument("--auth-password-env", help="Read the basic auth password from this environment variable")
    auth.add_argument("--auth-password-file", help="Read the basic auth password from this file")
    auth.add_argument("--auth-token", help="Bearer token or password fallback")
    auth.add_argument("--auth-token-env", help="Read the bearer token from this environment variable")
    auth.add_argument("--auth-token-file", help="Read the bearer token from this file")
    auth.add_argument(
        "--header",
        dest="request_header",
        action="append",
        default=[],
        metavar="'Name: Value'",
        help="Extra request header to send on requests to the primary seed host (repeatable). "
        "Only a User-Agent here is also sent to robots.txt and matched against its rules. Nothing here is "
        "sent on requests addressed to other hosts; a redirect keeps it only "
        "within the registrable domain first requested and never from https to http (User-Agent "
        "is always kept). With --js, a User-Agent here is sent on requests only: "
        "navigator.userAgent may differ from it. Use for pre-issued crawler credentials "
        "such as Shopify Web Bot Auth Signature, Signature-Input and Signature-Agent headers.",
    )
    auth.add_argument(
        "--headers-file",
        dest="request_headers_file",
        metavar="PATH",
        help="File of extra request headers: a JSON object or 'Name: Value' lines ('#' comments "
        "allowed). Same scoping as --header; --header values override the file. Keeps "
        "credential-like header values out of process argv.",
    )
    _add_postgres_args(parser)


def _json_ld_compatibility_counts(job: "CrawlJobResult") -> tuple[int, int, int]:
    """Return warning blocks, parse-error blocks, and affected page count."""
    warning_blocks: set[tuple[str, str]] = set()
    error_blocks: set[tuple[str, str]] = set()
    affected_pages: set[str] = set()
    for result in job.results:
        if result.extracted is None:
            continue
        for item in result.extracted.schema_data:
            if item.get("format") != "json-ld":
                continue
            fallback_position = str(item.get("position", "0")).split("-", 1)[0]
            for diagnostic in item.get("compatibility_diagnostics", []) or []:
                if not isinstance(diagnostic, dict):
                    continue
                code = diagnostic.get("code")
                position = str(diagnostic.get("script_position", fallback_position))
                identity = (result.final_url, position)
                if code == "jsonld_possible_double_escape":
                    warning_blocks.add(identity)
                elif code == "jsonld_invalid_after_html_unescape":
                    error_blocks.add(identity)
                else:
                    continue
                affected_pages.add(result.final_url)
    return len(warning_blocks), len(error_blocks), len(affected_pages)


async def _run_crawl(args: argparse.Namespace) -> int:
    seeds = _collect_seed_urls(args)
    if not seeds and not args.csv_file:
        _err("Error: provide a seed URL, one or more --seed-url values, or --csv-file")
        return EXIT_VALIDATION
    if args.csv_file and not seeds and not args.csv_seed:
        csv_urls = load_urls_from_csv(args.csv_file, column=args.csv_column, refuse_credentials=True)
        if not csv_urls:
            _err("Error: CSV contains no crawl URLs")
            return EXIT_VALIDATION
        args.url = csv_urls[0]
        seeds = _collect_seed_urls(args)
    if args.resume and args.crawl_run_id:
        _err("Error: use --resume RUN_ID or --crawl-run-id for a new run, not both")
        return EXIT_VALIDATION

    try:
        config = _build_config(args)
    except ValueError as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    config.default_open_crawl_limit = args.max_pages

    # Ticket 148: operator-supplied inputs are validated as a whole before a
    # backend or a store exists. A mixed valid/invalid set is refused entirely
    # rather than silently reduced, so a run never reports success while quietly
    # omitting part of what was asked for.
    if config.scope_predicate is not None:
        from .authorisation import assert_inputs_in_scope, describe_manifest

        try:
            assert_inputs_in_scope(config.scope_predicate, seeds, label="seed")
            assert_inputs_in_scope(config.scope_predicate, config.csv_urls, label="CSV input")
        except ValueError as exc:
            _err(f"Error: {exc}")
            return EXIT_VALIDATION
        print(describe_manifest(config.scope_predicate.manifest))

    guard_capabilities = destination_capabilities(
        guard=config.destination_guard,
        backend=config.backend,
        proxy_configured=bool(config.proxy or config.proxies),
        portal_policy=config.portal_connection_policy is not None,
    )
    if config.destination_guard != "off" and guard_capabilities.limitations:
        # The guard is enabled but does not cover what the operator would
        # reasonably assume. Say so rather than letting the flag imply cover.
        for limitation in guard_capabilities.limitations:
            logger.warning("DESTINATION GUARD LIMITED: %s", limitation)

    if config.allow_private_network:
        networks = ", ".join(config.allow_network_cidrs) if config.allow_network_cidrs else "all RFC1918/IPv6 ULA"
        logger.warning(
            "PRIVATE-NETWORK ACCESS ENABLED for %s; scope-manifest permission and explicit invocation intent are active",
            networks,
        )

    if config.circuit_breaker_enabled:
        logger.info(
            "Circuit breaker: enabled (threshold=%d, recovery=%.1fs)",
            config.circuit_breaker_failure_threshold,
            config.circuit_breaker_recovery_seconds,
        )
    else:
        logger.info("Circuit breaker: disabled")

    if args.archive_org_check and not _postgres_config_supplied(args):
        _err("Error: --archive-org-check requires PostgreSQL configuration")
        return EXIT_VALIDATION

    if _postgres_config_supplied(args):
        store: AsyncpgStore | MemoryStore | None = _store_from_args(args)
        await store.initialize()
    else:
        store = MemoryStore()
    engine = CrawlEngine(config, store=store)

    # Install SIGINT/SIGTERM handlers: first signal requests a clean drain,
    # second signal cancels hard (ticket-064).  Handlers are removed on exit.
    import signal as _signal

    _sig_count = 0

    def _stop_handler(signum: int, _frame: object) -> None:
        nonlocal _sig_count
        _sig_count += 1
        if _sig_count == 1:
            logger.warning("Interrupt received — draining in-flight work, press again to force quit")
            engine.request_stop()
        else:
            raise KeyboardInterrupt

    _orig_sigint = _signal.signal(_signal.SIGINT, _stop_handler)
    _orig_sigterm = _signal.signal(_signal.SIGTERM, _stop_handler)

    save_to = args.save_to
    if save_to and not Path(save_to).suffix:
        save_to = f"{save_to}.ndjson"

    _exit_code = 0
    try:
        if config.csv_urls and not config.csv_seed_mode:
            try:
                job = await engine.crawl_list(config.csv_urls, save_to=save_to, run_id=args.crawl_run_id)
            except CrawlRunSelectionError as exc:
                _err(f"Error: {exc}")
                return EXIT_VALIDATION
        else:
            try:
                job = await engine.crawl_open(
                    seeds,
                    save_to=save_to,
                    run_id=args.resume or args.crawl_run_id,
                    resume=bool(args.resume),
                    allow_run_config_mismatch=args.allow_run_config_mismatch,
                )
            except CrawlRunSelectionError as exc:
                _err(f"Error: {exc}")
                return EXIT_VALIDATION
        _exit_code = resolve_crawl_exit_code(
            job,
            allow_persist_failures=bool(getattr(args, "allow_persist_failures", False)),
        )
        persist_errors = job.persist_error_count
        label = "Crawl interrupted" if job.interrupted else "Crawl complete"
        durability_label = {
            "durable": "durable",
            "partially_durable": "partially durable",
            "saved_output_only": "saved-output-only",
        }[job.durability]
        summary = (
            f"{label}: {job.crawled_count} crawled, {job.blocked_count} blocked by robots, "
            f"durability={durability_label}"
        )
        if job.refresh_skipped_count:
            summary += f", {job.refresh_skipped_count} skipped (fresh within --refresh-days)"
        if job.retry_attempts:
            summary += f", {job.retry_attempts} transient retries"
        if job.challenge_blocked_count:
            summary += f", {job.challenge_blocked_count} blocked by bot-challenge"
        if job.javascript_url_candidate_count:
            summary += f", {job.javascript_url_candidate_count} JS URL candidates"
        if job.javascript_url_enqueued_count:
            summary += f", {job.javascript_url_enqueued_count} JS candidates enqueued"
        if job.css_url_candidate_count:
            summary += f", {job.css_url_candidate_count} CSS URL candidates"
        if job.css_url_enqueued_count:
            summary += f", {job.css_url_enqueued_count} CSS candidates enqueued"
        if job.speculative_capped_count:
            summary += f", {job.speculative_capped_count} speculative candidates host-capped"
        if job.render_url_candidate_count:
            summary += f", {job.render_url_candidate_count} render URL candidates"
        if job.render_dom_enqueued_count:
            summary += f", {job.render_dom_enqueued_count} rendered links enqueued"
        json_ld_warnings, json_ld_errors, json_ld_pages = _json_ld_compatibility_counts(job)
        if json_ld_warnings or json_ld_errors:
            summary += (
                f", JSON-LD compatibility: {json_ld_warnings} possible-double-escape blocks, "
                f"{json_ld_errors} invalid-after-unescape blocks on {json_ld_pages} pages"
            )
        if persist_errors:
            summary += f", {persist_errors} persist failures"
            if job.persist_failed_urls:
                preview = scrub_text(", ".join(job.persist_failed_urls[:5]))
                if persist_errors > 5:
                    preview += ", ..."
                summary += f" [{preview}]"
            if args.save_to:
                summary += f" (results in {args.save_to})"
            elif job.durability == "saved_output_only":
                summary += " (in-memory results only)"
        if job.frontier_mark_done_error_count:
            summary += f", {job.frontier_mark_done_error_count} frontier mark-done failures pending for --resume"
        if job.run_id:
            summary += f" (run {job.run_id})"
        print(summary)
        pressure_line = format_pressure_summary(job.crawl_budget_pressure)
        if pressure_line:
            print(pressure_line)

        if getattr(args, "intent_signatures", False):
            if isinstance(store, AsyncpgStore):
                from .intent_signature import backfill_intent_signatures

                sig_result = await backfill_intent_signatures(store)
                print(
                    f"Intent signatures: processed={sig_result.processed} "
                    f"updated={sig_result.updated} unchanged={sig_result.unchanged}"
                )
            else:
                _err("Note: --intent-signatures needs PostgreSQL; skipped for in-memory crawl.")

        if args.archive_org_check and seeds:
            seen_domains: set[str] = set()
            for seed in seeds:
                domain = host_and_port(seed)
                if not domain or domain in seen_domains:
                    continue
                seen_domains.add(domain)
                audit = await audit_archive_urls(domain, store, config, output_dir=args.output_dir)
                print(f"Archive audit [{domain}]: {audit.archive_url_count} historical URLs")
                logger.info("  Missing: %d", len(audit.missing_urls))
                logger.info("  Legacy issues: %d", len(audit.legacy_issues))
                if args.output_dir:
                    logger.info("  CSVs written to %s", args.output_dir)
    finally:
        _signal.signal(_signal.SIGINT, _orig_sigint)
        _signal.signal(_signal.SIGTERM, _orig_sigterm)
        await engine.close()
        await store.close()
    return _exit_code


async def _run_embeddings(args: argparse.Namespace) -> int:
    if args.provider == "sentence-transformers":
        return await _run_local_embeddings(args)

    api_key = args.api_key or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        _err("Error: set --api-key or OPENAI_API_KEY")
        return 2

    model = args.model or "text-embedding-3-small"
    batch_size = args.batch_size or 10
    store = _store_from_args(args)
    await store.initialize()

    try:
        run_id = await store.resolve_reporting_run_id(args.crawl_run_id)
        urls = None
        if args.urls:
            urls = args.urls
        result = await generate_embeddings_for_store(
            store,
            api_key=api_key,
            model=model,
            batch_size=batch_size,
            delay_seconds=args.delay,
            skip_existing=not args.force,
            urls=urls,
            run_id=run_id,
        )
        print(f"Embeddings complete: processed={result.processed} skipped={result.skipped} failed={result.failed}")
        if result.errors:
            print("Errors:")
            for error in result.errors[:10]:
                print(f"  - {scrub_text(str(error))}")
    finally:
        await store.close()
    return 0


async def _run_local_embeddings(args: argparse.Namespace) -> int:
    from .embeddings import (
        DEFAULT_LOCAL_MODEL,
        generate_signature_embeddings_for_store,
    )

    model = args.model or DEFAULT_LOCAL_MODEL
    source = args.source or "signature"
    batch_size = args.batch_size or 64

    store = _store_from_args(args)
    await store.initialize()
    try:
        run_id = await store.resolve_reporting_run_id(args.crawl_run_id)
        result = await generate_signature_embeddings_for_store(
            store,
            model=model,
            revision=args.model_revision,
            batch_size=batch_size,
            force=args.force,
            urls=args.urls or None,
            source=source,
            run_id=run_id,
        )
    finally:
        await store.close()

    print(
        f"Embeddings complete (sentence-transformers, model={model}, source={source}): "
        f"processed={result.processed} skipped={result.skipped} failed={result.failed}"
    )
    if result.errors:
        print("Errors:")
        for error in result.errors[:10]:
            print(f"  - {scrub_text(str(error))}")
    return 1 if result.failed else 0


async def _run_backfill_signatures(args: argparse.Namespace) -> int:
    from .intent_signature import backfill_intent_signatures

    store = _store_from_args(args)
    await store.initialize()
    try:
        run_id = await store.resolve_reporting_run_id(args.crawl_run_id)
        result = await backfill_intent_signatures(
            store,
            urls=args.urls or None,
            boilerplate_share=args.boilerplate_share,
            min_words=args.min_words,
            dry_run=args.dry_run,
            run_id=run_id,
        )
    finally:
        await store.close()

    suffix = " (dry-run)" if args.dry_run else ""
    print(
        f"Intent signatures{suffix}: processed={result.processed} "
        f"updated={result.updated} unchanged={result.unchanged} "
        f"low_confidence={result.low_confidence} no_text={result.no_text}"
    )
    if result.by_method:
        methods = ", ".join(f"{k}={v}" for k, v in sorted(result.by_method.items()))
        print(f"  extraction: {methods}")
    return 0


async def _run_hreflang_groups(args: argparse.Namespace) -> int:
    from .hreflang_groups import build_and_store_identity

    store = _store_from_args(args)
    await store.initialize()
    try:
        run_id = await store.resolve_reporting_run_id(args.crawl_run_id)
        result = await build_and_store_identity(store, run_id=run_id)
    finally:
        await store.close()

    print(
        f"Hreflang identity: {result.groups} groups covering {result.grouped_urls} "
        f"of {result.pages} pages; {result.variants} URL variants folded into "
        f"{result.representatives} representatives; "
        f"{result.reciprocity_issues} reciprocity issues."
    )
    return 0


async def _run_intent_overlap(args: argparse.Namespace) -> int:
    from .embeddings import MixedModelError
    from .intent_overlap import run_intent_overlap

    try:
        _validate_intent_overlap_numeric_args(args)
    except ValueError as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    html_report = bool(getattr(args, "html_report", False))
    json_report = bool(getattr(args, "json_report", False) or html_report)

    run_args = {
        "threshold": args.threshold,
        "dup_threshold": args.dup_threshold,
        "hreflang_mode": args.hreflang_mode,
        "primary_lang": args.primary_lang,
        "lang_split": not args.no_lang_split,
        "linkage": args.linkage,
        "out": args.out,
        "fail_on": args.fail_on,
        "ann": args.ann,
        "ann_min_pages": args.ann_min_pages,
        "ann_k": args.ann_k,
        "thin_signature_words": args.thin_signature_words,
        "time_sequenced_section": args.time_sequenced_section,
        "json_report": json_report,
        "html_report": html_report,
        "json_min_similarity": args.json_min_similarity,
        "projection_seed": args.projection_seed,
    }

    store = _store_from_args(args)
    await store.initialize()
    try:
        run_id = await store.resolve_reporting_run_id(args.crawl_run_id)
        run = await run_intent_overlap(
            store,
            out_dir=args.out,
            threshold=args.threshold,
            dup_threshold=args.dup_threshold,
            hreflang_mode=args.hreflang_mode,
            primary_lang=args.primary_lang,
            lang_split=not args.no_lang_split,
            linkage=args.linkage,
            fail_on=args.fail_on,
            use_ann=args.ann,
            ann_min_pages=args.ann_min_pages,
            ann_k=args.ann_k,
            thin_signature_words=args.thin_signature_words,
            time_sequenced_sections=args.time_sequenced_section or (),
            run_args=run_args,
            json_report=json_report,
            json_min_similarity=args.json_min_similarity,
            projection_seed=args.projection_seed,
            crawl_run_id=run_id,
        )
    except MixedModelError as exc:
        _err(f"Error: {exc}")
        return 2
    except RuntimeError as exc:
        # e.g. hnswlib missing for --ann, or numpy missing for analysis.
        _err(f"Error: {exc}")
        return 2
    finally:
        await store.close()

    if html_report:
        from pathlib import Path

        from .report_html import write_report_html

        json_path = Path(args.out) / "report_data.json"
        html_path = Path(args.out) / "report.html"
        try:
            write_report_html(json_path, html_path)
            run.written.append(str(html_path))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            _err(f"Error writing HTML report: {exc}")
            return 2

    s = run.result.summary
    tp = s.get("threshold_percentile")
    tnote = f" (threshold {args.threshold} ~ p{tp:.0f} of NN similarity)" if tp is not None else ""
    relation_counts = s.get("relation_counts") or {}
    pc_pairs = relation_counts.get("parent-child", 0)
    pc_note = f" ({pc_pairs} parent-child)" if pc_pairs else ""
    ts_note = (
        f", {s.get('time_sequenced_pairs', 0)} time-sequenced pairs excluded from duplicate gating"
        if args.time_sequenced_section
        else ""
    )
    print(
        f"intent-overlap: {s.get('embedded', 0)} embedded pages, "
        f"{s.get('overlap_pairs', 0)} pairs{pc_note}, {s.get('clusters', 0)} clusters, "
        f"{s.get('duplicate_pages', 0)} duplicate pages "
        f"({s.get('suppressed_pairs', 0)} intra-hreflang pairs suppressed){ts_note}{tnote}"
    )
    param_pages = s.get("parameterised_pages", 0)
    if param_pages:
        print(
            f"parameterised URLs: {param_pages} pages "
            f"({s.get('parameterised_duplicates', 0)} folded as duplicates of their base, "
            f"{s.get('missing_canonical', 0)} missing a canonical)"
        )
    amp_variants = s.get("amp_variants", 0)
    if amp_variants:
        print(
            f"amp variants: {amp_variants} classified "
            f"({s.get('amp_missing_canonical', 0)} missing a canonical — see amp_issues.csv)"
        )
    print(
        f"  thin content: {s.get('thin_content_pages', 0)} pages downgraded from duplicate risk "
        f"({s.get('thin_pages', 0)} pages below --thin-signature-words "
        f"{s.get('thin_signature_words', args.thin_signature_words)}, "
        f"{s.get('thin_pairs', 0)} thin-vs-thin pairs excluded from --fail-on duplicate)"
    )
    print(f"Reports written to {args.out}/ ({len(run.written)} files)")
    if run.exit_code:
        _err(f"--fail-on {args.fail_on}: findings present (exit {run.exit_code})")
    return run.exit_code


def _run_render_report(args: argparse.Namespace) -> int:
    from pathlib import Path

    from .report_html import write_report_html

    try:
        out = write_report_html(args.data, args.output)
    except FileNotFoundError:
        _err(f"Error: report data not found: {args.data}")
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _err(f"Error rendering report: {exc}")
        return 2
    print(f"Wrote {out} ({Path(out).stat().st_size} bytes)")
    return 0


# --- Saved-crawl JSON schema (ticket 083) -----------------------------------
# TypedDicts describing exactly what serialization.py writes, so mypy checks the
# field types the _load_* deserializers pull back out — replacing the per-field
# arg-type suppressions that widened the payloads to ``Any``.
# Every key is optional at the JSON level (older artifacts omit newer keys, hence
# the tolerant ``.get(..., default)`` reads below); the three the loader
# dereferences unconditionally are ``Required`` so a row missing them is a type
# error rather than a silent ``None``.


class _SavedHreflangLink(TypedDict, total=False):
    hreflang: str
    href: str
    source: Literal["http_header", "html_head", "sitemap"]


class _SavedImageReference(TypedDict, total=False):
    url: str
    source: Literal["img_src", "img_srcset", "picture_source"]
    alt: str | None
    alt_present: bool
    width: int | None
    height: int | None
    loading: str | None
    xpath: str


class _SavedExtracted(TypedDict, total=False):
    title: str | None
    meta_description: str | None
    meta_robots: list[str]
    x_robots_tag: list[str]
    robots_directive_evidence: list[dict[str, object]]
    canonical: str | None
    x_canonical: str | None
    hreflang_links: list[_SavedHreflangLink]
    html_lang: str | None
    headings: dict[str, list[str]]
    text: str
    word_count: int
    metadata: dict[str, Any]
    image_references: list[_SavedImageReference]
    schema_data: list[dict[str, Any]]


class _SavedBrowserRuntime(TypedDict, total=False):
    provider: Literal["chromium", "cdp", "obscura"]
    cdp_endpoint: str | None
    managed: bool | None
    stealth: bool | None
    persistent: bool | None
    channel: str | None
    executable_path: str | None
    user_data_dir: str | None
    profile_directory: str | None
    headless: bool | None


class _SavedDiscoveredLink(TypedDict, total=False):
    href: str
    anchor_text: str | None
    xpath: str
    is_image: bool
    fragment: str | None
    url_parameters: str | None
    original_href: str | None
    rel: list[str]


class _SavedJavaScriptUrlCandidate(TypedDict, total=False):
    url: str
    source_kind: Literal["inline_script", "external_script"]
    script_source: str
    script_index: int | None
    literal_kind: Literal[
        "absolute",
        "protocol_relative",
        "root_relative",
        "path_relative",
        "query_relative",
    ]
    classification: Literal["page", "api", "asset", "action"]
    follow_eligible: bool
    occurrence_count: int
    confidence: Literal["high", "medium", "low"]
    confidence_weight: float
    resolution_base: Literal["document", "asset"]


class _SavedCssUrlCandidate(TypedDict, total=False):
    url: str
    source_kind: Literal["inline_style", "style_attribute", "external_stylesheet"]
    stylesheet_source: str
    style_index: int | None
    token_kind: Literal["url", "import"]
    classification: Literal["page", "api", "asset", "action"]
    follow_eligible: bool
    occurrence_count: int
    confidence: Literal["high", "medium", "low"]
    confidence_weight: float
    resolution_base: Literal["document", "asset"]


class _SavedRenderUrlCandidate(TypedDict, total=False):
    url: str
    source_kind: Literal["render_network", "render_dom"]
    classification: Literal["page", "api", "asset", "action"]
    follow_eligible: bool
    resource_type: str | None
    method: str
    outcome: Literal["issued", "response", "finished", "failed"] | None
    status: int | None
    occurrence_count: int
    confidence: Literal["high", "medium", "low"]


class _SavedResult(TypedDict, total=False):
    requested_url: Required[str]
    final_url: Required[str]
    status: Required[int]
    headers: dict[str, str]
    content_type: str | None
    fetch_backend: str
    extracted: _SavedExtracted | None
    raw_html: str | None
    body_truncated: bool
    wire_bytes: int
    decoded_bytes: int
    accounted_bytes: int
    body_truncation_reason: (
        Literal["max_response_bytes", "max_bytes", "incomplete_content_encoding", "unsupported_content_encoding"] | None
    )
    content_hash_sha256: str | None
    content_hash_simhash: int | None
    discovered_links: list[_SavedDiscoveredLink]
    javascript_url_candidates: list[_SavedJavaScriptUrlCandidate]
    css_url_candidates: list[_SavedCssUrlCandidate]
    speculative_rejection_counts: dict[str, int]
    render_url_candidates: list[_SavedRenderUrlCandidate]
    render_discovery_attempted: bool
    render_discovery_complete: bool | None
    render_discovery_skip_reason: str | None
    allowed_by_robots: bool | None
    skip_reason: str | None
    persist_error: str | None
    challenge: str | None
    browser_runtime: _SavedBrowserRuntime | None
    ttfb_seconds: float | None
    total_duration_seconds: float | None
    custom_data: dict[str, Any] | None
    lcp_ms: float | None
    cls: float | None
    inp_ms: float | None
    redirect_chain: list[dict[str, Any]]


class _SavedJob(TypedDict, total=False):
    mode: Literal["list", "open"]
    seed_urls: list[str]
    saved_to: str | None
    max_urls: int | None
    retry_attempts: int
    interrupted: bool
    run_id: str | None
    frontier_mark_done_failed_urls: list[str]
    crawl_run_status: str | None
    budget_requests_started: int
    budget_wire_bytes: int
    budget_decoded_bytes: int
    budget_accounted_bytes: int
    budget_stop_reason: Literal["max_requests", "max_bytes"] | None
    javascript_url_candidate_count: int
    javascript_url_enqueued_count: int
    css_url_candidate_count: int
    css_url_enqueued_count: int
    speculative_capped_count: int
    render_url_candidate_count: int
    render_dom_enqueued_count: int
    render_discovery_attempt_count: int
    authorization_scope: dict[str, Any] | None
    results: list[_SavedResult]


_OPT_IN_REPORTS = frozenset(
    {
        "js-url-candidates",
        "css-url-candidates",
        "render-url-candidates",
        "render-attempts",
        "stored-html",
        "metadata-duplicates",
        "nonhtml-search-assets",
        "hreflang-validation",
        "semantic-html",
        "profile-indexability-pages",
        "soft404-error-routes",
        "discovery-source-provenance",
        "crawl-depth-pages",
        "performance-pages",
        "empty-anchor-links",
    }
)
_REPORT_NAMES = (
    "orphans",
    "indexability",
    "stored-html",
    "metadata-duplicates",
    "nonhtml-search-assets",
    "hreflang-validation",
    "semantic-html",
    "profile-indexability-pages",
    "soft404-error-routes",
    "discovery-source-provenance",
    "crawl-depth-pages",
    "performance-pages",
    "empty-anchor-links",
    "redirect-chains",
    "hub-pages",
    "slowest",
    "cwv",
    "js-url-candidates",
    "css-url-candidates",
    "render-url-candidates",
    "render-attempts",
    "analytics-inventory",
    "missing-analytics",
    "missing-expected-id",
    "schema-compatibility",
    "image-issues",
    "image-issues-summary",
    "internal-link-quality",
    "tracking-parameter-links",
    "near-duplicates",
    "internal-authority",
)


# Reports that only mean something when the run collected an optional feature (B4).
_REPORT_FEATURES = {
    "missing-analytics": "analytics_detection",
    "missing-expected-id": "analytics_detection",
    "analytics-inventory": "analytics_detection",
    "cwv": "web_vitals",
    "near-duplicates": "content_hashing",
}


async def _fetch_report(reports: CrawlReports, name: str, args: argparse.Namespace) -> list[dict[str, object]]:
    feature = _REPORT_FEATURES.get(name)
    if feature is not None:
        reason = await reports.feature_not_collected(feature)
        if reason is not None:
            # One marker row rather than a misleading "every page is missing
            # analytics" (or an empty, falsely clean) report.
            return [{"status": "not_collected", "reason": reason}]
    if name == "orphans":
        return await reports.orphan_pages()
    if name == "indexability":
        return await reports.indexability_reasons()
    if name == "stored-html":
        return await reports.stored_html_findings()
    if name == "metadata-duplicates":
        return await reports.duplicate_metadata()
    if name == "nonhtml-search-assets":
        return await reports.nonhtml_search_assets()
    if name == "hreflang-validation":
        return await reports.hreflang_validation()
    if name == "semantic-html":
        return await reports.semantic_html_facts()
    if name == "profile-indexability-pages":
        return await reports.profile_indexability_pages()
    if name == "soft404-error-routes":
        return await reports.soft404_error_routes()
    if name == "discovery-source-provenance":
        return await reports.discovery_source_provenance()
    if name == "crawl-depth-pages":
        return await reports.crawl_depth_pages()
    if name == "performance-pages":
        return await reports.performance_pages()
    if name == "empty-anchor-links":
        return await reports.empty_anchor_links()
    if name == "redirect-chains":
        return await reports.redirect_chains()
    if name == "hub-pages":
        return await reports.site_hub_pages(min_outlinks=args.min_outlinks)
    if name == "slowest":
        return await reports.slowest_pages(limit=args.limit)
    if name == "cwv":
        return await reports.worst_cwv_pages(limit=args.limit)
    if name == "js-url-candidates":
        return await reports.javascript_url_candidates()
    if name == "css-url-candidates":
        return await reports.css_url_candidates()
    if name == "render-url-candidates":
        return await reports.render_url_candidates()
    if name == "render-attempts":
        return await reports.render_attempts()
    if name == "analytics-inventory":
        return await reports.analytics_inventory()
    if name == "missing-analytics":
        return await reports.pages_missing_analytics(vendor=args.vendor)
    if name == "missing-expected-id":
        return await reports.pages_missing_expected_id(args.expected_id)
    if name == "schema-compatibility":
        return await reports.schema_compatibility()
    if name == "image-issues":
        return await reports.image_issues()
    if name == "image-issues-summary":
        return await reports.image_issues_summary()
    if name == "internal-link-quality":
        return await reports.internal_link_quality()
    if name == "tracking-parameter-links":
        return await reports.tracking_parameter_links()
    if name == "near-duplicates":
        return await reports.near_duplicates(threshold=args.simhash_threshold, limit=args.similarity_limit)
    if name == "internal-authority":
        return await reports.internal_authority()
    if name == "locale-content-alignment":
        return await reports.locale_content_alignment()
    raise ValueError(f"unknown report: {name}")


def _report_cell(value: object) -> str:
    if value is None:
        return ""
    return str(value)


def _render_report_table(name: str, rows: list[dict[str, object]]) -> str:
    lines = [f"# {name} ({len(rows)} rows)"]
    if not rows:
        lines.append("(no rows)")
        return "\n".join(lines)
    columns = list(rows[0].keys())
    widths = {col: max(len(col), *(len(_report_cell(row.get(col))) for row in rows)) for col in columns}
    lines.append("  ".join(col.ljust(widths[col]) for col in columns).rstrip())
    for row in rows:
        lines.append("  ".join(_report_cell(row.get(col)).ljust(widths[col]) for col in columns).rstrip())
    return "\n".join(lines)


def _emit_report_results(results: dict[str, list[dict[str, object]]], args: argparse.Namespace) -> None:
    if args.format == "json":
        text = json.dumps(results, indent=2, sort_keys=True, default=str)
        if args.out:
            Path(args.out).write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return
    if args.format == "csv":
        import csv as _csv

        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        for name, rows in results.items():
            path = out_dir / f"{name.replace('-', '_')}.csv"
            with path.open("w", encoding="utf-8", newline="") as handle:
                if rows:
                    writer = _csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
                    writer.writeheader()
                    writer.writerows(rows)
            print(f"{name}: {len(rows)} rows -> {path}")
        return
    text = "\n\n".join(_render_report_table(name, rows) for name, rows in results.items())
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


async def _run_report(args: argparse.Namespace) -> int:
    requested = list(dict.fromkeys(args.reports))
    unknown = [name for name in requested if name not in _REPORT_NAMES]
    if unknown:
        _err(f"Error: unknown report(s): {', '.join(unknown)}. Valid reports: {', '.join(_REPORT_NAMES)}")
        return EXIT_VALIDATION
    if not requested:
        # missing-expected-id needs an identifier, so it only joins the default
        # set when --expected-id makes it answerable. JS candidates are an
        # opt-in, potentially high-volume inventory and stay explicitly named,
        # as do the technical-audit inputs, which scan every stored page.
        requested = [
            name
            for name in _REPORT_NAMES
            if (name != "missing-expected-id" or args.expected_id) and name not in _OPT_IN_REPORTS
        ]
    if "missing-expected-id" in requested and not args.expected_id:
        _err("Error: report 'missing-expected-id' requires --expected-id")
        return EXIT_VALIDATION
    if args.format == "csv" and not args.out:
        _err("Error: --format csv requires --out DIRECTORY")
        return EXIT_VALIDATION

    import asyncpg

    store = _store_from_args(args)
    reports = CrawlReports(store, run_id=args.crawl_run_id)
    try:
        results: dict[str, list[dict[str, object]]] = {}
        for name in requested:
            results[name] = await _fetch_report(reports, name, args)
    except asyncpg.exceptions.UndefinedTableError as exc:
        _err(
            f"Error: {exc}. This database has no run-aware snapshot schema — it either "
            "predates snapshots (re-crawl with a current version) or is not a crawler_cli database."
        )
        return EXIT_VALIDATION
    finally:
        await store.close()
    _emit_report_results(results, args)
    return 0


def _deduplicate_known_urls(rows: Sequence[Mapping[str, object]]) -> list[dict[str, str]]:
    normalized = [
        {str(key): str(value) for key, value in row.items() if value is not None}
        for row in rows
        if row.get("url") and row.get("source")
    ]
    unique = {tuple(sorted(row.items())): row for row in normalized}
    return [unique[key] for key in sorted(unique)]


async def _collect_run_current_site_files(
    args: argparse.Namespace,
    reports: CrawlReports,
    run_context: Mapping[str, object],
    *,
    max_live_samples: int,
) -> dict[str, object] | None:
    """Fetch current robots.txt and sitemaps for a stored run's hosts through the guarded engine.

    Network access happens only when the operator asks for it, through
    ``technical-audit --fetch-current-robots-sitemaps`` or
    ``reconcile-sources --fetch-current-sitemaps``. Returns ``None`` after
    printing the error when the run records no origins, or its authorization
    or connection policy cannot be honoured.
    """
    if run_context.get("authorization_scope_active") is True and not args.scope_manifest:
        _err("Error: this crawl run used an authorization scope; current site-file fetching requires --scope-manifest")
        return None
    if run_context.get("portal_connection_policy_active") is True:
        _err("Error: current site-file collection does not reuse the crawl's Portal connection policy")
        return None
    allowed = run_context.get("declared_allowed_hosts", [])
    seeds = run_context.get("seed_origins", [])
    allowed_hosts = {str(host).lower() for host in (allowed if isinstance(allowed, list) else []) if host}
    seed_origins = [str(origin) for origin in seeds] if isinstance(seeds, list) else []
    if not seed_origins:
        _err("Error: the run records no seed origins, so there are no current site files to fetch")
        return None
    historical_rows = await reports.current_site_join_inventory()
    historical_pages = {str(row["url"]): row for row in historical_rows if row.get("url")}
    scope_predicate = None
    if args.scope_manifest:
        from .authorisation import compile_scope_predicate, load_scope_manifest

        scope_predicate = compile_scope_predicate(load_scope_manifest(args.scope_manifest))
    stored_digest = run_context.get("authorization_scope_digest")
    if stored_digest:
        supplied_snapshot = scope_predicate.snapshot() if scope_predicate is not None else None
        supplied_digest = (
            hashlib.sha256(json.dumps(supplied_snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if supplied_snapshot is not None
            else None
        )
        if supplied_digest != stored_digest:
            _err("Error: --scope-manifest does not match the crawl run authorization scope")
            return None
    host_scope = build_site_file_scope(seed_origins, allowed_hosts, scope_predicate)
    current_config = CrawlConfig(
        same_host_only=True,
        allowed_hosts=sorted(allowed_hosts),
        respect_robots_txt=True,
        max_concurrency=2,
        per_host_concurrency=1,
        max_response_bytes=MAX_RESPONSE_BYTES_DEFAULT,
        destination_guard="pinned",
        challenge_escalate_to_browser=False,
        scope_predicate=cast(Any, host_scope),
    )
    current_engine = CrawlEngine(current_config)
    try:
        collected = await collect_current_site_files(
            current_engine,
            seed_origins=seed_origins,
            allowed_hosts=allowed_hosts,
            historical_pages=historical_pages,
            max_sitemaps=args.current_max_sitemaps,
            max_urls=args.current_max_sitemap_urls,
            max_live_samples=max_live_samples,
        )
    finally:
        await current_engine.close()
    return collected


async def _run_reconcile_sources(args: argparse.Namespace) -> int:
    """Join the run's link graph with sitemaps, GSC and backlink URL exports (ticket 262)."""
    from .source_reconciliation import (
        BACKLINK_URL_COLUMNS,
        GSC_URL_COLUMNS,
        SourceInput,
        crawl_sitemap_source,
        current_sitemap_source,
        load_sitemap_files,
        load_url_list,
        reconcile_sources,
        write_reconciliation_csv,
    )

    if args.scope_manifest and not args.fetch_current_sitemaps:
        _err("Error: --scope-manifest requires --fetch-current-sitemaps")
        return EXIT_VALIDATION
    import asyncpg

    sources: list[SourceInput] = []
    try:
        if args.sitemap_files:
            sources.append(load_sitemap_files(args.sitemap_files))
        for label, paths, column, defaults in (
            ("gsc_export", args.gsc_exports, args.gsc_column, GSC_URL_COLUMNS),
            ("backlinks_export", args.backlinks_exports, args.backlinks_column, BACKLINK_URL_COLUMNS),
        ):
            loaded = [load_url_list(path, label=label, column=column, default_columns=defaults) for path in paths]
            if loaded:
                merged = SourceInput(label=label, urls={url: [] for item in loaded for url in item.urls})
                merged.metadata = {
                    "label": label,
                    "inputs": [item.metadata for item in loaded],
                    "unique_url_count": len(merged.urls),
                    "complete": True,
                }
                sources.append(merged)
    except (OSError, ValueError, csv.Error) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    store = _store_from_args(args)
    reports = CrawlReports(store, run_id=args.crawl_run_id)
    try:
        run_id = await reports._run_id()
        run_context = await reports.technical_audit_context()
        inventory = await reports.source_reconciliation_inventory()
        if not args.no_crawl_sitemap_provenance:
            sources.append(crawl_sitemap_source(inventory["crawl_sitemap_urls"]))
        if args.fetch_current_sitemaps:
            collected = await _collect_run_current_site_files(args, reports, run_context, max_live_samples=0)
            if collected is None:
                return EXIT_VALIDATION
            records, graph_urls = project_current_site_files(collected)
            sources.append(current_sitemap_source(graph_urls, records[0] if records else {}))
    except asyncpg.exceptions.UndefinedTableError as exc:
        _err(
            f"Error: {exc}. This database has no run-aware snapshot schema — it either "
            "predates snapshots (re-crawl with a current version) or is not a crawler_cli database."
        )
        return EXIT_VALIDATION
    finally:
        await store.close()

    result = reconcile_sources(run_id=run_id, context=run_context, pages=inventory["pages"], sources=sources)
    Path(args.out).write_text(json.dumps(result, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    if args.csv_out:
        write_reconciliation_csv(args.csv_out, cast(list[dict[str, object]], result["urls"]))
    summary = cast(dict[str, object], result["summary"])
    coverage = cast(dict[str, object], result["coverage"])
    counts = cast(dict[str, int], summary["segment_counts"])
    print(f"reconcile-sources: {summary['total_urls']} URLs for run {run_id} -> {args.out}")
    for segment, count in counts.items():
        print(f"  {segment}: {count}")
    if summary["out_of_scope_count"]:
        print(f"  out_of_scope (not joined): {summary['out_of_scope_count']}")
    if coverage["complete"] is not True:
        _err(f"Note: {coverage['statement']}")
    return 0


async def _run_technical_audit(args: argparse.Namespace) -> int:
    """Build one deterministic evidence bundle from a stored crawl run."""
    if args.scope_manifest and not args.fetch_current_robots_sitemaps:
        _err("Error: --scope-manifest requires --fetch-current-robots-sitemaps")
        return EXIT_VALIDATION
    import asyncpg

    store = _store_from_args(args)
    reports = CrawlReports(store, run_id=args.crawl_run_id)
    try:
        # Resolve before fetching so the emitted artifact records the exact
        # stored run even when the operator deliberately selected "latest".
        run_id = await reports._run_id()
        run_context = await reports.technical_audit_context()
        run_context["audit_options"] = {
            "simhash_threshold": args.simhash_threshold,
            "similarity_limit": args.similarity_limit,
            "similarity_selection": "indexable pages ordered by URL; first N pages",
        }
        capabilities = run_context.get("schema_capabilities", {})
        if not isinstance(capabilities, dict):
            capabilities = {}
        evidence = {}
        supplied_inputs: dict[str, list[dict[str, object]]] = {}
        if args.search_evidence:
            from .technical_audit_inputs import AuditInputError, load_search_evidence

            try:
                supplied_inputs["supplied-search-evidence"] = load_search_evidence(args.search_evidence)
            except AuditInputError as exc:
                _err(f"Error: --search-evidence {exc}")
                return EXIT_VALIDATION
        if args.inventory_interaction_evidence:
            from .technical_audit_inputs import AuditInputError, load_inventory_interaction_evidence

            try:
                supplied_inputs["inventory-interactions"] = load_inventory_interaction_evidence(
                    args.inventory_interaction_evidence
                )
            except AuditInputError as exc:
                _err(f"Error: --inventory-interaction-evidence {exc}")
                return EXIT_VALIDATION
        for name in TECHNICAL_AUDIT_REPORTS:
            if name in supplied_inputs:
                evidence[name] = supplied_inputs[name]
                continue
            if name in {"inventory-interactions", "supplied-search-evidence", "current-site-files"}:
                continue
            # An older snapshot table lacks newer columns: leave the report
            # out so its checks read as unavailable instead of failing the run.
            required = TECHNICAL_AUDIT_REPORT_CAPABILITIES.get(name, ())
            if any(capabilities.get(capability) is not True for capability in required):
                continue
            evidence[name] = await _fetch_report(reports, name, args)
        if args.fetch_current_robots_sitemaps:
            collected = await _collect_run_current_site_files(
                args, reports, run_context, max_live_samples=args.current_max_live_samples
            )
            if collected is None:
                return EXIT_VALIDATION
            evidence["current-site-files"], _graph_urls = project_current_site_files(collected)
        # Q39 (tickets 393, 421): count the heading-link population, inside or
        # wrapping an H2/H3, and flag failing links whose page links to the
        # same target from an anchor that wraps a heading.
        has_links_json = capabilities.get("links_json") is True
        run_context.update(await reports.heading_link_population(has_links_json=has_links_json))
        if has_links_json and "internal-link-quality" in evidence:
            evidence["internal-link-quality"] = mark_heading_wrapping_links(
                evidence["internal-link-quality"], await reports.heading_wrapping_links()
            )
        final_run = await store.get_crawl_run(run_id)
        initial_updated_at = run_context.get("updated_at")
        final_updated_at = final_run.get("updated_at") if final_run else None
        same_run_state = (
            final_run is not None
            and final_run.get("status") == run_context.get("run_status")
            and final_updated_at == initial_updated_at
        )
        run_context["snapshot_consistency"] = "stable" if same_run_state else "changed_during_collection"
        if not same_run_state:
            run_context["completion_state"] = "partial"
            run_context["status_after_collection"] = final_run.get("status") if final_run else "missing"
    except asyncpg.exceptions.UndefinedTableError as exc:
        _err(
            f"Error: {exc}. This database has no run-aware snapshot schema — it either "
            "predates snapshots (re-crawl with a current version) or is not a crawler_cli database."
        )
        return EXIT_VALIDATION
    finally:
        await store.close()

    audit = build_technical_audit(crawl_run_id=run_id, reports=evidence, run_context=run_context)
    try:
        ticket_language = load_ticket_language(args.ticket_language)
        audit["ticket_register"] = build_ticket_register(audit, ticket_language)
    except TicketLanguageError as exc:
        _err(f"Error: ticket language {exc}")
        return EXIT_VALIDATION
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(audit, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    print(f"Wrote deterministic technical audit to {output}")

    if _google_sheets_requested(args):
        receipt = _publish_google_sheet(
            args,
            f"Technical SEO Audit – {run_id}",
            audit_sheet_tables(audit, ticketed_check_ids(audit, ticket_language)),
        )
        if receipt is None:
            return EXIT_VALIDATION
        print(f"Published technical audit workbook: {receipt.url}")
        for line in receipt.summary_lines():
            print(line)

    return EXIT_SUCCESS


def _google_sheets_requested(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "google_sheets_template", None) or getattr(args, "google_sheets_contract", None))


def _publish_google_sheet(
    args: argparse.Namespace, default_title: str, tables: dict[str, list[list[object]]]
) -> PublishReceipt | None:
    """Copy the contract's template (or --google-sheets-template), publish and read back.

    Returns the ``PublishReceipt``, or None after printing an error (including a
    ``PublishReceiptError`` when the read-back differs from what was sent).
    """
    from .google_sheets import (
        GoogleSheetsTemplatePublisher,
        credential_path,
        google_api_error,
        google_services,
        load_template_contract,
    )

    try:
        contract = load_template_contract(getattr(args, "google_sheets_contract", None))
        drive, sheets = google_services(credential_path(args.google_sheets_credentials))
        return GoogleSheetsTemplatePublisher(drive, sheets, contract).publish(
            template=args.google_sheets_template,
            title=args.google_sheets_title or default_title,
            folder_id=args.google_sheets_folder,
            tables=tables,
        )
    except (RuntimeError, ValueError) as exc:
        _err(f"Error: Google Sheets publish failed: {exc}")
        return None
    except Exception as exc:
        message = google_api_error(exc)
        if message is None:
            raise
        _err(f"Error: Google Sheets publish failed: {message}")
        return None


def _check_google_sheets_template(args: argparse.Namespace) -> int:
    """Compare the template's dropdown sources with the contract's value sets; read-only."""
    from .google_sheets import (
        check_template_validation,
        credential_path,
        google_api_error,
        google_services,
        load_template_contract,
    )

    try:
        contract = load_template_contract(getattr(args, "google_sheets_contract", None))
        _drive, sheets = google_services(credential_path(getattr(args, "google_sheets_credentials", None)))
        report = check_template_validation(sheets, contract, template=getattr(args, "google_sheets_template", None))
    except (RuntimeError, ValueError) as exc:
        _err(f"Error: Google Sheets template check failed: {exc}")
        return EXIT_VALIDATION
    except Exception as exc:
        message = google_api_error(exc)
        if message is None:
            raise
        _err(f"Error: Google Sheets template check failed: {message}")
        return EXIT_VALIDATION
    for line in report.lines():
        print(scrub_text(line))
    return EXIT_SUCCESS if report.ok else EXIT_VALIDATION


def _run_technical_audit_questions(args: argparse.Namespace) -> int:
    """Answer every registry question from one saved audit bundle; no database or network."""
    if getattr(args, "check_template", False):
        return _check_google_sheets_template(args)
    if not getattr(args, "audit", None) or not getattr(args, "out", None):
        _err("Error: technical-audit-questions needs --audit and --out (unless --check-template)")
        return EXIT_VALIDATION
    from .audit_observations import ObservationError, attach_observations, load_observation_bundle
    from .technical_audit_questions import (
        QuestionRegistryError,
        answer_questions,
        load_question_registry,
        question_ticket_rows,
        questions_sheet_tables,
        validate_question_registry,
    )

    try:
        registry = load_question_registry(args.questions)
        profile = json.loads(Path(args.site_profile).read_text(encoding="utf-8")) if args.site_profile else None
        if profile is not None and not isinstance(profile, dict):
            raise QuestionRegistryError("site profile must be a JSON object")
        audit = json.loads(Path(args.audit).read_text(encoding="utf-8"))
        language = load_ticket_language(args.ticket_language)
        observation_paths = getattr(args, "observations", None) or []
        if observation_paths:
            audit = attach_observations(audit, [load_observation_bundle(path) for path in observation_paths])
    except (OSError, json.JSONDecodeError, QuestionRegistryError, TicketLanguageError, ObservationError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    if profile is not None:
        try:
            validate_question_registry(registry, profile)
        except QuestionRegistryError as exc:
            # Missing keys only leave those questions Pending; say which.
            _err(f"Warning: {exc}")

    answers = answer_questions(audit, registry, profile)
    tickets = question_ticket_rows(audit, registry, answers, language)
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "crawl_run_id": audit.get("crawl_run_id"),
        "registry_version": registry.get("version"),
        "answers": answers,
        "tickets": tickets,
    }
    output.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    counts: dict[str, int] = {}
    for answer in answers:
        counts[str(answer["status"])] = counts.get(str(answer["status"]), 0) + 1
    summary = ", ".join(f"{name} {counts.get(name, 0)}" for name in ("Issue", "Needs validation", "Healthy", "Pending"))
    print(f"Wrote {len(answers)} question answers and {len(tickets)} draft tickets to {output} ({summary})")

    if _google_sheets_requested(args):
        receipt = _publish_google_sheet(
            args,
            f"Technical SEO Audit – {audit.get('crawl_run_id')}",
            questions_sheet_tables(audit, registry, answers, tickets),
        )
        if receipt is None:
            return EXIT_VALIDATION
        print(f"Published question workbook: {receipt.url}")
        for line in receipt.summary_lines():
            print(line)
    return EXIT_SUCCESS


_OBSERVATION_PROBE_FLAGS = (
    "probe_hosts",
    "probe_utility_paths",
    "recheck_external_links",
    "render_trace",
    "mobile_render",
)
# Every observations flag that makes a request; the rest read stored data and files.
_LIVE_PROBE_FLAGS = ("ai_governance", "probe_accept_language", *_OBSERVATION_PROBE_FLAGS)


def _load_observation_probe_inputs(args: argparse.Namespace) -> dict[str, Any]:
    """Read and check every operator input of the live probes before any store or network use."""
    from .audit_probes import load_utility_policy, profile_hosts
    from .authorisation import compile_scope_predicate, load_scope_manifest

    manifest_path = getattr(args, "scope_manifest", None)
    predicate = compile_scope_predicate(load_scope_manifest(manifest_path)) if manifest_path else None
    profile_path = getattr(args, "site_profile", None)
    profile = json.loads(Path(profile_path).read_text(encoding="utf-8")) if profile_path else None
    if profile is not None and not isinstance(profile, dict):
        raise ValueError("site profile must be a JSON object")
    for name, flag in (("probe_hosts", "--probe-hosts"), ("recheck_external_links", "--recheck-external-links")):
        if getattr(args, name, False) and predicate is None:
            raise ValueError(f"{flag} requires --scope-manifest")
    policy_path = getattr(args, "probe_utility_paths", None)
    return {
        "predicate": predicate,
        "profile": profile,
        "hosts": profile_hosts(profile) if getattr(args, "probe_hosts", False) else [],
        "utility_policy": load_utility_policy(policy_path) if policy_path else [],
    }


async def _authorise_live_probes(args: argparse.Namespace, run_id: str, predicate: object) -> None:
    """Refuse every live probe of a run crawled under an authorization scope unless a manifest is given.

    One check for every flag in ``_LIVE_PROBE_FLAGS``, made before any probe starts.
    """
    if predicate is not None or not any(getattr(args, name, None) for name in _LIVE_PROBE_FLAGS):
        return
    store = _store_from_args(args)
    try:
        run_context = await CrawlReports(store, run_id=run_id).technical_audit_context()
    finally:
        await store.close()
    if run_context.get("authorization_scope_active") is True:
        raise ValueError("this crawl run used an authorization scope; live probes require --scope-manifest")


def _run_seed_origins(run_context: Mapping[str, object]) -> list[str]:
    """The run's own seed origins, scheme and port included."""
    seeds = run_context.get("seed_origins")
    return [str(origin) for origin in seeds if origin] if isinstance(seeds, list) else []


async def _collect_probe_observations(
    args: argparse.Namespace,
    store: Any,
    reports: CrawlReports,
    run_id: str,
    inputs: dict[str, Any],
) -> list[dict[str, object]]:
    """Run the requested host, utility-path, external-link and browser probes (ticket 409)."""
    import dataclasses

    from . import audit_probes, audit_render_probes

    run_context = await reports.technical_audit_context()
    predicate = inputs["predicate"]
    raw_seeds = run_context.get("seed_hosts")
    seed_hosts = [str(host).lower() for host in raw_seeds if host] if isinstance(raw_seeds, list) else []
    raw_allowed = run_context.get("declared_allowed_hosts")
    allowed_hosts = {str(host).lower() for host in (raw_allowed if isinstance(raw_allowed, list) else []) if host}
    allowed_hosts |= set(seed_hosts)
    seed_origins = _run_seed_origins(run_context)
    if not seed_origins:
        raise ValueError("the run records no seed origins, so live probes have no origin to target")
    # Seed-host probes keep the run's host boundary; the manifest can only narrow it.
    config = _probe_engine_config(args, seed_origins, allowed_hosts, predicate)
    collections: list[dict[str, object]] = []

    async def with_engine(engine_config: CrawlConfig, collect: Any) -> None:
        engine = CrawlEngine(engine_config)
        try:
            collections.append(await collect(engine))
        finally:
            await engine.close()

    def scoped(hosts: list[str]) -> CrawlConfig:
        # Off-site probes: the authorisation manifest is the boundary.
        return dataclasses.replace(
            config, same_host_only=False, allowed_hosts=hosts, scope_predicate=cast(Any, predicate)
        )

    if args.probe_hosts:
        profile_canonical = str((inputs["profile"] or {}).get("canonical_host") or "")
        main_host = urlsplit(profile_canonical).hostname or urlsplit(seed_origins[0]).hostname or ""
        await with_engine(
            scoped(list(inputs["hosts"])),
            lambda engine: audit_probes.collect_host_probes(
                engine, inputs["hosts"], main_host=main_host, predicate=predicate, max_hosts=args.probe_hosts_max
            ),
        )
    if args.probe_utility_paths:
        await with_engine(
            config,
            lambda engine: audit_probes.collect_utility_path_probes(
                engine, inputs["utility_policy"], seed_origins=seed_origins, max_urls=args.utility_paths_max
            ),
        )
    if args.recheck_external_links:
        links = audit_probes.ExternalLinks({})
        async for url, html in store.iter_run_html(run_id=run_id):
            links.add_page(url, html, site_hosts=[*allowed_hosts, *(args.site_host or ())])
        coverage = run_context.get("coverage")
        counts = coverage if isinstance(coverage, dict) else {}
        successful = int(counts.get("successful_html_count") or 0)
        hosts = sorted({(urlsplit(origin).hostname or "") for origin in predicate.manifest.allowed_origins})
        await with_engine(
            scoped(hosts),
            lambda engine: audit_probes.collect_external_link_rechecks(
                engine,
                links,
                predicate=predicate,
                max_targets=args.external_links_max,
                pages_without_html=max(0, successful - links.page_count),
            ),
        )
    if args.render_trace or args.mobile_render:
        pages, eligible = audit_render_probes.select_render_pages(
            await reports.current_site_join_inventory(),
            inputs["profile"],
            per_template=args.render_per_template,
            max_pages=args.render_max_pages,
        )
        for mobile, wanted in ((False, args.render_trace), (True, args.mobile_render)):
            if not wanted:
                continue
            probe = audit_render_probes.PageProbe(mobile=mobile)
            width, height = audit_render_probes.MOBILE_VIEWPORT if mobile else (1366, 768)
            browser_config = dataclasses.replace(
                config,
                backend="playwright",
                user_agent=config.user_agent or "canonicalbot/0.1",
                curl_impersonate="",
                destination_guard="resolver",
                max_concurrency=1,
                capture_render_baseline=True,
                collect_web_vitals=True,
                playwright_viewport_width=width,
                playwright_viewport_height=height,
                playwright_network_idle_timeout_seconds=10.0,
                playwright_executable_path=args.playwright_executable_path or "",
            )
            await with_engine(
                browser_config,
                lambda engine, probe=probe: audit_render_probes.collect_render_observations(
                    engine, probe, pages, eligible_count=eligible, max_pages=args.render_max_pages
                ),
            )
    return collections


async def _run_technical_audit_observations(args: argparse.Namespace) -> int:
    """Write a run-scoped observation bundle from stored HTML and other crawler_cli artifacts."""
    from .audit_html_signals import HTML_SIGNALS_VERSION, page_html_signals
    from .audit_observations import (
        ObservationError,
        collection,
        collection_from_exposure_inventory,
        collection_from_html_signals,
        collection_from_render_comparison,
        new_bundle,
    )

    run_id = args.crawl_run_id
    collections: list[dict[str, object]] = []
    try:
        probe_inputs = _load_observation_probe_inputs(args)
    except (OSError, ValueError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    try:
        for path in args.render_comparison or []:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
            collections.append(collection_from_render_comparison(payload, run_id))
        for path in args.exposure_inventory or []:
            collections.append(collection_from_exposure_inventory(json.loads(Path(path).read_text(encoding="utf-8"))))
        robots = []
        for item in args.robots_txt or []:
            host, separator, path = item.partition("=")
            if not separator or not host or not path:
                raise ObservationError(f"--robots-txt expects HOST=FILE, got {item!r}")
            robots.append({"host": host, "status": 200, "body": Path(path).read_text(encoding="utf-8")})
        if robots:
            collections.append(
                collection(
                    "robots-txt",
                    robots,
                    source="operator-saved robots.txt files",
                    scope=f"{len(robots)} hosts: {', '.join(record['host'] for record in robots)}",
                    coverage_state="complete",
                )
            )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ObservationError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    import asyncpg

    try:
        await _authorise_live_probes(args, run_id, probe_inputs["predicate"])
    except (OSError, ValueError, asyncpg.PostgresError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    if args.html_signals:
        store = _store_from_args(args)
        try:
            reports = CrawlReports(store, run_id=run_id)
            run_id = await reports._run_id()
            run_context = await reports.technical_audit_context()
            records = [
                page_html_signals(url, html, site_hosts=args.site_host or ())
                async for url, html in store.iter_run_html(run_id=run_id)
            ]
        except (OSError, ValueError, asyncpg.PostgresError) as exc:
            _err(f"Error: {exc}")
            return EXIT_VALIDATION
        finally:
            await store.close()
        collections.append(collection_from_html_signals(records, run_context=run_context, version=HTML_SIGNALS_VERSION))

    if (
        getattr(args, "ai_governance", False)
        or getattr(args, "probe_accept_language", False)
        or getattr(args, "tls_probe", False)
    ):
        from .audit_observation_adapters import (
            llms_txt_probe_by_host,
            locale_probe_records,
            robots_txt_record,
            tls_probe_records,
        )
        from .audit_observations import collection
        from .transport_security import transport_security_report

        store = _store_from_args(args)
        probe_engine: CrawlEngine | None = None
        try:
            reports = CrawlReports(store, run_id=run_id)
            run_id = await reports._run_id()
            run_context = await reports.technical_audit_context()
            raw_seed_hosts = run_context.get("seed_hosts")
            seed_hosts = [str(host) for host in raw_seed_hosts if host] if isinstance(raw_seed_hosts, list) else []
            raw_allowed = run_context.get("declared_allowed_hosts")
            allowed_hosts = {
                str(host).lower() for host in (raw_allowed if isinstance(raw_allowed, list) else []) if host
            }
            allowed_hosts |= {host.lower() for host in seed_hosts}
            seed_origins = _run_seed_origins(run_context)
            if (
                getattr(args, "ai_governance", False) or getattr(args, "probe_accept_language", False)
            ) and not seed_origins:
                _err("Error: the run records no seed origins, so live probes have no origin to target")
                return EXIT_VALIDATION
            if getattr(args, "ai_governance", False) or getattr(args, "probe_accept_language", False):
                probe_engine = CrawlEngine(
                    _probe_engine_config(args, seed_origins, allowed_hosts, probe_inputs["predicate"])
                )
            if getattr(args, "ai_governance", False):
                assert probe_engine is not None
                # Ticket 411: the cap selects a sample of the eligible seed
                # origins; the omitted ones stay in the collection's population
                # and make its coverage partial even when every fetch succeeds.
                eligible = list(dict.fromkeys(origin.lower() for origin in seed_origins))
                cap = max(1, args.ai_governance_max_origins)
                origins, omitted_origins = eligible[:cap], eligible[cap:]
                collected = await collect_ai_governance(probe_engine, seed_origins=origins, max_origins=cap)
                llms = llms_txt_probe_by_host(collected)
                records = []
                for origin in origins:
                    host = urlsplit(origin).netloc.lower()
                    reasons: list[str] = []
                    response = await probe_engine._bounded_fetch_response(
                        f"{origin.rstrip('/')}/robots.txt", on_skip=reasons.append
                    )
                    # Ticket 410: an unread file stays as an unknown record for its host.
                    # Ticket 423: an unread /llms.txt is unknown with its reason, never absent.
                    llms_probe = llms.get(host, {})
                    records.append(
                        robots_txt_record(
                            host,
                            response,
                            llms_probe.get("status"),
                            unknown_reason=reasons[-1] if reasons else None,
                            llms_txt_outcome_value=llms_probe.get("outcome"),
                            llms_txt_unknown_reason=llms_probe.get("unknown_reason"),
                        )
                    )
                unread = [
                    f"{record['host']} ({record['unknown_reason']})"
                    for record in records
                    if record.get("fetch_outcome") == "unknown"
                ]
                omitted_hosts = [urlsplit(origin).netloc for origin in omitted_origins]
                scope = f"{len(origins)} of {len(eligible)} eligible seed origins (cap {cap})"
                if omitted_hosts:
                    scope += f"; omitted by cap: {', '.join(omitted_hosts)}"
                if unread:
                    scope += f"; not read: {', '.join(unread)}"
                llms_unread = [
                    f"{record['host']} ({record['llms_txt_unknown_reason']})"
                    for record in records
                    if record.get("llms_txt_outcome") == "unknown"
                ]
                if llms_unread:
                    # /llms.txt is reported only (not a Q96 verdict input), so it
                    # does not change robots coverage, but its gaps stay visible.
                    scope += f"; /llms.txt not read (untested): {', '.join(llms_unread)}"
                collections.append(
                    collection(
                        "robots-txt",
                        records,
                        source="crawler-cli technical-audit-observations --ai-governance: guarded live robots.txt and /llms.txt fetch",
                        scope=scope,
                        coverage_state="partial" if unread or omitted_hosts else "complete",
                        population={
                            "unit": "seed origins",
                            "eligible_count": len(eligible),
                            "selected_count": len(origins),
                            "omitted_count": len(omitted_origins),
                            "cap": cap,
                            "eligible": [urlsplit(origin).netloc for origin in eligible],
                            "selected": [urlsplit(origin).netloc for origin in origins],
                            "omitted": omitted_hosts,
                            "unread": [
                                str(record["host"]) for record in records if record.get("fetch_outcome") == "unknown"
                            ],
                        },
                    )
                )
            if getattr(args, "probe_accept_language", False):
                assert probe_engine is not None
                page_rows = await reports.current_site_join_inventory()
                targets, population = select_accept_language_targets(
                    seed_origins, page_rows, max_targets=args.accept_language_max_targets
                )
                evidence = await collect_accept_language_evidence(
                    probe_engine,
                    targets,
                    eligible_population=population,
                    max_redirect_hops=args.accept_language_max_hops,
                )
                await store.persist_language_probe_evidence(run_id, evidence, session_id=str(uuid.uuid4()))
                records = locale_probe_records(evidence)
                scope, coverage_state = _locale_probe_scope(evidence, records, len(targets), population)
                collections.append(
                    collection(
                        "locale-probe",
                        records,
                        source="crawler-cli technical-audit-observations --probe-accept-language: guarded Accept-Language probes",
                        scope=scope,
                        coverage_state=coverage_state,
                    )
                )
            if getattr(args, "tls_probe", False):
                rows = await reports.https_response_headers()
                records = tls_probe_records(transport_security_report(rows))
                collections.append(
                    collection(
                        "tls-probe",
                        records,
                        source="crawler-cli technical-audit-observations --tls-probe: Strict-Transport-Security from stored HTTPS responses; preload list not queried, OCSP not observed",
                        scope=f"{len(records)} HTTPS hosts in run {run_id}",
                        coverage_state="partial",
                    )
                )
        except (OSError, ValueError, asyncpg.PostgresError) as exc:
            _err(f"Error: {exc}")
            return EXIT_VALIDATION
        finally:
            if probe_engine is not None:
                await probe_engine.close()
            await store.close()

    if any(getattr(args, name, None) for name in _OBSERVATION_PROBE_FLAGS):
        store = _store_from_args(args)
        try:
            reports = CrawlReports(store, run_id=run_id)
            run_id = await reports._run_id()
            collections.extend(await _collect_probe_observations(args, store, reports, run_id, probe_inputs))
        except (OSError, ValueError, asyncpg.PostgresError) as exc:
            _err(f"Error: {exc}")
            return EXIT_VALIDATION
        finally:
            await store.close()

    if not collections:
        _err("Error: nothing to observe; pass --html-signals or an artifact option")
        return EXIT_VALIDATION
    try:
        bundle = new_bundle(run_id, collections)
    except ObservationError as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(bundle, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    summary = ", ".join(f"{item['kind']} {len(item['records'])} ({item['coverage_state']})" for item in collections)  # type: ignore[arg-type]
    print(f"Wrote observation bundle for run {run_id} to {output}: {summary}")
    return EXIT_SUCCESS


async def _run_import_backlinks(args: argparse.Namespace) -> int:
    """Import inbound-link evidence for one existing crawl run."""
    from .backlinks import BacklinkImportError, load_backlink_import

    try:
        imported = load_backlink_import(
            args.file,
            target_column=args.target_column,
            referring_column=args.referring_column,
        )
    except (OSError, BacklinkImportError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    store = _store_from_args(args)
    try:
        await store.initialize()
        run = await store.get_crawl_run(args.crawl_run_id)
        if run is None:
            _err(f"Error: crawl run {args.crawl_run_id!r} was not found")
            return EXIT_VALIDATION
        store.set_active_crawl_run(args.crawl_run_id)
        await store.record_sources_bulk(imported.pairs, source="backlink")
    finally:
        await store.close()

    print(
        json.dumps(
            {
                "crawl_run_id": args.crawl_run_id,
                "source": "backlink",
                "file": str(args.file),
                "rows_read": imported.total_rows,
                "valid_target_rows": len(imported.pairs),
                "unique_targets": len({url for url, _ in imported.pairs}),
                "skipped_rows": imported.skipped_rows,
            },
            sort_keys=True,
        )
    )
    return EXIT_SUCCESS


def _load_saved_crawl(path: Path) -> "CrawlJobResult":
    from .models import (
        BrowserRuntime,
        CrawlJobResult,
        CrawlResult,
        DiscoveredLink,
        ExtractedContent,
        HreflangLink,
        ImageReference,
        JavaScriptUrlCandidate,
        CssUrlCandidate,
        RenderUrlCandidate,
        RobotsDirectives,
        RobotsDirectiveEvidence,
    )

    def _load_browser_runtime(payload: _SavedBrowserRuntime | None) -> BrowserRuntime | None:
        if not payload:
            return None
        return BrowserRuntime(
            provider=payload.get("provider", "chromium"),
            cdp_endpoint=payload.get("cdp_endpoint"),
            managed=payload.get("managed"),
            stealth=payload.get("stealth"),
            persistent=payload.get("persistent"),
            channel=payload.get("channel"),
            executable_path=payload.get("executable_path"),
            user_data_dir=payload.get("user_data_dir"),
            profile_directory=payload.get("profile_directory"),
            headless=payload.get("headless"),
        )

    def _load_extracted(payload: _SavedExtracted | None) -> ExtractedContent | None:
        if not payload:
            return None
        hreflang_links = [
            HreflangLink(
                hreflang=str(link.get("hreflang", "")),
                href=str(link.get("href", "")),
                source=link.get("source", "html_head"),
            )
            for link in payload.get("hreflang_links", []) or []
            if isinstance(link, dict)
        ]
        schema_data: list[dict[str, Any]] = []
        for schema_item in payload.get("schema_data", []) or []:
            if not isinstance(schema_item, dict):
                continue
            normalized_item = dict(schema_item)
            normalized_item.setdefault(
                "parser_mode",
                "legacy-unspecified" if normalized_item.get("format") == "json-ld" else None,
            )
            normalized_item.setdefault("compatibility_diagnostics", [])
            schema_data.append(normalized_item)
        return ExtractedContent(
            title=payload.get("title"),
            meta_description=payload.get("meta_description"),
            meta_robots=RobotsDirectives(raw=list(payload.get("meta_robots", []) or [])),
            x_robots_tag=RobotsDirectives(raw=list(payload.get("x_robots_tag", []) or [])),
            robots_directive_evidence=[
                RobotsDirectiveEvidence(
                    channel=cast(Literal["html_meta", "http_header"], item.get("channel")),
                    user_agent=str(item.get("user_agent", "*")),
                    raw_value=str(item.get("raw_value", "")),
                    directives=[
                        str(token) for token in cast(list[object], item.get("directives")) if isinstance(token, str)
                    ],
                )
                for item in payload.get("robots_directive_evidence", []) or []
                if isinstance(item, dict)
                and item.get("channel") in {"html_meta", "http_header"}
                and isinstance(item.get("directives"), list)
            ],
            canonical=payload.get("canonical"),
            x_canonical=payload.get("x_canonical"),
            hreflang_links=hreflang_links,
            html_lang=payload.get("html_lang"),
            headings=dict(payload.get("headings", {}) or {}),
            text=str(payload.get("text", "")),
            word_count=int(payload.get("word_count", 0) or 0),
            metadata=dict(payload.get("metadata", {}) or {}),
            image_references=[
                ImageReference(
                    url=str(image.get("url", "")),
                    source=image.get("source", "img_src"),
                    alt=image.get("alt"),
                    alt_present=bool(image.get("alt_present", False)),
                    width=image.get("width"),
                    height=image.get("height"),
                    loading=image.get("loading"),
                    xpath=str(image.get("xpath", "")),
                )
                for image in payload.get("image_references", []) or []
                if isinstance(image, dict) and image.get("url")
            ],
            schema_data=schema_data,
        )

    def _load_discovered_links(payload: list[_SavedDiscoveredLink] | None) -> list[DiscoveredLink]:
        links: list[DiscoveredLink] = []
        for item in payload or []:
            if not isinstance(item, dict):
                continue
            links.append(
                DiscoveredLink(
                    href=str(item.get("href", "")),
                    anchor_text=item.get("anchor_text"),
                    xpath=str(item.get("xpath", "")),
                    is_image=bool(item.get("is_image", False)),
                    fragment=item.get("fragment"),
                    url_parameters=item.get("url_parameters"),
                    original_href=item.get("original_href"),
                    rel=[str(value) for value in (item.get("rel") or [])],
                )
            )
        return links

    def _load_javascript_candidates(
        payload: list[_SavedJavaScriptUrlCandidate] | None,
    ) -> list[JavaScriptUrlCandidate]:
        candidates: list[JavaScriptUrlCandidate] = []
        for item in payload or []:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            candidates.append(
                JavaScriptUrlCandidate(
                    url=str(item["url"]),
                    source_kind=item.get("source_kind", "inline_script"),
                    script_source=str(item.get("script_source", "")),
                    script_index=item.get("script_index"),
                    literal_kind=item.get("literal_kind", "absolute"),
                    classification=item.get("classification", "page"),
                    follow_eligible=bool(item.get("follow_eligible", False)),
                    occurrence_count=int(item.get("occurrence_count", 1) or 1),
                    confidence=item.get("confidence", "low"),
                    confidence_weight=float(item.get("confidence_weight", 0.15) or 0.15),
                    resolution_base=item.get("resolution_base", "document"),
                )
            )
        return candidates

    def _load_css_candidates(payload: list[_SavedCssUrlCandidate] | None) -> list[CssUrlCandidate]:
        candidates: list[CssUrlCandidate] = []
        for item in payload or []:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            candidates.append(
                CssUrlCandidate(
                    url=str(item["url"]),
                    source_kind=item.get("source_kind", "inline_style"),
                    stylesheet_source=str(item.get("stylesheet_source", "")),
                    style_index=item.get("style_index"),
                    token_kind=item.get("token_kind", "url"),
                    classification=item.get("classification", "asset"),
                    follow_eligible=bool(item.get("follow_eligible", False)),
                    occurrence_count=int(item.get("occurrence_count", 1) or 1),
                    confidence=item.get("confidence", "high"),
                    confidence_weight=float(item.get("confidence_weight", 0.6) or 0.6),
                    resolution_base=item.get("resolution_base", "asset"),
                )
            )
        return candidates

    def _load_render_candidates(
        payload: list[_SavedRenderUrlCandidate] | None,
    ) -> list[RenderUrlCandidate]:
        candidates: list[RenderUrlCandidate] = []
        for item in payload or []:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            candidates.append(
                RenderUrlCandidate(
                    url=str(item["url"]),
                    source_kind=item.get("source_kind", "render_network"),
                    classification=item.get("classification", "page"),
                    follow_eligible=bool(item.get("follow_eligible", False)),
                    resource_type=item.get("resource_type"),
                    method=str(item.get("method", "GET")),
                    outcome=item.get("outcome"),
                    status=item.get("status"),
                    occurrence_count=int(item.get("occurrence_count", 1) or 1),
                    confidence=item.get("confidence", "high"),
                )
            )
        return candidates

    def _load_headers(item: _SavedResult, extracted: ExtractedContent | None) -> dict[str, str]:
        """Saved headers, with ``X-Robots-Tag`` lines rebuilt from the scoped evidence.

        The artifact stores the joined value, which cannot say where one
        crawler's rules end. Artifacts without the evidence load as saved.
        """
        headers = dict(item.get("headers", {}) or {})
        lines = [
            evidence.raw_value if evidence.user_agent == "*" else f"{evidence.user_agent}: {evidence.raw_value}"
            for evidence in (extracted.robots_directive_evidence if extracted else [])
            if evidence.channel == "http_header"
        ]
        return ResponseHeaders.with_lines(headers, "x-robots-tag", lines) if lines else headers

    def _load_result(item: _SavedResult) -> CrawlResult:
        extracted = _load_extracted(item.get("extracted"))
        return CrawlResult(
            requested_url=str(item["requested_url"]),
            final_url=str(item["final_url"]),
            status=int(item["status"]),
            headers=_load_headers(item, extracted),
            content_type=item.get("content_type"),
            fetch_backend=str(item.get("fetch_backend", "aiohttp")),
            extracted=extracted,
            raw_html=item.get("raw_html"),
            body_truncated=bool(item.get("body_truncated", False)),
            wire_bytes=int(item.get("wire_bytes", 0) or 0),
            decoded_bytes=int(item.get("decoded_bytes", 0) or 0),
            accounted_bytes=int(item.get("accounted_bytes", 0) or 0),
            body_truncation_reason=item.get("body_truncation_reason"),
            content_hash_sha256=item.get("content_hash_sha256"),
            content_hash_simhash=item.get("content_hash_simhash"),
            discovered_links=_load_discovered_links(item.get("discovered_links")),
            javascript_url_candidates=_load_javascript_candidates(item.get("javascript_url_candidates")),
            css_url_candidates=_load_css_candidates(item.get("css_url_candidates")),
            speculative_rejection_counts=dict(item.get("speculative_rejection_counts", {}) or {}),
            render_url_candidates=_load_render_candidates(item.get("render_url_candidates")),
            render_discovery_attempted=bool(item.get("render_discovery_attempted", False)),
            render_discovery_complete=item.get("render_discovery_complete"),
            render_discovery_skip_reason=item.get("render_discovery_skip_reason"),
            allowed_by_robots=item.get("allowed_by_robots"),
            skip_reason=item.get("skip_reason"),
            persist_error=item.get("persist_error"),
            challenge=item.get("challenge"),
            browser_runtime=_load_browser_runtime(item.get("browser_runtime")),
            ttfb_seconds=item.get("ttfb_seconds"),
            total_duration_seconds=item.get("total_duration_seconds"),
            custom_data=item.get("custom_data"),
            lcp_ms=item.get("lcp_ms"),
            cls=item.get("cls"),
            inp_ms=item.get("inp_ms"),
            redirect_chain=list(item.get("redirect_chain", []) or []),
        )

    known_artifact_versions = frozenset(f"crawler-cli/crawl-artifact/{version}" for version in range(1, 10))

    def _validate_schema_version(payload: Mapping[str, object]) -> None:
        """Accept unstamped or known historical artifacts, reject unknown stamps."""
        schema_version = payload.get("schema_version")
        if schema_version is not None and schema_version not in known_artifact_versions:
            raise ValueError(
                f"Unsupported crawl artifact schema version: {schema_version!r} "
                f"(known versions: {', '.join(sorted(known_artifact_versions))})"
            )

    def _attach_sidecar(job: CrawlJobResult) -> CrawlJobResult:
        from .run_metadata import resolve_sidecar_path

        sidecar_file = resolve_sidecar_path(path)
        if sidecar_file and sidecar_file.is_file():
            try:
                meta = json.loads(sidecar_file.read_text(encoding="utf-8"))
                if isinstance(meta, dict):
                    job.run_metadata = meta
                    job.sidecar_path = str(sidecar_file)
                    if not job.run_id and meta.get("run_id"):
                        job.run_id = str(meta["run_id"])
                    if not job.seed_urls and meta.get("seed_urls"):
                        job.seed_urls = list(meta["seed_urls"])
                    if not job.crawl_run_status and meta.get("completion_state"):
                        job.crawl_run_status = str(meta["completion_state"])
            except Exception:
                pass
        return job

    raw_text = path.read_text(encoding="utf-8")
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        lines = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
        # json.loads returns Any; cast the summary line to the saved-job schema so
        # the CrawlJobResult fields below are type-checked. Result lines stay Any,
        # which _load_result accepts as a _SavedResult.
        summary = cast("_SavedJob", next((line for line in lines if line.get("__type") == "summary"), {}))
        _validate_schema_version(summary)
        results = [_load_result(line) for line in lines if line.get("__type") != "summary"]
        job = CrawlJobResult(
            mode=summary.get("mode", "open"),
            seed_urls=list(summary.get("seed_urls", []) or []),
            results=results,
            saved_to=summary.get("saved_to"),
            max_urls=summary.get("max_urls"),
            run_id=summary.get("run_id"),
            retry_attempts=int(summary.get("retry_attempts", 0) or 0),
            interrupted=bool(summary.get("interrupted", False)),
            frontier_mark_done_failed_urls=list(summary.get("frontier_mark_done_failed_urls", []) or []),
            crawl_run_status=summary.get("crawl_run_status"),
            budget_requests_started=int(summary.get("budget_requests_started", 0) or 0),
            budget_wire_bytes=int(summary.get("budget_wire_bytes", 0) or 0),
            budget_decoded_bytes=int(summary.get("budget_decoded_bytes", 0) or 0),
            budget_accounted_bytes=int(summary.get("budget_accounted_bytes", 0) or 0),
            budget_stop_reason=summary.get("budget_stop_reason"),
            javascript_url_candidate_count=int(summary.get("javascript_url_candidate_count", 0) or 0),
            javascript_url_enqueued_count=int(summary.get("javascript_url_enqueued_count", 0) or 0),
            css_url_candidate_count=int(summary.get("css_url_candidate_count", 0) or 0),
            css_url_enqueued_count=int(summary.get("css_url_enqueued_count", 0) or 0),
            speculative_capped_count=int(summary.get("speculative_capped_count", 0) or 0),
            render_url_candidate_count=int(summary.get("render_url_candidate_count", 0) or 0),
            render_dom_enqueued_count=int(summary.get("render_dom_enqueued_count", 0) or 0),
            render_discovery_attempt_count=int(summary.get("render_discovery_attempt_count", 0) or 0),
            authorization_scope=(
                dict(summary["authorization_scope"]) if isinstance(summary.get("authorization_scope"), dict) else None
            ),
        )
        return _attach_sidecar(job)

    if isinstance(payload, dict) and "results" in payload:
        _validate_schema_version(payload)
        saved_payload = cast("_SavedJob", payload)
        job = CrawlJobResult(
            mode=saved_payload.get("mode", "list"),
            seed_urls=list(saved_payload.get("seed_urls", []) or []),
            results=[_load_result(item) for item in saved_payload.get("results", []) or [] if isinstance(item, dict)],
            saved_to=saved_payload.get("saved_to"),
            max_urls=saved_payload.get("max_urls"),
            run_id=saved_payload.get("run_id"),
            retry_attempts=int(saved_payload.get("retry_attempts", 0) or 0),
            interrupted=bool(saved_payload.get("interrupted", False)),
            frontier_mark_done_failed_urls=list(saved_payload.get("frontier_mark_done_failed_urls", []) or []),
            crawl_run_status=saved_payload.get("crawl_run_status"),
            budget_requests_started=int(saved_payload.get("budget_requests_started", 0) or 0),
            budget_wire_bytes=int(saved_payload.get("budget_wire_bytes", 0) or 0),
            budget_decoded_bytes=int(saved_payload.get("budget_decoded_bytes", 0) or 0),
            budget_accounted_bytes=int(saved_payload.get("budget_accounted_bytes", 0) or 0),
            budget_stop_reason=saved_payload.get("budget_stop_reason"),
            javascript_url_candidate_count=int(saved_payload.get("javascript_url_candidate_count", 0) or 0),
            javascript_url_enqueued_count=int(saved_payload.get("javascript_url_enqueued_count", 0) or 0),
            css_url_candidate_count=int(saved_payload.get("css_url_candidate_count", 0) or 0),
            css_url_enqueued_count=int(saved_payload.get("css_url_enqueued_count", 0) or 0),
            speculative_capped_count=int(saved_payload.get("speculative_capped_count", 0) or 0),
            render_url_candidate_count=int(saved_payload.get("render_url_candidate_count", 0) or 0),
            render_dom_enqueued_count=int(saved_payload.get("render_dom_enqueued_count", 0) or 0),
            render_discovery_attempt_count=int(saved_payload.get("render_discovery_attempt_count", 0) or 0),
            authorization_scope=(
                dict(saved_payload["authorization_scope"])
                if isinstance(saved_payload.get("authorization_scope"), dict)
                else None
            ),
        )
        return _attach_sidecar(job)

    raise ValueError(f"Unsupported crawl artifact format: {path}")


def _load_artifact(path: str, label: str) -> "CrawlJobResult":
    """Load a crawl artifact, reporting a missing/unreadable file as a clean
    error instead of an uncaught traceback (ticket 123)."""
    try:
        return _load_saved_crawl(Path(path))
    except OSError as exc:
        raise ValueError(f"cannot read {label} artifact {path!r}: {exc}") from exc


async def _load_compare_side(
    *,
    json_path: str | None,
    store_dsn: str | None,
    run_id: str | None,
    side: str,
    include_html: bool = False,
) -> "list[CrawlResult] | CrawlJobResult":
    """Resolve one side of a ``compare`` from either a JSON artifact or a stored
    PostgreSQL crawl run (ticket 122).

    Passing both is rejected rather than silently preferring one (ticket 123).
    ``include_html`` is forwarded to the store loader so an active ``--replace``
    can re-hash real HTML instead of falling back to un-remapped stored hashes.
    """
    if store_dsn and json_path:
        raise ValueError(
            f"provide either a {side} JSON path or --{side}-store, not both (got {json_path!r} and a {side} store DSN)"
        )
    if store_dsn:
        store = AsyncpgStore(store_dsn)
        await store.initialize()
        try:
            resolved = await store.resolve_reporting_run_id(run_id)
            return await store.fetch_pages_for_comparison(run_id=resolved, include_html=include_html)
        finally:
            await store.close()
    if not json_path:
        raise ValueError(f"provide a {side} JSON path or --{side}-store DSN")
    return _load_artifact(json_path, side)


async def _run_compare(args: argparse.Namespace) -> int:
    # New ticket-122 flags are read via getattr so programmatic callers that
    # build a minimal Namespace keep working (existing behaviour unchanged).
    try:
        remap = Remap.from_specs(getattr(args, "replace", None))
    except ValueError as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    try:
        baseline_job = await _load_compare_side(
            json_path=args.baseline_json,
            store_dsn=_resolve_store_dsn(args, "baseline"),
            run_id=getattr(args, "baseline_run", None),
            side="baseline",
            include_html=bool(remap),
        )
        candidate_job = await _load_compare_side(
            json_path=args.candidate_json,
            store_dsn=_resolve_store_dsn(args, "candidate"),
            run_id=getattr(args, "candidate_run", None),
            side="candidate",
            include_html=bool(remap),
        )
    except ValueError as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    diff = compare_deep(
        baseline_job,
        candidate_job,
        compare_links=args.compare_links,
        remap=remap if remap else None,
        simhash_threshold=getattr(args, "simhash_threshold", DEFAULT_SIMHASH_THRESHOLD),
    )

    if diff.remap_fallback_paths:
        # A silently-ineffective --replace looks exactly like a clean diff, so
        # say so loudly rather than let host noise read as real change (t123).
        count = len(diff.remap_fallback_paths)
        _err(
            f"Warning: --replace could not be applied to {count} page(s) — no stored HTML to re-hash, "
            "so their content verdicts use un-remapped hashes and may report host-derived noise. "
            "Re-crawl with --content-hashing (and without --no-store-html), or compare JSON artifacts."
        )
        for path in diff.remap_fallback_paths[:10]:
            _err(f"  - {path}")
        if count > 10:
            _err(f"  … and {count - 10} more")

    if args.output:
        payload = {"schema_version": COMPARE_SCHEMA_VERSION, "rows": comparison_rows(diff)}
        Path(args.output).write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Wrote comparison rows to {args.output}")

    if args.persist:
        store = _store_from_args(args)
        await store.initialize()
        try:
            session_id = await store.persist_comparison_session(
                baseline_label=args.baseline_label,
                candidate_label=args.candidate_label,
                rows=comparison_rows(diff),
            )
            await store.initialize_comparison_views()
            reports = CrawlReports(store)
            summary = await reports.comparison_summary(session_id)
            print(json.dumps(summary, indent=2))
        finally:
            await store.close()
    else:
        verdict_counts: dict[str, int] = {}
        for verdict in diff.content_verdicts.values():
            verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
        print(
            json.dumps(
                {
                    "schema_version": COMPARE_SCHEMA_VERSION,
                    "missing_urls": diff.missing_urls,
                    "new_urls": diff.new_urls,
                    "title_changes": len(diff.title_changes),
                    "url_moves": len(diff.url_moves),
                    "schema_changes": len(diff.schema_changes),
                    "link_changes": len(diff.link_changes),
                    "content_verdicts": verdict_counts,
                },
                indent=2,
            )
        )
    return 0


async def _resolve_compare_urls_side(
    urls: list[str],
    *,
    side: str,
    artifact: str | None,
    store_dsn: str | None,
    run_id: str | None,
    fetch_missing: bool,
    match_final_url: bool = True,
    include_html: bool = False,
    args: argparse.Namespace,
) -> dict[str, "CrawlResult"]:
    """Resolve page data for one side of ``compare-urls`` in precedence order:
    saved JSON artifact → PostgreSQL store → live fetch (ticket 122).

    A single batched ``crawl_list`` runs for whatever remains unresolved when
    ``--fetch-missing`` is set — never one fetch per row.

    ``match_final_url=False`` (the source side) matches results by
    ``requested_url`` only: a result that merely *redirected to* a source URL
    must not stand in for a crawl of that URL, or its redirect verdict would be
    attributed to the wrong pair. The target side keeps ``final_url`` as a
    fallback, where content — not redirect behaviour — is what's compared.
    """
    wanted = list(dict.fromkeys(urls))
    wanted_set = set(wanted)
    resolved: dict[str, CrawlResult] = {}

    def _index(results: "list[CrawlResult]") -> None:
        for result in results:
            key = result.requested_url
            if key in wanted_set and key not in resolved:
                resolved[key] = result
        if not match_final_url:
            return
        for result in results:
            key = result.final_url
            if key in wanted_set and key not in resolved:
                resolved[key] = result

    if artifact:
        _index(_load_artifact(artifact, side).results)
    remaining = [url for url in wanted if url not in resolved]
    if remaining and store_dsn:
        store = AsyncpgStore(store_dsn)
        await store.initialize()
        try:
            resolved_run = await store.resolve_reporting_run_id(run_id)
            _index(
                await store.fetch_pages_for_comparison(urls=remaining, run_id=resolved_run, include_html=include_html)
            )
        finally:
            await store.close()
    remaining = [url for url in wanted if url not in resolved]
    if remaining and fetch_missing:
        # One batched crawl through the real engine — robots, throttle, backend
        # selection all apply; redirects are followed (config default) so the
        # source chain is observed rather than toggled in place (ticket 122).
        config = CrawlConfig(
            backend=args.backend,
            enable_content_hashing=True,
            same_host_only=False,
            respect_robots_txt=not args.ignore_robots,
        )
        engine = CrawlEngine(config, store=MemoryStore())
        try:
            job = await engine.crawl_list(remaining)
        finally:
            await engine.close()
        _index(job.results)
    return resolved


def _compare_urls_to_session_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Map ``compare-urls`` rows onto the comparison-session row shape so they
    can persist through the existing ``crawl_comparison_urls`` table (ticket 122;
    dedicated redirect columns are a deferred follow-up)."""
    session_rows: list[dict[str, object]] = []
    for row in rows:
        deltas = cast("dict[str, dict[str, object]]", row.get("field_deltas", {}))
        chain = cast("list[dict[str, object]]", row.get("redirect_chain", []))
        chain_text = " -> ".join(str(hop.get("url")) for hop in chain)
        verdict = str(row.get("redirect_verdict"))
        session_rows.append(
            {
                "path": row.get("source_url"),
                "baseline_url": row.get("source_final_url") or row.get("source_url"),
                "candidate_url": row.get("target_url"),
                "exists_on_baseline": row.get("source_status") is not None,
                "exists_on_candidate": row.get("target_status") is not None,
                "baseline_title": deltas.get("title", {}).get("source"),
                "candidate_title": deltas.get("title", {}).get("target"),
                "baseline_h1": deltas.get("h1", {}).get("source"),
                "candidate_h1": deltas.get("h1", {}).get("target"),
                "baseline_meta_description": deltas.get("meta_description", {}).get("source"),
                "candidate_meta_description": deltas.get("meta_description", {}).get("target"),
                "baseline_word_count": deltas.get("word_count", {}).get("source"),
                "candidate_word_count": deltas.get("word_count", {}).get("target"),
                "is_moved_content": bool(chain),
                "redirect_chain": f"{verdict}: {chain_text}" if chain_text else verdict,
                "content_verdict": row.get("content_verdict"),
                "simhash_distance": row.get("simhash_distance"),
            }
        )
    return session_rows


async def _run_compare_urls(args: argparse.Namespace) -> int:
    try:
        remap = Remap.from_specs(args.replace)
    except ValueError as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    try:
        parsed = load_url_pairs(
            args.pairs,
            source_column=args.source_column,
            target_column=args.target_column,
        )
    except (FileNotFoundError, ValueError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    if not parsed.pairs:
        _err("Error: no usable source/target pairs in mapping CSV")
        return EXIT_VALIDATION
    if parsed.skipped:
        _err(f"Skipped {parsed.skipped} pair(s):")
        for reason in parsed.skipped_reasons:
            _err(f"  - {reason}")

    try:
        source_dsn = _resolve_store_dsn(args, "source")
        target_dsn = _resolve_store_dsn(args, "target")
    except ValueError as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    try:
        source_by_url = await _resolve_compare_urls_side(
            [pair.source_url for pair in parsed.pairs],
            side="source",
            artifact=args.source_artifact,
            store_dsn=source_dsn,
            run_id=args.source_run,
            fetch_missing=args.fetch_missing,
            match_final_url=False,
            include_html=bool(remap),
            args=args,
        )
        target_by_url = await _resolve_compare_urls_side(
            [pair.target_url for pair in parsed.pairs],
            side="target",
            artifact=args.target_artifact,
            store_dsn=target_dsn,
            run_id=args.target_run,
            fetch_missing=args.fetch_missing,
            include_html=bool(remap),
            args=args,
        )
    except ValueError as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    rows = build_pair_rows(
        parsed.pairs,
        lambda url: source_by_url.get(url),
        lambda url: target_by_url.get(url),
        remap=remap if remap else None,
        simhash_threshold=args.simhash_threshold,
    )

    if args.output:
        _write_compare_urls_output(rows, args.output)
        print(f"Wrote {len(rows)} compare-urls rows to {args.output}")

    if args.persist:
        store = _store_from_args(args)
        await store.initialize()
        try:
            session_id = await store.persist_comparison_session(
                baseline_label=args.source_label,
                candidate_label=args.target_label,
                rows=_compare_urls_to_session_rows(rows),
            )
            print(f"Persisted compare-urls session {session_id}")
        finally:
            await store.close()

    verdict_counts: dict[str, int] = {}
    for row in rows:
        key = str(row["redirect_verdict"])
        verdict_counts[key] = verdict_counts.get(key, 0) + 1
    print(
        json.dumps(
            {
                "schema_version": COMPARE_URLS_SCHEMA_VERSION,
                "pairs": len(rows),
                "redirect_verdicts": verdict_counts,
            },
            indent=2,
        )
    )

    if args.fail_on:
        failures = rows_failing(rows, args.fail_on)
        if failures:
            # Findings, not a usage error: the run completed and the data
            # failed the gate — distinct from EXIT_VALIDATION so CI callers can
            # tell "bad invocation" from "bad mapping" (ticket 3344).
            _err(f"FAIL: {len(failures)} pair(s) tripped --fail-on {args.fail_on}")
            return EXIT_FINDINGS
    return 0


COMPARE_URLS_CSV_COLUMNS = [
    "source_url",
    "target_url",
    "source_status",
    "target_status",
    "source_final_url",
    "redirect_verdict",
    "redirect_hops",
    "redirect_chain",
    "sha256_equal",
    "simhash_distance",
    "content_verdict",
    "note",
    # Ticket 401 additions.  These are appended so existing consumers retain
    # their v1 column order; list values are JSON-encoded by the writer.
    "source_evidence_state",
    "target_evidence_state",
    "target_final_url",
    "source_canonical_url",
    "target_canonical_url",
    "source_html_canonical_url",
    "target_html_canonical_url",
    "source_x_canonical_url",
    "target_x_canonical_url",
    "source_canonical_state",
    "target_canonical_state",
    "source_self_canonical",
    "target_self_canonical",
    "source_meta_robots",
    "target_meta_robots",
    "source_x_robots_tag",
    "target_x_robots_tag",
    "source_robots_allowed",
    "target_robots_allowed",
    "target_migration_verdict",
]
"""Frozen CSV column order for ``compare-urls --output *.csv`` (ticket 3344).

Appending columns is allowed within ``compare-urls/1``; renaming, removing or
reordering existing columns requires a schema-version bump."""


def _format_redirect_chain(chain: list[dict[str, object]]) -> str:
    """Render hops for the CSV report as ``url (301) -> url (302)`` (ticket 123).

    Ticket 122 required the report to carry the hops; the first CSV writer
    dropped them and appended ``(N hop)`` into ``source_final_url``, which
    corrupted that column for anything consuming the URL."""
    return " -> ".join(f"{hop.get('url')} ({hop.get('status')})" for hop in chain)


def _write_compare_urls_output(rows: list[dict[str, object]], output: str) -> None:
    path = Path(output)
    if path.suffix.lower() == ".csv":
        import csv as _csv

        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = _csv.DictWriter(handle, fieldnames=COMPARE_URLS_CSV_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                chain = cast("list[dict[str, object]]", row.get("redirect_chain", []))
                flat = {key: row.get(key) for key in COMPARE_URLS_CSV_COLUMNS}
                # URLs stay clean; hop count and the chain get their own columns.
                flat["redirect_hops"] = len(chain)
                flat["redirect_chain"] = _format_redirect_chain(chain)
                for key, value in list(flat.items()):
                    if isinstance(value, list):
                        # A CSV cell needs a deterministic scalar while JSON
                        # retains the native list.  ``[]`` means observed with
                        # no directive; a blank cell remains unobserved.
                        flat[key] = json.dumps(value, separators=(",", ":"))
                writer.writerow(flat)
    else:
        payload = {"schema_version": COMPARE_URLS_SCHEMA_VERSION, "rows": rows}
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _render_comparison_safe_value(value: object, digest: CorrelationDigest) -> object:
    """Project URL/text evidence before it enters a user-facing artifact."""
    if isinstance(value, str):
        try:
            parsed = urlsplit(value)
        except ValueError:
            return scrub_text(value)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return project_url(value, digest=digest).redacted
        return scrub_text(value)
    if isinstance(value, list):
        return [_render_comparison_safe_value(item, digest) for item in value]
    if isinstance(value, tuple):
        return [_render_comparison_safe_value(item, digest) for item in value]
    if isinstance(value, dict):
        return {str(key): _render_comparison_safe_value(item, digest) for key, item in value.items()}
    return value


def _render_candidate_stratum(candidate: Mapping[str, object]) -> str:
    """Return a deterministic, explicitly non-template path stratum label."""
    url = str(candidate["url"])
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or "unknown-host"
        segments = [segment for segment in parsed.path.split("/") if segment]
    except ValueError:
        host, segments = "invalid-host", []
    locale = str(candidate.get("html_lang") or "unknown").lower()
    section = segments[0].lower() if segments else "root"
    return f"host={host};locale={locale};path={section};depth={len(segments)}"


def _render_url_strata(
    candidates: Sequence[Mapping[str, object]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Map each candidate URL to its stratum and to how that stratum was set.

    An operator-supplied template label always wins; every other URL falls back
    to a computed path stratum, which is never described as a template.
    """
    strata: dict[str, str] = {}
    sources: dict[str, str] = {}
    for candidate in candidates:
        url = str(candidate["url"])
        if url in strata:
            continue
        label = candidate.get("template")
        if label:
            strata[url] = f"template={str(label).strip()}"
            sources[url] = "operator_template_label"
            continue
        strata[url] = _render_candidate_stratum(candidate)
        sources[url] = "computed_path_stratum"
    return strata, sources


def _render_stratum_coverage(url_strata: Mapping[str, str], selected: Sequence[str]) -> list[dict[str, object]]:
    """Reconcile per-stratum candidate counts with the URLs actually selected."""
    candidate_counts: dict[str, int] = {}
    for stratum in url_strata.values():
        candidate_counts[stratum] = candidate_counts.get(stratum, 0) + 1
    selected_counts: dict[str, int] = {}
    for url in selected:
        stratum = url_strata.get(url, "unknown")
        selected_counts[stratum] = selected_counts.get(stratum, 0) + 1
    return [
        {
            "stratum": stratum,
            "candidate_count": candidate_counts.get(stratum, 0),
            "selected_count": selected_counts.get(stratum, 0),
        }
        for stratum in sorted(candidate_counts)
    ]


def _select_run_render_candidates(
    candidates: Sequence[Mapping[str, object]], *, max_pages: int
) -> tuple[list[str], list[dict[str, object]], dict[str, str], dict[str, str]]:
    """Stratify one immutable run deterministically without reading its HTML.

    One URL from every material stratum is taken before a second URL from any
    stratum. This favors representative coverage while retaining a stable order
    and a hard rendering cap.
    """
    url_strata, stratum_sources = _render_url_strata(candidates)
    buckets: dict[str, list[str]] = {}
    for url, stratum in url_strata.items():
        buckets.setdefault(stratum, []).append(url)
    for urls in buckets.values():
        urls.sort()
    selected: list[str] = []
    positions = dict.fromkeys(buckets, 0)
    ordered_strata = sorted(buckets)
    while len(selected) < max_pages:
        added = False
        for stratum in ordered_strata:
            position = positions[stratum]
            urls = buckets[stratum]
            if position >= len(urls):
                continue
            selected.append(urls[position])
            positions[stratum] += 1
            added = True
            if len(selected) == max_pages:
                break
        if not added:
            break
    return selected, _render_stratum_coverage(url_strata, selected), url_strata, stratum_sources


def _render_template_labels(args: argparse.Namespace) -> dict[str, str]:
    """Read optional operator-supplied template labels from the CSV input."""
    csv_file = getattr(args, "csv_file", None)
    if not csv_file:
        return {}
    labelled = load_labelled_urls_from_csv(
        csv_file,
        column=args.csv_column,
        label_column=getattr(args, "csv_template_column", "template"),
        refuse_credentials=True,
    )
    return {url: label for url, label in labelled if label}


def _render_comparison_payload(
    comparisons: list[RenderParityComparison],
    *,
    selected_urls: list[str],
    capped: bool,
    input_metadata: Mapping[str, object] | None = None,
    url_strata: Mapping[str, str] | None = None,
    stratum_sources: Mapping[str, str] | None = None,
) -> dict[str, object]:
    digest = CorrelationDigest.for_run()
    rows: list[object] = []
    for item in comparisons:
        row = item.as_dict()
        if url_strata is not None:
            row["stratum"] = url_strata.get(item.url, "unknown")
            row["stratum_source"] = (stratum_sources or {}).get(item.url, "computed_path_stratum")
        rows.append(_render_comparison_safe_value(row, digest))
    state_counts: dict[str, int] = {}
    finding_counts: dict[str, int] = {}
    severity_counts: dict[str, int] = {}
    for comparison in comparisons:
        state_counts[comparison.state] = state_counts.get(comparison.state, 0) + 1
        for finding in comparison.findings:
            finding_counts[finding.code] = finding_counts.get(finding.code, 0) + 1
            severity_counts[finding.severity] = severity_counts.get(finding.severity, 0) + 1
    input_payload: dict[str, object] = {
        "selected_urls": [_render_comparison_safe_value(url, digest) for url in selected_urls],
        "selected_count": len(selected_urls),
        "input_capped": capped,
        "sampling_basis": "exact_operator_supplied_urls",
    }
    if input_metadata:
        safe_metadata = _render_comparison_safe_value(dict(input_metadata), digest)
        assert isinstance(safe_metadata, dict)
        input_payload.update(safe_metadata)
    return {
        "schema_version": RENDER_COMPARISON_SCHEMA_VERSION,
        "ruleset_version": RENDER_COMPARISON_RULESET_VERSION,
        "observed_at": datetime.now(UTC).isoformat(),
        "input": input_payload,
        "summary": {
            "states": state_counts,
            "findings": finding_counts,
            "severities": severity_counts,
        },
        "caveat": (
            "This compares the response HTML and hydrated DOM observed by one browser navigation. "
            "It is not proof of Googlebot rendering or indexing; use Search Console URL Inspection "
            "or verified Googlebot evidence for Google-specific conclusions."
        ),
        "results": rows,
    }


def _write_render_comparison_output(payload: dict[str, object], output: str) -> None:
    path = Path(output)
    if path.suffix.lower() != ".csv":
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return
    columns = [
        "url",
        "final_url",
        "status",
        "state",
        "state_reason",
        "primary_summary",
        "stratum",
        "stratum_source",
        "finding_code",
        "severity",
        "field",
        "explanation",
        "remediation",
        "raw_value",
        "rendered_value",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for item in cast("list[dict[str, object]]", payload["results"]):
            findings = cast("list[dict[str, object]]", item["findings"])
            base = {key: item.get(key) for key in columns[:8]}
            for finding in findings or [{}]:
                writer.writerow(
                    {
                        **base,
                        "finding_code": finding.get("code", ""),
                        "severity": finding.get("severity", ""),
                        "field": finding.get("field", ""),
                        "explanation": finding.get("explanation", ""),
                        "remediation": finding.get("remediation", ""),
                        "raw_value": json.dumps(finding.get("raw_value"), ensure_ascii=False),
                        "rendered_value": json.dumps(finding.get("rendered_value"), ensure_ascii=False),
                    }
                )


def _render_comparison_provenance_html(input_payload: Mapping[str, object]) -> str:
    """Describe the sample source honestly, including an interrupted source run."""
    facts: list[tuple[str, str]] = [
        ("Sampling basis", str(input_payload.get("sampling_basis", "unknown"))),
        ("Selected URLs", str(input_payload.get("selected_count", 0))),
        ("Input capped", str(input_payload.get("input_capped", False))),
    ]
    if input_payload.get("candidate_count") is not None:
        facts.append(("Candidate URLs", str(input_payload["candidate_count"])))
    source_run = input_payload.get("source_crawl_run")
    if isinstance(source_run, Mapping):
        completeness = "complete" if source_run.get("complete") else "partial or interrupted"
        facts.append(("Source crawl run", str(source_run.get("run_id", "unknown"))))
        facts.append(("Source run status", f"{source_run.get('status', 'unknown')} ({completeness})"))
    if input_payload.get("selected_at"):
        facts.append(("Selected at", str(input_payload["selected_at"])))
    rows = "".join(f"<tr><th>{html.escape(name)}</th><td>{html.escape(value)}</td></tr>" for name, value in facts)
    return f'<h2>Sample provenance</h2><table class="facts"><tbody>{rows}</tbody></table>'


def _render_comparison_strata_html(input_payload: Mapping[str, object]) -> str:
    """Render per-stratum coverage so totals reconcile with the detail rows."""
    strata = input_payload.get("strata")
    if not isinstance(strata, list) or not strata:
        return ""
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(cast('Mapping[str, object]', item).get('stratum', '')))}</td>"
        f"<td>{html.escape(str(cast('Mapping[str, object]', item).get('candidate_count', 0)))}</td>"
        f"<td>{html.escape(str(cast('Mapping[str, object]', item).get('selected_count', 0)))}</td>"
        "</tr>"
        for item in strata
    )
    selected_total = sum(
        int(cast("int", cast("Mapping[str, object]", item).get("selected_count", 0) or 0)) for item in strata
    )
    return (
        "<h2>Path strata coverage</h2>"
        "<p>Computed strata are path strata, not inferred templates. "
        f"Selected across strata: {selected_total}.</p>"
        "<table><thead><tr><th>Stratum</th><th>Candidates</th><th>Selected</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _write_render_comparison_html(payload: dict[str, object], output: str) -> None:
    """Write a bounded, self-contained analyst view without embedding HTML bodies."""
    results = cast("list[dict[str, object]]", payload["results"])
    input_payload = cast("dict[str, object]", payload.get("input", {}))
    rows: list[str] = []
    stratum_options: list[str] = []
    for result in results:
        findings = cast("list[dict[str, object]]", result["findings"])
        detail = (
            "<br>".join(html.escape(f"{item['severity']}: {item['code']} — {item['explanation']}") for item in findings)
            or "Equivalent"
        )
        stratum = str(result.get("stratum", "unknown"))
        if stratum not in stratum_options:
            stratum_options.append(stratum)
        rows.append(
            f'<tr data-stratum="{html.escape(stratum, quote=True)}">'
            f"<td>{html.escape(str(result['url']))}</td>"
            f"<td>{html.escape(stratum)}</td>"
            f"<td>{html.escape(str(result['state']))}</td>"
            f"<td>{html.escape(str(result['primary_summary']))}</td>"
            f"<td>{detail}</td>"
            "</tr>"
        )
    options = "".join(
        f'<option value="{html.escape(item, quote=True)}">{html.escape(item)}</option>'
        for item in sorted(stratum_options)
    )
    stratum_filter = (
        '<p><label for="stratum-filter">Filter by stratum: </label>'
        f'<select id="stratum-filter"><option value="">All strata</option>{options}</select></p>'
    )
    script = (
        "<script>document.getElementById('stratum-filter').addEventListener('change',function(event){"
        "var wanted=event.target.value;"
        "document.querySelectorAll('#results tbody tr').forEach(function(row){"
        "row.hidden=Boolean(wanted)&&row.getAttribute('data-stratum')!==wanted;});});</script>"
    )
    summary = cast("dict[str, object]", payload["summary"])
    document = f"""<!doctype html>
<html lang=\"en\"><head><meta charset=\"utf-8\"><title>Render parity audit</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;color:#1f2933}}table{{border-collapse:collapse;width:100%;margin-bottom:1.5rem}}th,td{{border:1px solid #cbd5e1;padding:.6rem;vertical-align:top;text-align:left}}th{{background:#0f6b5c;color:white}}table.facts th{{width:14rem}}code{{white-space:pre-wrap}}</style>
</head><body><h1>Raw versus rendered SEO parity</h1><p>{html.escape(str(payload["caveat"]))}</p>
<p><code>{html.escape(json.dumps(summary, ensure_ascii=False))}</code></p>
{_render_comparison_provenance_html(input_payload)}
{_render_comparison_strata_html(input_payload)}
<h2>Comparisons</h2>{stratum_filter}
<table id=\"results\"><thead><tr><th>URL</th><th>Stratum</th><th>Evidence state</th><th>Primary summary</th><th>Findings</th></tr></thead><tbody>{"".join(rows)}</tbody></table>
{script}
</body></html>"""
    Path(output).write_text(document, encoding="utf-8")


async def _run_compare_renders(args: argparse.Namespace) -> int:
    if args.max_pages < 1:
        _err("Error: --max-pages must be at least 1 for compare-renders")
        return EXIT_VALIDATION
    if args.render_concurrency > 2:
        _err("Error: --render-concurrency must be at most 2")
        return EXIT_VALIDATION
    try:
        args.js = True
        config = _build_config(args)
        config.backend = "playwright"
        config.capture_render_baseline = True
        config.max_concurrency = args.render_concurrency
        config.validate()
    except (OSError, ValueError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    explicit_urls = list(dict.fromkeys([*_collect_seed_urls(args), *config.csv_urls]))
    try:
        template_labels = _render_template_labels(args)
    except (OSError, ValueError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION
    source_run_id: str | None = args.crawl_run_id
    store: AsyncpgStore | None = None
    input_metadata: dict[str, object] | None = None
    if source_run_id:
        if explicit_urls:
            _err("Error: --crawl-run-id cannot be combined with URLs, --seed-url, or --csv-file")
            return EXIT_VALIDATION
        store = _store_from_args(args)
        try:
            await store.initialize()
            source_run = await store.get_crawl_run(source_run_id)
            if source_run is None:
                await store.close()
                store = None
                _err(f"Error: crawl run not found: {source_run_id}")
                return EXIT_VALIDATION
            if any(has_userinfo(str(seed)) for seed in source_run.get("seed_urls") or []):
                await store.close()
                store = None
                _err(
                    f"Error: crawl run {source_run_id} cannot be reused: it was started with a user name or password "
                    f"in a seed URL. Start a new crawl and {ADVICE}"
                )
                return EXIT_VALIDATION
            candidates = await store.fetch_render_comparison_candidates(run_id=source_run_id)
        except (OSError, ValueError, asyncpg.PostgresError) as exc:
            await store.close()
            store = None
            _err(f"Error: unable to select crawl run: {exc}")
            return EXIT_VALIDATION
        selected, strata, url_strata, stratum_sources = _select_run_render_candidates(
            candidates, max_pages=args.max_pages
        )
        input_metadata = {
            "sampling_basis": "deterministic_host_locale_path_depth_strata",
            "source_crawl_run": {
                "run_id": source_run_id,
                "status": source_run["status"],
                "complete": source_run["status"] == "complete",
                "interrupted": source_run["status"] == "interrupted",
            },
            "candidate_count": len(candidates),
            "sample_size": len(selected),
            "selected_at": datetime.now(UTC).isoformat(),
            "strata": strata,
        }
        capped = len(selected) < len(candidates)
    else:
        if not explicit_urls:
            _err("Error: provide a URL, one or more --seed-url values, --csv-file, or --crawl-run-id")
            return EXIT_VALIDATION
        selected = explicit_urls[: args.max_pages]
        capped = len(selected) < len(explicit_urls)
        url_strata, stratum_sources = _render_url_strata(
            [{"url": url, "template": template_labels.get(url)} for url in explicit_urls]
        )
        input_metadata = {"strata": _render_stratum_coverage(url_strata, selected)}
    engine = CrawlEngine(config)
    try:
        comparisons = await compare_rendered_sample(engine, selected, max_concurrent=args.render_concurrency)
    except BaseException:
        if store is not None:
            await store.close()
        raise
    finally:
        await engine.close()
    payload = _render_comparison_payload(
        comparisons,
        selected_urls=selected,
        capped=capped,
        input_metadata=input_metadata,
        url_strata=url_strata,
        stratum_sources=stratum_sources,
    )
    if args.output:
        _write_render_comparison_output(payload, args.output)
        print(f"Wrote {len(comparisons)} render-comparison rows to {args.output}")
    if args.html_report:
        _write_render_comparison_html(payload, args.html_report)
        print(f"Wrote render-comparison HTML report to {args.html_report}")
    if args.persist:
        if store is None:
            store = _store_from_args(args)
            try:
                await store.initialize()
            except (OSError, ValueError, asyncpg.PostgresError) as exc:
                await store.close()
                store = None
                _err(f"Error: unable to initialize render-comparison storage: {exc}")
                return EXIT_FAILURE
        try:
            session_id = await store.persist_render_comparison_session(
                source_crawl_run_id=source_run_id,
                schema_version=RENDER_COMPARISON_SCHEMA_VERSION,
                ruleset_version=RENDER_COMPARISON_RULESET_VERSION,
                input_metadata=cast("dict[str, object]", payload["input"]),
                summary=cast("dict[str, object]", payload["summary"]),
                results=cast("list[dict[str, object]]", payload["results"]),
            )
            print(f"Persisted render-comparison session {session_id}")
        except (OSError, ValueError, asyncpg.PostgresError) as exc:
            _err(f"Error: unable to persist render comparison: {exc}")
            return EXIT_FAILURE
        finally:
            await store.close()
            store = None
    elif store is not None:
        await store.close()
    summary = cast("dict[str, object]", payload["summary"])
    print(json.dumps({"schema_version": RENDER_COMPARISON_SCHEMA_VERSION, **summary}, indent=2))
    if all(item.state in {"inconclusive", "failed"} for item in comparisons):
        return EXIT_FAILURE
    if args.fail_on_incomplete and any(item.state != "complete" for item in comparisons):
        return EXIT_FAILURE
    severity_order = {"high": 3, "medium": 2, "low": 1, "any": 0}
    if args.fail_on:
        threshold = severity_order[args.fail_on]
        if any(severity_order[finding.severity] >= threshold for item in comparisons for finding in item.findings):
            return EXIT_FINDINGS
    return 0


async def _run_compact_html(args: argparse.Namespace) -> int:
    dsn = _build_dsn(args)
    store = _store_from_args(args)
    await store.initialize()
    try:
        stats = await store.html_storage_stats()
        print(f"Pages with HTML: {stats['pages_with_html']}")
        print(f"Legacy uncompressed rows: {stats['pages_legacy_uncompressed']}")
        if (code := _require_confirm(args, dsn)) is not None:
            return code
        result = await store.compact_html_storage(
            batch_size=args.batch_size,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, indent=2))
    finally:
        await store.close()
    return 0


async def _run_delete_crawl(args: argparse.Namespace) -> int:
    dsn = _build_dsn(args)
    try:
        # Resolve before connecting: the name shown, confirmed and dropped is
        # the one asyncpg connects to, or the command refuses outright.
        db_name = database_name_from_dsn(dsn)
    except ValueError as exc:
        _err(f"Refusing to delete: {exc}")
        return 2
    store = _store_from_args(args)
    await store.initialize()
    try:
        counts = await store.table_row_counts()
        queued, pending, done = await store.frontier_stats_all_runs()
        print(f"Database: {db_name}")
        print(f"Mode: {args.mode}")
        for table in (
            "pages",
            "urls",
            "frontier",
            "content",
            "page_analytics_hits",
            # Ticket 153: the security tables are crawler_cli tables too, so a
            # delete must show them rather than removing them invisibly.
            "security_findings",
            "security_evidence_raw",
            "security_run_retention",
        ):
            if table in counts:
                print(f"  {table}: {counts[table]:,}")
        print(f"  frontier: {done:,} done, {pending:,} pending, {queued:,} queued")
        if args.dry_run:
            print("Dry run — no changes made.")
            return 0
        if getattr(args, "confirm", None) != db_name:
            _err(f"Re-run with --confirm {db_name} to proceed.")
            return 2
        if args.mode == "drop-database":
            try:
                await store.drop_crawl_database(
                    maintenance_dsn=args.maintenance_dsn or None,
                )
            except ValueError as exc:
                _err(f"Refusing to drop: {exc}")
                return 2
            print(f"Dropped database {db_name}")
        else:
            await store.truncate_crawl_tables()
            print(f"Truncated crawler_cli tables in {db_name}")
    finally:
        if store.pool is not None:
            await store.close()
    return 0


async def _run_compact_crawl(args: argparse.Namespace) -> int:
    dsn = _build_dsn(args)
    store = _store_from_args(args)
    await store.initialize()
    try:
        run_id = await store.resolve_reporting_run_id(args.crawl_run_id)
        stats = await store.run_snapshot_html_stats(run_id=run_id)
        print(json.dumps(stats, indent=2))
        print(json.dumps({"security_evidence": await store.security_evidence_stats(run_id=run_id)}, indent=2))
        missing = stats["pages_with_html_missing_hash"]
        if args.require_hashes and missing > 0 and not args.backfill_hashes:
            _err(
                f"Refusing: {missing} pages have HTML but no content_hash_sha256. "
                "Re-crawl with --content-hashing or pass --backfill-hashes."
            )
            return 2
        if (code := _require_confirm(args, dsn)) is not None:
            return code
        if args.backfill_hashes:
            _err("Snapshot hashes are immutable; re-crawl the selected run to add missing hashes.")
            return 2
        result = await store.purge_run_snapshot_html(
            run_id=run_id, drop_headers=args.drop_headers, dry_run=args.dry_run
        )
        print(json.dumps(result, indent=2))
        # Ticket 153: the same exact run id governs the security tables.
        if getattr(args, "drop_security_evidence", False) or getattr(args, "drop_security_findings", False):
            security = await store.purge_run_security_evidence(
                run_id=run_id,
                drop_findings=getattr(args, "drop_security_findings", False),
                dry_run=args.dry_run,
            )
            print(json.dumps({"security_evidence": security}, indent=2))
        if args.dry_run:
            print("Dry run — HTML not purged.")
    except ValueError as exc:
        _err(f"Error: {exc}")
        return 2
    finally:
        await store.close()
    return 0


async def _run_generate_sitemap(args: argparse.Namespace) -> int:
    from .sitemap_generate import fetch_indexable_urls, write_sitemap

    store = _store_from_args(args)
    await store.initialize()
    try:
        run_id = await store.resolve_reporting_run_id(args.crawl_run_id)
        urls = await fetch_indexable_urls(store, run_id=run_id)
    except ValueError as exc:
        _err(f"Error: {exc}")
        return 2
    finally:
        await store.close()

    if not urls:
        _err("No indexable, canonical, 200-OK URLs found — nothing to write.")
        return 1

    written = write_sitemap(
        urls,
        args.output,
        base_url=getattr(args, "base_url", None),
        max_urls_per_file=args.max_urls_per_file,
    )
    print(f"Wrote {len(urls)} URLs to {len(written)} file(s):")
    for path in written:
        print(f"  {path}")
    return 0


async def _run_exposure_inventory(args: argparse.Namespace) -> int:
    """Run the authorised exposure inventory (ticket 146).

    The manifest is required and validated before anything touches the
    network: deriving and resolving extra hostnames widens the target set, so
    the operator must have declared those origins first.
    """
    from ipaddress import ip_network

    from .authorisation import compile_scope_predicate, load_scope_manifest

    if not getattr(args, "scope_manifest", ""):
        _err(
            "Error: exposure-inventory requires --scope-manifest; deriving hostnames "
            "expands the target set and must be declared first"
        )
        return EXIT_VALIDATION
    try:
        predicate = compile_scope_predicate(load_scope_manifest(args.scope_manifest))
        labels = normalise_labels(args.label) if args.label else DEFAULT_NONPROD_LABELS
    except (OSError, ValueError) as exc:
        _err(f"Error: {exc}")
        return EXIT_VALIDATION

    seeds = _collect_seed_urls(args)
    if not seeds:
        _err("Error: provide at least one crawled URL to derive candidates from")
        return EXIT_VALIDATION
    crawled_hosts = [host for host in (host_from_url(url) for url in seeds) if host]

    candidates = derive_candidate_hosts(crawled_hosts, labels=labels)
    decisions = authorise_candidates(candidates, predicate.manifest.allowed_origins)

    config = _build_config(args)
    engine = CrawlEngine(config)
    try:
        resolutions = await resolve_candidates(
            decisions,
            policy=DestinationPolicy(
                allow_private_network=config.allow_private_network,
                allow_networks=tuple(ip_network(cidr, strict=False) for cidr in config.allow_network_cidrs),
            ),
        )

        async def fetch(url: str):
            return await engine.crawl(url)

        evidence = await probe_candidates(resolutions, fetch, path=args.candidate_path)
    finally:
        await engine.close()

    payload = build_inventory_artifact(
        evidence,
        scope_manifest_digest=predicate.digest,
        labels=labels,
    )
    if args.output:
        Path(args.output).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote exposure inventory for {len(evidence)} candidates to {args.output}")
    summary = cast("dict[str, object]", payload["summary"])
    print(json.dumps({"schema_version": payload["schema_version"], **summary}, indent=2))
    return EXIT_SUCCESS


def _build_parser() -> argparse.ArgumentParser:
    parser = SafeArgumentParser(
        prog="crawler-cli",
        description="Async SEO crawler with PostgreSQL persistence",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging (shows frontier/robots/breaker detail)",
    )
    verbosity.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress INFO logs; only show warnings, errors, and final summary",
    )
    subparsers = parser.add_subparsers(dest="command")

    crawl_parser = subparsers.add_parser("crawl", help="Run a crawl")
    _add_crawl_args(crawl_parser)

    emb_parser = subparsers.add_parser(
        "generate-embeddings",
        help="Generate embeddings for crawled pages (OpenAI or local sentence-transformers)",
    )
    emb_parser.add_argument(
        "--provider",
        choices=("openai", "sentence-transformers"),
        default="openai",
        help="Embedding provider (default: openai; sentence-transformers is local, no API key)",
    )
    emb_parser.add_argument("--api-key", help="OpenAI API key (or set OPENAI_API_KEY)")
    emb_parser.add_argument(
        "--model",
        default=None,
        help="Embedding model (default: text-embedding-3-small for openai, "
        "paraphrase-multilingual-MiniLM-L12-v2 for sentence-transformers)",
    )
    emb_parser.add_argument(
        "--model-revision",
        default=None,
        help="HuggingFace model revision to pin (sentence-transformers only)",
    )
    emb_parser.add_argument(
        "--source",
        choices=("signature", "page-text"),
        default=None,
        help="Embed intent signatures or cleaned page text "
        "(default: signature for sentence-transformers, page-text for openai)",
    )
    emb_parser.add_argument(
        "--batch-size", type=positive_int, default=None, help="Batch size (default 10 openai, 64 local)"
    )
    emb_parser.add_argument(
        "--delay", type=non_negative_float, default=1.0, help="Delay between batches (seconds, openai)"
    )
    emb_parser.add_argument("--force", action="store_true", help="Regenerate existing embeddings")
    emb_parser.add_argument("--urls", nargs="*", help="Optional URL filter list")
    _add_postgres_args(emb_parser)
    _add_reporting_run_selector(emb_parser)

    sig_parser = subparsers.add_parser(
        "backfill-signatures",
        help="Compute intent signatures (trafilatura main text + unified hash) over stored HTML",
    )
    sig_parser.add_argument("--urls", nargs="*", help="Optional URL filter list")
    sig_parser.add_argument(
        "--boilerplate-share",
        type=probability,
        default=0.30,
        help="Min title share for per-site boilerplate stripping (default 0.30)",
    )
    sig_parser.add_argument(
        "--min-words",
        type=non_negative_int,
        default=50,
        help="Pages below this word count get signal_confidence=low (default 50)",
    )
    sig_parser.add_argument("--dry-run", action="store_true", help="Report counts without writing")
    _add_postgres_args(sig_parser)
    _add_reporting_run_selector(sig_parser)

    hreflang_parser = subparsers.add_parser(
        "hreflang-groups",
        help="Build hreflang alternate groups + resolve URL variants from crawler-captured edges",
    )
    _add_postgres_args(hreflang_parser)
    _add_reporting_run_selector(hreflang_parser)

    io_parser = subparsers.add_parser(
        "intent-overlap",
        help="Analyse intent overlap / de-canonicalisation risk over a crawled + embedded site",
    )
    io_parser.add_argument("--threshold", type=probability, default=0.85, help="Overlap threshold (default 0.85)")
    io_parser.add_argument(
        "--dup-threshold",
        type=probability,
        default=0.92,
        help="Duplicate / decanonicalisation threshold (default 0.92)",
    )
    io_parser.add_argument(
        "--hreflang-mode",
        choices=("suppress", "primary-only", "off"),
        default="suppress",
        help="suppress: skip intra-group pairs (default); primary-only: one page per group; off",
    )
    io_parser.add_argument("--primary-lang", default="en", help="Preferred language for primary-only mode")
    io_parser.add_argument("--no-lang-split", action="store_true", help="Compare across languages too")
    io_parser.add_argument(
        "--linkage", choices=("single", "complete"), default="single", help="Clustering linkage (default single)"
    )
    io_parser.add_argument("--out", default="./out", help="Output directory for CSV reports")
    io_parser.add_argument(
        "--thin-signature-words",
        type=non_negative_int,
        default=DEFAULT_THIN_SIGNATURE_WORDS,
        help=(
            "Pages whose signature text (title+h1+meta+extracted body) has fewer than this "
            f"many words are 'thin' (default {DEFAULT_THIN_SIGNATURE_WORDS}); a duplicate-risk page "
            "whose only high-similarity pairings are thin-vs-thin is relabelled 'thin content' "
            "instead of decanonicalisation risk. Calibrate per-site: compare pages.csv word_count "
            "(raw) against signature_words (distinguishing content)"
        ),
    )
    io_parser.add_argument(
        "--fail-on",
        choices=("duplicate", "overlap"),
        default=None,
        help="Exit non-zero when duplicate/overlap pairs exist (CI gating)",
    )
    io_parser.add_argument(
        "--ann",
        action="store_true",
        help="Use hnswlib ANN pair search above --ann-min-pages (needs the [ann] extra)",
    )
    io_parser.add_argument("--ann-min-pages", type=positive_int, default=10000, help="Page count before ANN activates")
    io_parser.add_argument("--ann-k", type=positive_int, default=128, help="hnswlib k neighbours")
    io_parser.add_argument(
        "--time-sequenced-section",
        action="append",
        dest="time_sequenced_section",
        metavar="PATH_PREFIX",
        default=None,
        help=(
            "Repeatable path prefix (e.g. /news) for a recurring-topic archive "
            "where near-duplicate pairs are usually editorially correct (QDF), "
            "not decanonicalisation candidates: intra-section pairs get a "
            "softer 'topical overlap (time-sequenced)' label and are excluded "
            "from --fail-on duplicate by default. Explicit opt-in only."
        ),
    )
    io_parser.add_argument(
        "--json-report",
        action="store_true",
        help=(
            "Also write report_data.json (pages/pairs/clusters + 2D projection "
            "coords) for interactive viewers (ticket 106). Default off."
        ),
    )
    io_parser.add_argument(
        "--json-min-similarity",
        type=float,
        default=None,
        help=(
            "When embedded page count >= 50000, omit pairs below this similarity "
            "from report_data.json (default: --threshold). Linear pages/clusters "
            "are always included."
        ),
    )
    io_parser.add_argument(
        "--projection-seed",
        type=int,
        default=42,
        help="Deterministic seed for UMAP/PCA 2D projection in report_data.json (default 42)",
    )
    io_parser.add_argument(
        "--html-report",
        action="store_true",
        help=(
            "Write report.html as well as report_data.json (implies --json-report). "
            "Self-contained offline cluster map + tables (ticket 107)."
        ),
    )
    _add_postgres_args(io_parser)
    _add_reporting_run_selector(io_parser)

    render_parser = subparsers.add_parser(
        "render-report",
        help="Render report_data.json as a self-contained offline HTML cluster report",
    )
    render_parser.add_argument(
        "--data",
        required=True,
        help="Path to report_data.json from intent-overlap --json-report",
    )
    render_parser.add_argument(
        "-o",
        "--output",
        default="report.html",
        help="Output HTML path (default: report.html)",
    )

    report_parser = subparsers.add_parser(
        "report",
        help="Print SEO audit reports (orphans, redirect chains, CWV, analytics coverage) from a stored crawl",
    )
    report_parser.add_argument(
        "reports",
        nargs="*",
        metavar="REPORT",
        help=(f"Reports to run (default: all that need no extra flags). Valid: {', '.join(_REPORT_NAMES)}"),
    )
    report_parser.add_argument(
        "--format",
        choices=("table", "json", "csv"),
        default="table",
        help="table: aligned text; json: one object keyed by report; csv: one file per report (default: table)",
    )
    report_parser.add_argument(
        "--out",
        help="Output path: a file for table/json (default stdout), a directory for csv (required)",
    )
    report_parser.add_argument(
        "--limit",
        type=non_negative_int,
        default=50,
        help="Row cap for the slowest and cwv reports (default 50)",
    )
    report_parser.add_argument(
        "--min-outlinks",
        type=non_negative_int,
        default=5,
        help="Minimum outlinks for the hub-pages report (default 5)",
    )
    report_parser.add_argument(
        "--vendor",
        help="Restrict missing-analytics to pages lacking this vendor (e.g. 'ga4')",
    )
    report_parser.add_argument(
        "--expected-id",
        help="Analytics identifier the missing-expected-id report checks for (e.g. 'G-XXXX')",
    )
    report_parser.add_argument(
        "--simhash-threshold",
        type=non_negative_int,
        default=4,
        help="Maximum Hamming distance for near-duplicates (default 4)",
    )
    report_parser.add_argument(
        "--similarity-limit",
        type=non_negative_int,
        default=5000,
        help="Maximum indexable pages compared by near-duplicates (default 5000)",
    )
    _add_postgres_args(report_parser)
    _add_reporting_run_selector(report_parser)

    audit_parser = subparsers.add_parser(
        "technical-audit",
        help="Build a deterministic technical-audit evidence bundle from one stored crawl run",
    )
    audit_parser.add_argument("--out", required=True, help="Write the deterministic audit JSON to this path")
    audit_parser.add_argument(
        "--simhash-threshold",
        type=non_negative_int,
        default=4,
        help="Maximum Hamming distance for near-duplicates (default 4)",
    )
    audit_parser.add_argument(
        "--similarity-limit",
        type=non_negative_int,
        default=5000,
        help="Maximum indexable pages compared by near-duplicates (default 5000)",
    )
    audit_parser.add_argument(
        "--search-evidence",
        help="CSV or JSON Search Console/URL Inspection records. Required fields: url, source, export_date.",
    )
    audit_parser.add_argument(
        "--inventory-interaction-evidence",
        help=(
            "CSV or JSON initial-render versus interaction capture. Required fields: "
            "source_url, action, initial_document_url_count, post_interaction_document_url_count."
        ),
    )
    audit_parser.add_argument(
        "--fetch-current-robots-sitemaps",
        action="store_true",
        help=(
            "Fetch the current robots.txt, sitemaps and a sample of sitemap URLs for the run's hosts "
            "(robots-controls and sitemap-integrity). No network requests are made without this flag."
        ),
    )
    audit_parser.add_argument("--current-max-sitemaps", type=positive_int, default=100)
    audit_parser.add_argument("--current-max-sitemap-urls", type=positive_int, default=100_000)
    audit_parser.add_argument("--current-max-live-samples", type=non_negative_int, default=25)
    audit_parser.add_argument("--scope-manifest", help="Authorization manifest for --fetch-current-robots-sitemaps")
    audit_parser.add_argument(
        "--ticket-language",
        help="Ticket-language JSON. Defaults to the bundled crawler_cli/templates/technical-audit-ticket-language.json.",
    )
    audit_parser.add_argument(
        "--google-sheets-template",
        help="Copy this Google Sheets template (default: the template contract's) and publish the Tickets and the evidence tabs of checks with issues.",
    )
    audit_parser.add_argument("--google-sheets-title", help="Title for the copied Google Sheet.")
    audit_parser.add_argument("--google-sheets-folder", help="Optional Google Drive folder ID for the copied sheet.")
    audit_parser.add_argument(
        "--google-sheets-contract",
        help="Template contract JSON (template ID, Tickets tab, columns, dropdown values, protected tabs); "
        "default the bundled crawler_cli/templates/google-sheets-template-contract.json. Its template is used when "
        "--google-sheets-template is omitted.",
    )
    audit_parser.add_argument(
        "--google-sheets-credentials",
        help="Service-account credential file; otherwise GOOGLE_DOCS_OAUTH_TOKEN_FILE is used.",
    )
    _add_postgres_args(audit_parser)
    _add_reporting_run_selector(audit_parser)

    questions_parser = subparsers.add_parser(
        "technical-audit-questions",
        help="Answer the audit template's Questions tab from a saved technical-audit JSON",
    )
    questions_parser.add_argument(
        "--audit", help="technical-audit JSON written by technical-audit --out (required unless --check-template)"
    )
    questions_parser.add_argument(
        "--out", help="Write the question answers JSON to this path (required unless --check-template)"
    )
    questions_parser.add_argument(
        "--site-profile",
        help="Site profile JSON (see crawler_cli/templates/site-profile.example.json); questions needing it stay Pending without it.",
    )
    questions_parser.add_argument(
        "--questions",
        help="Question registry JSON. Defaults to the bundled crawler_cli/templates/technical-audit-questions.json.",
    )
    questions_parser.add_argument(
        "--ticket-language",
        help="Ticket-language JSON. Defaults to the bundled crawler_cli/templates/technical-audit-ticket-language.json.",
    )
    questions_parser.add_argument(
        "--observations",
        action="append",
        help="Observation bundle for the same crawl run (technical-audit-observations or supplied; repeatable).",
    )
    questions_parser.add_argument(
        "--google-sheets-template",
        help="Copy this Google Sheets template (default: the template contract's) and publish the ticketed answers only: Questions, Tickets and their data tabs.",
    )
    questions_parser.add_argument("--google-sheets-title", help="Title for the copied Google Sheet.")
    questions_parser.add_argument(
        "--google-sheets-folder", help="Optional Google Drive folder ID for the copied sheet."
    )
    questions_parser.add_argument(
        "--google-sheets-contract",
        help="Template contract JSON (template ID, Tickets tab, columns, dropdown values, protected tabs); "
        "default the bundled crawler_cli/templates/google-sheets-template-contract.json. Its template is used when "
        "--google-sheets-template is omitted.",
    )
    questions_parser.add_argument(
        "--google-sheets-credentials",
        help="Service-account credential file; otherwise GOOGLE_DOCS_OAUTH_TOKEN_FILE is used.",
    )
    questions_parser.add_argument(
        "--check-template",
        action="store_true",
        help="Read-only: compare the template's Priority / Ticket Classification dropdown sources "
        "(--google-sheets-template, else the contract's) with the contract's value sets, print the "
        "diff and exit non-zero on a mismatch. Answers nothing and writes nothing; --audit and --out "
        "are not needed.",
    )

    observations_parser = subparsers.add_parser(
        "technical-audit-observations",
        help="Write a run-scoped observation bundle for technical-audit-questions --observations",
    )
    observations_parser.add_argument("--crawl-run-id", required=True, help="Crawl run the observations belong to")
    observations_parser.add_argument("--out", required=True, help="Write the observation bundle JSON to this path")
    observations_parser.add_argument(
        "--html-signals",
        action="store_true",
        help="Scan the run's stored raw HTML for mixed content, forms, head resources, fonts, spam and link signals.",
    )
    observations_parser.add_argument(
        "--site-host",
        action="append",
        help="Extra host treated as the site's own when classifying links (repeatable); each page's host always is.",
    )
    observations_parser.add_argument(
        "--render-comparison",
        action="append",
        help="compare-renders --crawl-run-id JSON output to include as render-parity evidence (repeatable).",
    )
    observations_parser.add_argument(
        "--exposure-inventory",
        action="append",
        help="exposure-inventory JSON artifact to include as host-probe evidence (repeatable).",
    )
    observations_parser.add_argument(
        "--robots-txt",
        action="append",
        metavar="HOST=FILE",
        help="Saved robots.txt body for a host, for the AI-crawler policy question (repeatable).",
    )
    observations_parser.add_argument(
        "--ai-governance",
        action="store_true",
        help="Fetch each seed origin's robots.txt and /llms.txt through the guarded engine (robots-txt observations).",
    )
    observations_parser.add_argument(
        "--ai-governance-max-origins", type=int, default=10, help="Most seed origins to probe for AI governance."
    )
    observations_parser.add_argument(
        "--probe-accept-language",
        action="store_true",
        help="Probe seed and locale roots with a fixed Accept-Language set, persist the session, "
        "and write locale-probe observations.",
    )
    observations_parser.add_argument(
        "--accept-language-max-targets", type=int, default=5, help="Most roots to probe with Accept-Language."
    )
    observations_parser.add_argument(
        "--accept-language-max-hops", type=int, default=5, help="Redirect hops followed per Accept-Language probe."
    )
    probe_transport = observations_parser.add_argument_group(
        "Live probe transport (all live probes; the browser probes use the User-Agent and delay only)",
        "Same transport and identity options as crawl, so a protected site is probed the way it was crawled.",
    )
    probe_transport.add_argument("--http-backend", choices=["aiohttp", "curl_cffi"], help="HTTP backend for probes")
    probe_transport.add_argument(
        "--impersonate",
        dest="curl_impersonate",
        default="",
        metavar="TARGET",
        help="curl_cffi only: browser TLS/HTTP fingerprint for probes (e.g. firefox). Implies "
        "--http-backend curl_cffi. Pass a matching --custom-ua: Cloudflare blocks a mismatched one. "
        "Without it robots.txt is matched against the '*' group only; --custom-ua sets the token.",
    )
    probe_transport.add_argument(
        "--custom-ua",
        "--user-agent",
        dest="custom_ua",
        help="User-Agent for probes (default canonicalbot/0.1, or the impersonated profile's own).",
    )
    probe_transport.add_argument(
        "--no-challenge-detection",
        action="store_true",
        help="Turn off the engine's body-signature challenge detector for probes (Turnstile pages "
        "false-positive). A cf-mitigated: challenge header or a challenge page on 403/429/503 is still "
        "recorded as challenged and never compared.",
    )
    probe_transport.add_argument(
        "--probe-delay",
        type=non_negative_float,
        default=1.0,
        metavar="SECONDS",
        help="Minimum gap between probe requests (default 1.0; 0 disables the limiter).",
    )
    live = observations_parser.add_argument_group(
        "Host, path, link and browser probes",
        "Each is opt-in and capped. Anything not answered is recorded as such and never counts as clean.",
    )
    live.add_argument(
        "--scope-manifest",
        help="crawler-cli/scope-manifest/1 authorisation. Required by --probe-hosts and "
        "--recheck-external-links, and by any live probe when the crawl used one.",
    )
    live.add_argument("--site-profile", help="Site profile JSON (nonproduction_hosts, templates, canonical_host).")
    live.add_argument(
        "--probe-hosts",
        action="store_true",
        help="Request / on the site profile's nonproduction_hosts that the manifest authorises (host-probe).",
    )
    live.add_argument("--probe-hosts-max", type=int, default=10, help="Most profile hosts to probe (max 25).")
    live.add_argument(
        "--probe-utility-paths",
        metavar="POLICY_JSON",
        help='Approved path classes, {"protected": [...], "public-utility": [...]}, requested without '
        "authentication (utility-path-probe).",
    )
    live.add_argument("--utility-paths-max", type=int, default=20, help="Most utility URLs to probe (max 100).")
    live.add_argument(
        "--recheck-external-links",
        action="store_true",
        help="Request the manifest-authorised external links found in stored HTML (external-link-recheck).",
    )
    live.add_argument("--external-links-max", type=int, default=25, help="Most external targets to request (max 25).")
    live.add_argument(
        "--render-trace",
        action="store_true",
        help="Desktop Playwright render of sampled pages. "
        "A scope manifest governs the pages navigated to, including top-level redirects and script "
        "navigations, not the subresources or iframes they load (as with crawl --js); the destination "
        "guard applies to all of them.",
    )
    live.add_argument(
        "--mobile-render",
        action="store_true",
        help="Mobile Playwright render of sampled pages. "
        "A scope manifest governs the pages navigated to, including top-level redirects and script "
        "navigations, not the subresources or iframes they load (as with crawl --js); the destination "
        "guard applies to all of them.",
    )
    live.add_argument("--render-per-template", type=int, default=3, help="Pages rendered per template.")
    live.add_argument("--render-max-pages", type=int, default=10, help="Most pages rendered per render kind (max 50).")
    live.add_argument("--playwright-executable-path", help="Chromium binary for the render probes.")
    observations_parser.add_argument(
        "--tls-probe",
        action="store_true",
        help="Read Strict-Transport-Security headers from the run's stored HTTPS responses (tls-probe observations).",
    )
    _add_postgres_args(observations_parser)

    backlink_parser = subparsers.add_parser(
        "import-backlinks",
        help="Attach an inbound-link export to an existing crawl run",
    )
    backlink_parser.add_argument("file", help="Backlink CSV/TSV export (UTF-8 or UTF-16)")
    backlink_parser.add_argument(
        "--crawl-run-id",
        required=True,
        help="Existing crawl run whose target URLs receive the backlink evidence",
    )
    backlink_parser.add_argument(
        "--target-column",
        default="Target URL",
        help="Column containing the crawled-site URL (default: %(default)s)",
    )
    backlink_parser.add_argument(
        "--referring-column",
        default="Referring page URL",
        help="Column containing the external referring URL (default: %(default)s)",
    )
    _add_postgres_args(backlink_parser)

    rec_parser = subparsers.add_parser(
        "reconcile-sources",
        help="Reconcile a stored crawl's link graph with sitemaps, Search Console and backlink URL exports",
    )
    rec_parser.add_argument("--out", required=True, help="Write the deterministic reconciliation JSON to this path")
    rec_parser.add_argument("--csv-out", help="Optionally write the per-URL breakdown as CSV")
    rec_parser.add_argument(
        "--sitemap-file",
        dest="sitemap_files",
        action="append",
        default=[],
        metavar="PATH",
        help="Local XML, text or .gz sitemap file; repeat for index children (index children are not fetched)",
    )
    rec_parser.add_argument(
        "--fetch-current-sitemaps",
        action="store_true",
        help="Fetch current robots.txt-declared and well-known sitemaps for the run's hosts through the guarded engine",
    )
    rec_parser.add_argument("--scope-manifest", help="Authorization manifest for --fetch-current-sitemaps")
    rec_parser.add_argument("--current-max-sitemaps", type=positive_int, default=100)
    rec_parser.add_argument("--current-max-sitemap-urls", type=positive_int, default=100_000)
    rec_parser.add_argument(
        "--no-crawl-sitemap-provenance",
        action="store_true",
        help="Do not treat URLs the crawl discovered via sitemaps (url_sources) as sitemap members",
    )
    rec_parser.add_argument(
        "--gsc-export",
        dest="gsc_exports",
        action="append",
        default=[],
        metavar="PATH",
        help="Search Console URL export (CSV with a URL/'Top pages' column, or one URL per line); repeatable",
    )
    rec_parser.add_argument("--gsc-column", help="URL column name in --gsc-export (default: auto-detect)")
    rec_parser.add_argument(
        "--backlinks-export",
        dest="backlinks_exports",
        action="append",
        default=[],
        metavar="PATH",
        help="Backlink target URL export (UTF-8 CSV with a URL column, or one URL per line); repeatable",
    )
    rec_parser.add_argument("--backlinks-column", help="URL column name in --backlinks-export (default: auto-detect)")
    _add_postgres_args(rec_parser)
    _add_reporting_run_selector(rec_parser)

    cmp_parser = subparsers.add_parser(
        "compare",
        help="Compare two crawls (saved JSON artifacts or stored runs), with optional host remapping",
    )
    cmp_parser.add_argument(
        "baseline_json", nargs="?", help="Baseline crawl JSON path (omit when using --baseline-store)"
    )
    cmp_parser.add_argument(
        "candidate_json", nargs="?", help="Candidate crawl JSON path (omit when using --candidate-store)"
    )
    cmp_parser.add_argument("--baseline-label", default="baseline")
    cmp_parser.add_argument("--candidate-label", default="candidate")
    cmp_parser.add_argument("--compare-links", action="store_true")
    cmp_parser.add_argument(
        "--baseline-store",
        metavar="DSN",
        help=(
            "Load the baseline side from a PostgreSQL crawl (DSN) instead of a JSON artifact. "
            f"Prefer the environment: {store_dsn_env_vars('baseline')[0]} or --baseline-store-env"
        ),
    )
    cmp_parser.add_argument(
        "--baseline-store-env",
        metavar="VAR",
        help="Name of an environment variable holding the baseline store DSN",
    )
    cmp_parser.add_argument(
        "--candidate-store",
        metavar="DSN",
        help=(
            "Load the candidate side from a PostgreSQL crawl (DSN) instead of a JSON artifact. "
            f"Prefer the environment: {store_dsn_env_vars('candidate')[0]} or --candidate-store-env"
        ),
    )
    cmp_parser.add_argument(
        "--candidate-store-env",
        metavar="VAR",
        help="Name of an environment variable holding the candidate store DSN",
    )
    cmp_parser.add_argument("--baseline-run", metavar="RUN_ID", help="Crawl run id for --baseline-store")
    cmp_parser.add_argument("--candidate-run", metavar="RUN_ID", help="Crawl run id for --candidate-store")
    cmp_parser.add_argument(
        "--replace",
        action="append",
        default=[],
        metavar="FROM=TO",
        help="Literal FROM=TO replacement applied to text/URLs before diffing (repeatable, ordered)",
    )
    cmp_parser.add_argument(
        "--simhash-threshold",
        type=non_negative_int,
        default=DEFAULT_SIMHASH_THRESHOLD,
        help=f"Hamming distance at/under which a page is 'near' rather than 'changed' (default {DEFAULT_SIMHASH_THRESHOLD})",
    )
    cmp_parser.add_argument("--output", help="Write comparison rows JSON to this path")
    cmp_parser.add_argument("--persist", action="store_true", help="Persist comparison to PostgreSQL")
    _add_postgres_args(cmp_parser)

    urls_parser = subparsers.add_parser(
        "compare-urls",
        help="Compare mapped source->target URL pairs from a CSV and validate redirects",
    )
    urls_parser.add_argument("--pairs", required=True, metavar="CSV", help="Mapping CSV with source/target columns")
    urls_parser.add_argument(
        "--source-column", default="source_url", help="CSV source URL column (default: source_url)"
    )
    urls_parser.add_argument(
        "--target-column", default="target_url", help="CSV target URL column (default: target_url)"
    )
    urls_parser.add_argument("--source-artifact", metavar="JSON", help="Source-side crawl JSON to resolve pages from")
    urls_parser.add_argument("--target-artifact", metavar="JSON", help="Target-side crawl JSON to resolve pages from")
    urls_parser.add_argument(
        "--source-store",
        metavar="DSN",
        help=(
            "Source-side PostgreSQL crawl (DSN). Prefer the environment: "
            f"{store_dsn_env_vars('source')[0]} or --source-store-env"
        ),
    )
    urls_parser.add_argument(
        "--source-store-env",
        metavar="VAR",
        help="Name of an environment variable holding the source store DSN",
    )
    urls_parser.add_argument(
        "--target-store",
        metavar="DSN",
        help=(
            "Target-side PostgreSQL crawl (DSN). Prefer the environment: "
            f"{store_dsn_env_vars('target')[0]} or --target-store-env"
        ),
    )
    urls_parser.add_argument(
        "--target-store-env",
        metavar="VAR",
        help="Name of an environment variable holding the target store DSN",
    )
    urls_parser.add_argument("--source-run", metavar="RUN_ID", help="Crawl run id for --source-store")
    urls_parser.add_argument("--target-run", metavar="RUN_ID", help="Crawl run id for --target-store")
    urls_parser.add_argument(
        "--fetch-missing",
        action="store_true",
        help="Live-fetch any pair URL not found in an artifact/store (one batched crawl per side)",
    )
    urls_parser.add_argument(
        "--backend",
        choices=["aiohttp", "curl_cffi", "playwright"],
        default="aiohttp",
        help="Backend for --fetch-missing live fetches (default: aiohttp)",
    )
    urls_parser.add_argument(
        "--ignore-robots",
        action="store_true",
        help="Explicit robots.txt override on live fetches for an authorised job. The "
        "default is to honour robots.txt and crawl-delay.",
    )
    urls_parser.add_argument(
        "--replace",
        action="append",
        default=[],
        metavar="FROM=TO",
        help="Literal FROM=TO replacement applied before content hashing (repeatable, ordered)",
    )
    urls_parser.add_argument("--simhash-threshold", type=non_negative_int, default=DEFAULT_SIMHASH_THRESHOLD)
    urls_parser.add_argument("--source-label", default="source")
    urls_parser.add_argument("--target-label", default="target")
    urls_parser.add_argument("--output", help="Write rows to this path (.csv for CSV, else JSON)")
    urls_parser.add_argument("--persist", action="store_true", help="Persist rows as a comparison session")
    urls_parser.add_argument(
        "--fail-on",
        choices=["redirect_mismatch", "content_changed", "any"],
        help="Return a non-zero exit code when any pair trips this condition (CI gate)",
    )
    _add_postgres_args(urls_parser)

    render_compare_parser = subparsers.add_parser(
        "compare-renders",
        help="Compare initial response HTML with the hydrated DOM from one Playwright navigation",
    )
    _add_crawl_args(render_compare_parser)
    render_compare_parser.set_defaults(max_pages=20)
    for action in render_compare_parser._actions:
        if action.dest == "url":
            action.nargs = "*"
            action.help = "One or more exact URLs to compare (input order is retained)."
        if action.dest == "max_pages":
            action.help = "Maximum exact URLs to compare (default 20; must be at least 1)."
        if action.dest == "crawl_run_id":
            action.help = "Crawl run whose successful stored HTML snapshots select live recheck URLs."
    render_compare_parser.add_argument(
        "--render-concurrency",
        type=positive_int,
        default=1,
        help="Simultaneous browser comparisons (1-2; default 1)",
    )
    render_compare_parser.add_argument(
        "--output",
        help="Write versioned comparison JSON (or CSV when the filename ends in .csv)",
    )
    render_compare_parser.add_argument("--html-report", help="Write a self-contained HTML summary report")
    render_compare_parser.add_argument(
        "--csv-template-column",
        default="template",
        help="Optional CSV column holding operator template labels (default: template)",
    )
    render_compare_parser.add_argument(
        "--persist",
        action="store_true",
        help="Persist bounded redacted evidence as a render-comparison session (PostgreSQL)",
    )
    render_compare_parser.add_argument(
        "--fail-on",
        choices=("high", "medium", "low", "any"),
        help="Return findings exit code 3 when a matching severity is observed",
    )
    render_compare_parser.add_argument(
        "--fail-on-incomplete",
        action="store_true",
        help="Return failure exit code 1 when any URL lacks complete render evidence",
    )

    compact_html_parser = subparsers.add_parser(
        "compact-html",
        help="Gzip-compress legacy uncompressed HTML in pages.html_compressed",
    )
    compact_html_parser.add_argument("--batch-size", type=positive_int, default=500)
    _add_confirm_args(compact_html_parser)
    _add_postgres_args(compact_html_parser)

    delete_parser = subparsers.add_parser(
        "delete-crawl",
        help="Truncate all crawler_cli tables or drop the crawl database",
    )
    delete_parser.add_argument(
        "--mode",
        choices=("truncate", "drop-database"),
        default="truncate",
        help="truncate: empty tables in place; drop-database: DROP DATABASE",
    )
    delete_parser.add_argument(
        "--maintenance-dsn",
        help="DSN for postgres DB used when --mode drop-database (default: same host, db postgres)",
    )
    _add_confirm_args(delete_parser)
    _add_postgres_args(delete_parser)

    compact_parser = subparsers.add_parser(
        "compact-crawl",
        help="Drop stored HTML while keeping audit metadata and content hashes",
    )
    compact_parser.add_argument("--batch-size", type=positive_int, default=500)
    compact_parser.add_argument(
        "--require-hashes",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Refuse to purge HTML unless content_hash_sha256 exists (default: on)",
    )
    compact_parser.add_argument(
        "--backfill-hashes",
        action="store_true",
        help="Compute missing hashes from stored HTML before purging",
    )
    compact_parser.add_argument(
        "--drop-headers",
        action="store_true",
        help="Also clear pages.headers_json",
    )
    compact_parser.add_argument(
        "--vacuum",
        action="store_true",
        help="Run VACUUM ANALYZE pages after purge (can be slow)",
    )
    # Ticket 153: security evidence follows the same run-scoped retention rules
    # as stored HTML. Raw evidence is purged on request; the redacted findings
    # survive so a report stays reproducible without the sensitive material.
    compact_parser.add_argument(
        "--drop-security-evidence",
        action="store_true",
        help="Also purge this run's raw security evidence, keeping redacted findings",
    )
    compact_parser.add_argument(
        "--drop-security-findings",
        action="store_true",
        help="Also delete this run's redacted security findings (separate, stronger choice)",
    )
    _add_confirm_args(compact_parser)
    _add_postgres_args(compact_parser)
    _add_reporting_run_selector(compact_parser)

    sitemap_parser = subparsers.add_parser(
        "generate-sitemap",
        help="Generate sitemap.xml from indexable, canonical, 200-OK URLs in a crawl",
    )
    sitemap_parser.add_argument(
        "-o",
        "--output",
        default="sitemap.xml",
        help="Output path for the sitemap (default: sitemap.xml)",
    )
    sitemap_parser.add_argument(
        "--base-url",
        help="Base URL used to build child <loc>s when the sitemap is split into an index",
    )
    sitemap_parser.add_argument(
        "--max-urls-per-file",
        type=positive_int,
        default=50_000,
        help="Split into a sitemap index above this many URLs (default 50000)",
    )
    _add_postgres_args(sitemap_parser)
    _add_reporting_run_selector(sitemap_parser)

    exposure_parser = subparsers.add_parser(
        "exposure-inventory",
        help="Inventory declared non-production hosts and error-template exposure (authorised operators only)",
    )
    exposure_parser.add_argument("url", nargs="*", help="Crawled URLs whose registrable domains seed the candidates")
    exposure_parser.add_argument(
        "--label",
        action="append",
        default=[],
        metavar="LABEL",
        help="Additional non-production DNS label (repeatable; wildcards are rejected)",
    )
    exposure_parser.add_argument(
        "--candidate-path",
        default="/",
        help="The one exact path requested on each authorised candidate (default: /)",
    )
    exposure_parser.add_argument("-o", "--output", help="Write the versioned JSON inventory artifact")
    _add_crawl_args(exposure_parser)

    install_parser = subparsers.add_parser(
        "install-obscura",
        help="Download the prebuilt Obscura browser binary for this platform",
    )
    install_parser.add_argument(
        "--obscura-version",
        default=None,
        help="Obscura release tag to install (default: the version pinned in crawler_cli)",
    )
    install_parser.add_argument(
        "--force",
        action="store_true",
        help="Reinstall even if Obscura is already present",
    )

    return parser


_BARE_DOMAIN_RE = None  # compiled lazily


def _looks_like_hostname(token: str) -> bool:
    """Return True if *token* looks like a bare hostname or host:port."""
    import re

    global _BARE_DOMAIN_RE
    if _BARE_DOMAIN_RE is None:
        # matches e.g. example.com, example.com/path, localhost, 192.168.1.1:8080
        _BARE_DOMAIN_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z]{2,}|:\d+)")
    return bool(_BARE_DOMAIN_RE.match(token))


def _normalize_argv(argv: list[str]) -> list[str]:
    if not argv:
        return ["crawl"]
    if argv[0] in {
        "crawl",
        "generate-embeddings",
        "backfill-signatures",
        "hreflang-groups",
        "intent-overlap",
        "render-report",
        "report",
        "technical-audit",
        "technical-audit-questions",
        "technical-audit-observations",
        "import-backlinks",
        "reconcile-sources",
        "compare",
        "compare-urls",
        "compare-renders",
        "compact-html",
        "delete-crawl",
        "compact-crawl",
        "generate-sitemap",
        "exposure-inventory",
        "install-obscura",
    }:
        return argv
    if "://" in argv[0]:
        return ["crawl", *argv]
    if _looks_like_hostname(argv[0]):
        return ["crawl", f"https://{argv[0]}", *argv[1:]]
    # A CSV can provide every seed, so it is a complete bare crawl invocation
    # even without a positional URL. Keep the documented command form routed
    # to the crawl parser rather than treating --csv-file as a top-level flag.
    if argv[0] == "--csv-file":
        return ["crawl", *argv]
    return argv


def _run_install_obscura(args: argparse.Namespace) -> int:
    from .obscura_install import DEFAULT_OBSCURA_VERSION, install_obscura

    version = getattr(args, "obscura_version", None) or DEFAULT_OBSCURA_VERSION
    try:
        install_obscura(
            version, force=getattr(args, "force", False), log=lambda message: print(scrub_text(str(message)))
        )
    except Exception as exc:  # noqa: BLE001 - surface a clean CLI error
        _err(f"Error installing Obscura: {exc}")
        return 1
    return 0


async def _dispatch(args: argparse.Namespace) -> int:
    command = args.command or "crawl"
    if command == "install-obscura":
        return _run_install_obscura(args)
    if command == "crawl":
        return await _run_crawl(args)
    if command == "generate-embeddings":
        return await _run_embeddings(args)
    if command == "backfill-signatures":
        return await _run_backfill_signatures(args)
    if command == "hreflang-groups":
        return await _run_hreflang_groups(args)
    if command == "intent-overlap":
        return await _run_intent_overlap(args)
    if command == "render-report":
        return _run_render_report(args)
    if command == "report":
        return await _run_report(args)
    if command == "technical-audit":
        return await _run_technical_audit(args)
    if command == "technical-audit-questions":
        return _run_technical_audit_questions(args)
    if command == "technical-audit-observations":
        return await _run_technical_audit_observations(args)
    if command == "import-backlinks":
        return await _run_import_backlinks(args)
    if command == "reconcile-sources":
        return await _run_reconcile_sources(args)
    if command == "compare":
        return await _run_compare(args)
    if command == "compare-urls":
        return await _run_compare_urls(args)
    if command == "compare-renders":
        return await _run_compare_renders(args)
    if command == "compact-html":
        return await _run_compact_html(args)
    if command == "delete-crawl":
        return await _run_delete_crawl(args)
    if command == "compact-crawl":
        return await _run_compact_crawl(args)
    if command == "generate-sitemap":
        return await _run_generate_sitemap(args)
    if command == "exposure-inventory":
        return await _run_exposure_inventory(args)
    _err(f"Unknown command: {command}")
    return 2


def _web_urls(value: object) -> Iterator[str]:
    """Every ``http``/``https`` string anywhere in a JSON value."""
    if isinstance(value, str):
        if value.strip().lower().startswith(("http://", "https://")):
            yield value
    elif isinstance(value, dict | list):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _web_urls(item)


def _refuse_credential_urls(args: argparse.Namespace) -> None:
    """Refuse site URLs with userinfo before anything is logged, stored or requested.

    URL lists read from files are checked by their loaders, which name the row.
    """

    try:
        for name, (label, urls_in) in SITE_ARGUMENTS.items():
            value = getattr(args, name, None)
            items = value if isinstance(value, list) else [value]
            for number, item in enumerate((item for item in items if isinstance(item, str)), start=1):
                # ``--allowed-hosts`` is one comma-separated value: number its parts.
                parts = urls_in(item)
                if name == "allowed_hosts":
                    refuse_userinfo(parts, label)
                elif any(has_userinfo(part) for part in parts):
                    raise CredentialsInURLError(f"{label} number {number}")
        profile = Path(getattr(args, "site_profile", None) or "")
        if profile.is_file():
            try:
                loaded = json.loads(profile.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None  # the command reports an unreadable profile
            if isinstance(loaded, dict):
                hosts = loaded.get("nonproduction_hosts")
                named = [loaded.get("canonical_host"), *(hosts if isinstance(hosts, list) else [])]
                refuse_userinfo([str(item) for item in named], "--site-profile host")
                refuse_userinfo([url for url in _web_urls(loaded)], "--site-profile URL")
    except CredentialsInURLError as exc:
        if getattr(args, "resume", None):
            raise ValueError(f"{exc}. A run started with such a URL cannot be resumed; start a new run") from None
        raise


def main() -> None:
    argv = _normalize_argv(sys.argv[1:])
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command in {None, "crawl"} and not getattr(args, "command", None):
        args.command = "crawl"

    # Configure logging once, here in __main__ only (library code never calls
    # basicConfig so it can be used as a library without noise).
    if getattr(args, "verbose", False):
        level = logging.DEBUG
    elif getattr(args, "quiet", False):
        level = logging.WARNING
    else:
        level = logging.INFO
    install_cli_redaction()
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    register_run_secrets(args, os.environ)
    try:
        _refuse_credential_urls(args)
        sys.exit(asyncio.run(_dispatch(args)))
    except ValueError as exc:
        _err(f"Error: {exc}")
        sys.exit(EXIT_VALIDATION)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001 - the traceback must be scrubbed
        sys.stderr.write(redact_traceback(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
