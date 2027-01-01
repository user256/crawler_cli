# crawler_cli

`crawler_cli` is a reusable async crawler module extracted from `PostgreSQLCrawler` and narrowed into a smaller package for resumable bounded crawling, extraction using trafilatura, sitemap parsing, robots-aware fetch control, and asyncpg persistence.

## What This Is / What This Is Not

The phrase "adversarial crawler" is used for at least three different things,
and only one of them describes this project. It is worth being precise, because
the difference decides which features belong here and which are permanently out
of scope.

1. **An evasion crawler.** Rotates user agents and IP addresses in order to
   defeat bot management, solve or side-step challenges, and keep scraping a
   site against that site's stated rules. `crawler_cli` is not this.
2. **A security-testing or pentest scanner.** Actively probes an application
   for weaknesses by injecting payloads, forcing its way to hidden endpoints,
   or manipulating identifiers to reach another user's data. `crawler_cli` is
   not this either.
3. **An evidence crawler for technical SEO — which is what `crawler_cli`
   actually is.** It does not trust the CMS. It observes what a site really
   serves and compares independent sources of evidence against each other:
   HTML against HTTP headers, both against the sitemaps, one client against a
   second client, and the raw response against a rendered one. Where those
   sources disagree, it records the disagreement as a candidate for manual
   review rather than asserting a verdict. It honours `robots.txt` and
   crawl-delay by default, and it is meant to be run on sites the operator is
   authorised to fetch.

### This product is

- An authorised technical-SEO evidence crawler.
- A client that distrusts CMS claims and compares independent evidence sources.
- A passive and bounded exposure and configuration inventory tool.
- A safe differential measurement tool over exact operator-supplied inputs.
- A crawler that is expected to protect both the target site and its own
  execution host.

### This product is not

- A bot that changes identity or egress until a blocked request returns 200.
- A CAPTCHA solver or a WAF-specific bypass toolkit.
- A scanner that injects SQL, XSS, SSTI, command, path-traversal, or SSRF
  payloads.
- A forced-browsing, credential-stuffing, IDOR/BOLA mutation, or
  privilege-escalation tool.
- A system that treats a spoofed search-engine User-Agent as evidence of how
  the real search engine treats the site.

### Out of scope

The following are out of product scope under the current product decision. They
are never tickets and never documented as features:

- Rotating user agents or IP addresses *in order to*
  evade rate limits or bot management.
- WAF or CAPTCHA solving as a goal.
- Crawling in spite of `Disallow` as the happy path.
- Injection, XSS, IDOR, credential stuffing, or hidden-admin fuzzing.

### The dual-use flags, and how they are meant to be used

`--impersonate`, `--obscura-stealth`, `--custom-ua`, `--ignore-robots`, the
proxy flags, and challenge escalation all exist for authorised measurement: they
let an operator observe how a CDN or origin treats a browser-like client, and
compare that with how it treats a plain HTTP client. They are not a bypass kit.
A spoofed search-engine User-Agent tells you how the site responded to *your*
request carrying that string; it is not evidence of how that search engine
actually treats the site, and results derived from one must never be reported as
if it were.

Challenge escalation, including the work described in ticket 137, is bounded in
the same way. When an authorised crawl has already selected a proxy pool and a
fetch meets a challenge, escalation may make **one** alternate-egress attempt
using a different entry from that already-configured pool, so that a single
transient block does not silently truncate an authorised crawl. If the pool
cannot supply a different entry, the crawler logs that and proceeds. It is never
a loop that keeps trying identities until something returns 200, and the
existence of the escalation path is not a licence to add one.

### Language discipline

Documentation, reports, and commit messages in this repository use "observe",
"inventory", "compare", "candidate", and "manual review". They avoid "bypass",
"beat", "exploit", and "prove vulnerable" unless the evidence genuinely supports
the claim and the product boundary has been changed in a separately reviewed
decision.

## What It Does

- Fetch pages with:
  - `aiohttp`
  - `curl_cffi`
  - `playwright`
  - existing CDP-compatible browsers via Playwright, such as Obscura
- Crawl asynchronously with:
  - `asyncio`
  - `Semaphore`-based concurrency control
  - simple per-request rate limiting
  - bounded open crawl from one or more seed URLs
  - resumable PostgreSQL-backed frontier state
  - default robots.txt enforcement
- Extract:
  - HTML title, description, headings, lang, text, word count
  - canonical from HTML
  - `X-Canonical` from HTTP headers
  - robots directives from `<meta name="robots">`
  - `X-Robots-Tag` from HTTP headers
  - hreflang from `Link` headers
  - hreflang from HTML `<link rel="alternate">`
- Parse sitemaps:
  - `sitemap.xml`
  - sitemap indexes
  - `.gz` sitemap files
  - `sitemap.txt`
- Detect CMS platforms:
  - WordPress, Shopify, Drupal, Joomla, Squarespace, Wix
  - Pattern-based detection via headers, meta tags, and content
  - Configurable detection with confidence scoring
- Detect analytics, tag managers, marketing pixels & A/B-test platforms:
  - GTM, GA4, Universal Analytics, Meta Pixel, Adobe Launch/Analytics, Hotjar, Microsoft Clarity, and 20+ more
  - Identifier extraction (container IDs, measurement IDs) for audit reporting
  - Per-page hit list persisted to PostgreSQL for SQL-driven "missing tag" reports
  - `--analytics-detection` to enable; `--analytics-expected-id` to flag missing primary tags
  - **Known limitation**: JS-injected tags (e.g. GTM-loaded pixels) are only visible with the Playwright (`--js`) backend
- Persist normalized crawl data into PostgreSQL with `asyncpg`

## Install

Requires **Python 3.11+**. Supported platforms are POSIX-like (Linux/macOS);
Windows is best-effort. License: MIT (see `LICENSE`).

### Install matrix

| Extra | Command | Provides |
|---|---|---|
| *(base)* | `pip install -e .` | Core crawl/fetch/extract/persist stack |
| `playwright` | `pip install -e ".[playwright]"` | JS rendering via Playwright (then `playwright install chromium`) |
| `intent` | `pip install -e ".[intent]"` | Intent-signature extraction (`trafilatura`) |
| `embeddings-local` | `pip install -e ".[embeddings-local]"` | Local sentence-transformers embeddings (pulls torch) |
| `ann` | `pip install -e ".[ann]"` | Approximate NN pairing for intent-overlap (`hnswlib`) |
| `test` | `pip install -e ".[test]"` | pytest stack for the unit/integration suite |

Common combinations:

```bash
# Base (editable)
pip install -e .

# Playwright support
pip install -e ".[playwright]"
playwright install chromium

# Intent-overlap pipeline (signatures + local embeddings; add ann for --ann)
pip install -e ".[intent,embeddings-local]"
pip install -e ".[intent,embeddings-local,ann]"

# Tests
pip install -e ".[test]"

# Real browser smoke path used by CI
pip install -e ".[test,playwright]"
pytest -m "not playwright_smoke"
pytest --run-playwright-smoke -m playwright_smoke tests/test_playwright_smoke.py
```

There is **no** `[api]` extra. The HTTP API lives in the separate sibling
repository `crawler_api` (checkout alongside this repo and follow that project's
README). See [HTTP API](#http-api).

Release metadata, versioning, and publish steps: [RELEASING.md](./RELEASING.md).
Changelog: [CHANGELOG.md](./CHANGELOG.md).

## Sentinel Monitoring

`crawler_cli` exposes a small bridge for [Sentinel](https://selfhostedseo.com/)-style monitoring without running `CrawlEngine`, the CLI, or PostgreSQL persistence:

```python
from crawler_cli import extract_page, fetch_page

response = await fetch_page(
    "https://example.com/health",
    user_agent="SentinelBot/1.0",
    headers={"X-Monitor": "1"},
)
extracted = extract_page(response.text, response.headers, response.url)
```

This boundary is intentional:

- `fetch_page()` and `extract_page()` are the supported integration surface for the Sentinel worker
- `AsyncpgStore` and the resumable frontier are for standalone crawl jobs in this repo
- portal MariaDB state and scheduling remain authoritative in Sentinel, not in `crawler_cli`
- there is no `crawler-cli worker` subcommand in this package unless the architecture changes

For the Sentinel worker's crawler dependency, depend on the base package with `pip install -e ../../crawler_cli`. Add the `playwright` extra only if JS rendering is actually required.

## CLI Usage

The CLI supports multiple subcommands. The default command is `crawl` if you just pass a URL.

### 1. Crawl

```bash
# Basic crawl (plain open crawls default to 200 URLs)
crawler-cli crawl https://www.example.com

# Larger bounded crawl
crawler-cli crawl https://www.example.com --max-pages 500

# Multi-seed crawl across related hosts
crawler-cli https://www.example.com \
  --seed-url https://app.example.com \
  --max-pages 1000

# Explicit unlimited crawl (use with care: follows links and discovered sitemaps)
crawler-cli https://www.example.com --max-pages 0

# Crawl with Playwright (JS), 15 workers, and an archive.org audit
crawler-cli https://www.example.com \
  --max-workers 15 --concurrency 20 --js \
  --max-requests-per-context 50 \
  --memory-high-watermark 85 \
  --archive-org-check --custom-ua "...Googlebot..."

# Attach to an already-running Edge/Chrome launched with --remote-debugging-port
crawler-cli https://www.example.com --playwright-cdp-port 9222

# Crawl with Obscura (managed — starts/stops automatically)
crawler-cli https://www.example.com --obscura

# Crawl with Obscura exposed over CDP (unmanaged — connect to existing instance)
crawler-cli https://www.example.com \
  --obscura --obscura-unmanaged \
  --obscura-host 127.0.0.1 --obscura-port 9222

# Obscura with explicit stealth choice (stealth is on by default when managed)
crawler-cli https://www.example.com --obscura --no-obscura-stealth

# Crawl with analytics detection and expected-ID audit
# Note: when using --obscura with --analytics-detection you must explicitly
# choose --obscura-stealth or --no-obscura-stealth, because stealth blocks
trackers and can produce false "missing tag" findings.
crawler-cli https://www.example.com \
  --analytics-detection \
  --analytics-expected-id GTM-PROD123 \
  --analytics-expected-id G-PROD456 \
  --content-hashing \
  --js

# Skip storing raw HTML (structured fields + optional hashes only)
crawler-cli https://www.example.com --no-store-html --content-hashing

# Crawl with CSV ingestion and HTTP Auth. Use env/file inputs to avoid putting
# passwords in process arguments.
export CRAWLER_AUTH_PASSWORD='secret'
crawler-cli --csv-file urls.csv --auth-type basic --auth-username admin --auth-password-env CRAWLER_AUTH_PASSWORD
```

HTTP authentication supports Basic and Bearer credentials. Digest authentication
is not advertised because the crawler does not perform Digest challenge/nonce
negotiation and will not downgrade Digest credentials to Basic. Bearer tokens
take the same secret sources as passwords — `--auth-token-env VAR` /
`--auth-token-file PATH` keep the token out of process argv (provide only one
of the three token sources). Credentials apply to the configured site only:
they are stripped on cross-origin redirects and, with `AuthConfig.domain`
scoping, never sent to other hosts (proven in
`tests/contract/test_security_proofs.py`; the Playwright backend is excluded
until ticket 129).

Pre-issued static headers go through the same scoping. `--header 'Name: Value'`
(repeatable) and `--headers-file PATH` (a JSON object or `Name: Value` lines,
`#` comments allowed) send them only on requests to the primary seed host and
never to `robots.txt`; the values are registered with the secret scrubber. This
is how Shopify "Crawler access" Web Bot Auth works: the store owner issues a
`Signature`, `Signature-Input` and `Signature-Agent` set from Shopify admin,
valid for one domain and at most three months.

```bash
crawler-cli https://shop.example.com --headers-file ./shopify-webbotauth.headers
```

Page HTML is **gzip-compressed by default** in `pages.html_compressed`. Use `--no-html-compression` only for debugging. Legacy uncompressed rows can be migrated with `compact-html`.

#### Advanced crawl options

```bash
# Tune the per-host circuit breaker (or disable it). Also via env vars
# CRAWLER_CLI_CB_THRESHOLD / CRAWLER_CLI_CB_RECOVERY_SECONDS / CRAWLER_CLI_CB_ENABLED.
crawler-cli https://example.com --circuit-breaker-threshold 25 --circuit-breaker-recovery-seconds 60
crawler-cli https://example.com --no-circuit-breaker

# Opt-in adaptive rate control (ticket 261): a bounded pre-crawl TTFB probe
# (robots and the destination guard apply), then per-host slow-down on 429/503,
# Retry-After (capped) or rolling TTFB > 2.5x baseline. It only ever slows
# below the configured concurrency/rate; the run summary and saved artifact
# gain a `crawl_budget_pressure` block with throttling history.
crawler-cli https://example.com --adaptive-rate --adaptive-calibration-requests 5

# Route every backend through a proxy (HTTP or SOCKS); credentials may be
# embedded in the URL or passed separately.
crawler-cli https://example.com --proxy socks5://127.0.0.1:1080 --proxy-auth user:pass

# Inject session cookies to crawl behind a login wall. --cookies-file accepts a
# dev-tools/storageState JSON export or a Netscape cookies.txt.
crawler-cli https://example.com --cookie "session=abc; csrf=xyz"
crawler-cli https://example.com --cookies-file cookies.json

# Raise the per-response byte cap so very large sitemaps parse intact
# (default 25 MB). Some Magento/WooCommerce sitemaps exceed the old 5 MB cap
# and would otherwise be truncated mid-XML and skipped.
crawler-cli https://example.com --max-response-bytes 50000000

# A robots.txt `Sitemap:` may point to a CDN or another host. Cross-host
# sitemap documents and their page locs are rejected by default, so allow the
# known host explicitly (hostnames only; comma-separate more than one).
crawler-cli https://www.example.com --allowed-hosts sitemap-cdn.example.net

# Use --offsite only when intentionally allowing sitemap and page URLs from
# any host rather than maintaining an explicit allowlist.
crawler-cli https://www.example.com --offsite

# JS (Playwright) wait conditions for SPAs that hydrate asynchronously.
crawler-cli https://example.com --js --wait-for-selector "div.app-ready"
crawler-cli https://example.com --js --wait-for-network-idle 8

# Custom data extraction (CSS / XPath / regex) into content.custom_data (JSONB).
crawler-cli https://example.com --extraction-rules rules.json
```

#### Speculative static and render-time URL discovery

Google documents link discovery from both the initial HTML and the rendered
HTML after JavaScript execution. It also fetches referenced JavaScript
resources, but does not document arbitrary bundle string literals as equivalent
to crawlable `<a href>` links. `crawler_cli` therefore exposes this as a
Googlebot-inspired heuristic, not an exact Googlebot emulator:

```bash
# Inventory only: scan executable inline/linked JavaScript plus inline/linked
# CSS. Nothing found this way is crawled.
crawler-cli crawl https://example.com \
  --discover-js-urls --discover-css-urls --save-to crawl.jsonl

# Explicitly allow strict page-like candidates into an open-crawl frontier.
# API/action paths and static assets remain inventory-only.
crawler-cli crawl https://example.com \
  --follow-speculative-urls --max-pages 500

# Selectively render link-poor/script-heavy pages. Browser requests and
# hydrated-only anchors are evidence; add --follow-rendered-links if the
# hydrated anchor deltas should enter an open frontier.
crawler-cli crawl https://example.com \
  --render-discover --save-to render-evidence.jsonl

# Read persisted evidence for one PostgreSQL crawl run.
crawler-cli report js-url-candidates \
  --postgres-dsn "$CRAWLER_CLI_POSTGRES_DSN" --crawl-run-id RUN_ID
crawler-cli report css-url-candidates \
  --postgres-dsn "$CRAWLER_CLI_POSTGRES_DSN" --crawl-run-id RUN_ID
crawler-cli report render-url-candidates \
  --postgres-dsn "$CRAWLER_CLI_POSTGRES_DSN" --crawl-run-id RUN_ID
crawler-cli report render-attempts \
  --postgres-dsn "$CRAWLER_CLI_POSTGRES_DSN" --crawl-run-id RUN_ID
```

`--discover-js-urls` uses a bounded lexer plus a raw absolute-URL scan; it does
not execute code, evaluate concatenation, or expand dynamic templates. MIME
types, unresolved placeholders, regex sources, date/version/module shapes,
unsafe schemes, credentials, sensitive query keys, and malformed values are
rejected with aggregate reason counts. Relative strings resolve against the
document by default. `--js-relative-base document-and-asset` deliberately adds
the linked asset as a second base for higher recall and more likely phantom
paths.

`--discover-css-urls` scans `<style>`, linked stylesheets, and bounded
`@import` chains. `--discover-style-attributes` adds style attributes. CSS
references resolve against their stylesheet (inline CSS uses the document),
and known asset/API/action candidates remain inventory-only. Evidence lives in
the per-result `javascript_url_candidates` and `css_url_candidates` arrays and
their run-scoped PostgreSQL tables.

The independent bounds are `--max-js-files-per-page` (default 20; `0` means
inline only), `--max-js-bytes` (default 2,000,000 scanned bytes per linked
script), and `--max-js-candidates-per-page` (default 500). Linked scripts obey
robots.txt, crawl delay, rate limits, per-host concurrency, circuit breakers,
host scope, and the ordinary response cap. Under `--portal-url-policy`, linked
script fetching is disabled because that policy contract does not cover
subresources; linked CSS and auxiliary rendering are also disabled. Normal
HTML links always outrank speculative candidates, and
`--max-outstanding-speculative-per-host` defaults to 50 queued/pending
candidates per host; evidence is retained when admission is capped.

`--render-discover` reuses the existing Playwright render under `--js`.
Otherwise it selectively renders successful HTML pages with at most four raw
links and at least three scripts, under a default 20-page and concurrency-one
budget. It records the raw-versus-hydrated `<a href>` delta and bounded browser
request events (`issued`, `response`, `finished`, or `failed`). Network
observations are never replayed or put on the frontier—even if they are GETs.
`--follow-rendered-links` admits only hydrated anchor deltas. An observed
request proves browser traffic was attempted, not that it succeeded, is
indexable, or would be fetched by Googlebot.

Per-page timing (TTFB + total duration) is recorded automatically in `page_metadata`
for the aiohttp and Playwright backends. `extraction_rules.json` looks like:

```json
{
  "rules": [
    {"name": "price",   "type": "css",   "selector": ".price", "attr": "text"},
    {"name": "sku",     "type": "xpath", "selector": "//*[@id='sku']/text()"},
    {"name": "authors", "type": "css",   "selector": "a.author", "multiple": true},
    {"name": "phone",   "type": "regex", "pattern": "\\+?\\d[\\d ]{7,}\\d"}
  ]
}
```

### 2. Generate Embeddings

Generate vector embeddings for the crawled pages. Two providers:

```bash
# OpenAI (default, unchanged)
crawler-cli generate-embeddings --api-key sk-... --model text-embedding-3-small

# Local sentence-transformers — no API key, multilingual, free to re-run.
# Needs the [embeddings-local] extra. Embeds the intent signature (see below)
# and skips pages whose signature hasn't changed since the last run.
crawler-cli generate-embeddings --provider sentence-transformers --postgres-dsn ...
```

### 2b. Intent-overlap / de-canonicalisation analysis

Find pages competing for the same search intent (a common cause of
de-canonicalisation on large multilingual sites). The pipeline is
**crawl → signatures → embeddings → hreflang groups → analyse**, all backed by
the crawl's Postgres store (ported from the standalone `Intent_Overlap` tool,
which this supersedes):

```bash
# 1. Crawl (optionally compute signatures inline with --intent-signatures)
crawler-cli crawl https://example.com --postgres-dsn ... --intent-signatures

# 1b. Or backfill signatures over an existing crawl (trafilatura main text +
#     boilerplate stripping + a unified content hash so unchanged pages are skipped)
crawler-cli backfill-signatures --postgres-dsn ...

# 2. Embed the signatures locally (multilingual, no API key)
crawler-cli generate-embeddings --provider sentence-transformers --postgres-dsn ...

# 3. Build hreflang alternate groups + resolve URL variants (100% from the
#    crawler's own captured hreflang edges — no external import)
crawler-cli hreflang-groups --postgres-dsn ...

# 4. Analyse: pairwise cosine similarity with hreflang suppression, clustering,
#    de-canonicalisation risk, suggested canonicals, threshold calibration.
crawler-cli intent-overlap --postgres-dsn ... --out ./out
```

`intent-overlap` writes seven CSVs plus `run_manifest.json` to `--out`:
`pages.csv`, `overlap_pairs.csv`, `clusters.csv`, `hreflang_issues.csv`,
`url_variants.csv`, `amp_issues.csv`, `similarity_distribution.csv`.

**Machine-readable JSON (`--json-report`).** Pass `--json-report` to also write
`report_data.json` — a single envelope for interactive viewers (ticket 107) or
any other consumer. Projection uses UMAP when the optional `[viz]` extra is
installed (`pip install "crawler-cli[viz]"` → `umap-learn`); otherwise PCA via
numpy (already required for analysis). Both paths are deterministic given
`--projection-seed` (default `42`). Excluded pages appear without coords.
Above ~50k embedded pages, pairs below `--json-min-similarity` (default:
`--threshold`) are omitted from the JSON to keep file size manageable.

| Top-level key | Contents |
|---|---|
| `version` / `generated_at` | Schema version + UTC timestamp |
| `embedding_model` | Model id used for the vectors |
| `thresholds` | `threshold`, `dup_threshold`, `thin_signature_words` |
| `projection` | `{method, dims, seed}` — `umap`, `pca`, or `trivial`/`none` |
| `off_topic` | Bottom-percentile centroid-similarity cut (`percentile`, `threshold`) |
| `summary` | Same summary block as `run_manifest.json` |
| `pages[]` | url, cluster_id, coords, risk, excluded, url_class, variant_kind, word/signature length diagnostics (`word_count`, `main_text_words`, `main_text_chars`, `signature_words`, `signature_chars`), section, signal_confidence, max_similarity, nearest_url, suggested_canonical, centroid_similarity, off_topic |
| `pairs[]` | url_a/b, similarity, relation, pair_class, thin, sim_percentile |
| `clusters[]` | id, urls, size, suggested_canonical/action, relation/thin/time_sequenced flags, crawler-native `label` (shared path prefix + signature terms — no LLM) |

**Interactive HTML report (`render-report` / `--html-report`).** After a JSON
export exists, render a single self-contained offline HTML file (no CDN, opens
from `file://`):

```bash
crawler-cli render-report --data ./out/report_data.json -o ./out/report.html
# or chain both steps:
crawler-cli intent-overlap --postgres-dsn ... --out ./out --html-report
```

The page includes a canvas cluster map (hover / zoom / pan / pin), match-type
filter toggles (parent-child, sibling, same-/cross-section, time-sequenced,
thin, parameterised, AMP, excluded, off-topic), risk + cluster pickers, URL
search, and sortable pages/pairs/clusters tables. AMP and excluded pages are
hidden by default. Tested target: ~3–5k pages and ~2k pairs stay comfortable on
a laptop; larger runs still open but the map may drop below 60fps. Report HTML
and JSON contain client URLs — keep them in the run `--out` dir (untracked);
do not commit them.

**AMP / page-variant awareness.** AMP variants are classified structurally from
crawler-captured evidence and recorded as `variant_kind='amp'` on the URL
identity. A page is AMP when it is the target of a `<link rel="amphtml">` edge
(authoritative), or when it has an AMP URL shape (`/amp` path tail or `amp=1`
query) confirmed by a canonical pointing at the base page or by equality of the
crawler intent-signature hash with the crawled base. Mere existence of the base
URL is not enough. They are excluded from pairing with an `amp-variant` reason
ranked ahead of `canonicalised-elsewhere`, so an AMP page is reported as AMP
whether or not it declares a canonical (previously an AMP page missing a
canonical leaked into the analysis as duplicate noise). `amp_issues.csv` is the
AMP canonical-hygiene report — AMP pages missing a canonical to their base page,
or canonicalling somewhere else, with the paired base URL and the evidence that
confirmed the classification. The run summary and `run_manifest.json` count
`amp_variants` and `amp_missing_canonical`. Pass `crawl --skip-amp-variants` to
skip enqueuing AMP URL shapes at discovery time and save crawl budget (default
OFF — crawl-and-classify keeps hygiene reporting working).

**Threshold calibration.** `--threshold` (default `0.85`) flags "high intent
overlap"; `--dup-threshold` (default `0.92`) flags "duplicate —
decanonicalisation likely". These are cosine-similarity cut-offs on
**normalised** embeddings and are model-dependent — the defaults are tuned for
`paraphrase-multilingual-MiniLM-L12-v2`. Every run prints where your thresholds
fall on the site's own nearest-neighbour similarity distribution (e.g.
`threshold 0.85 ~ p68`), and `similarity_distribution.csv` lists per-language
percentiles (p50–p99.9) and pair counts at candidate thresholds 0.80–0.95. Use
those to calibrate: if `0.85` sits below ~p50 you will flag too much; pick a
threshold nearer the p90–p95 knee for a new model or corpus.

Useful flags: `--hreflang-mode {suppress,primary-only,off}` (default `suppress`
skips same-group pairs), `--no-lang-split` (compare across languages),
`--linkage {single,complete}`, `--fail-on {duplicate,overlap}` (non-zero exit
for CI — `duplicate` triggers on pages at duplicate risk, `overlap` on any
overlap pair), `--ann` (hnswlib approximate pairing above `--ann-min-pages`,
≥0.99 recall vs exact; needs the `[ann]` extra), and `--time-sequenced-section
PATH_PREFIX` (repeatable — see below).

**Time-sequenced sections (news/blog).** News and blog archives naturally
accumulate semantically-close pages on recurring topics — a monthly "here's
what changed in health & safety law" column, say. That's usually *correct*
editorially, not a decanonicalisation bug: the query deserves freshness (QDF),
so a new post covering last month's topic again is the right outcome, not
something to merge or canonicalise away. The default `duplicate —
decanonicalisation likely` label overstates this. Opt in per section with
repeatable `--time-sequenced-section /news` (path-prefix match on segment
boundaries, e.g. `/news` matches `/news/archived/foo` but not `/newsletter`);
this is explicit opt-in only — the tool does not auto-detect sections from URL
keywords, since only the operator knows their site's structure. Pairs where
**both** URLs fall under the same configured prefix get pair class
`time-sequenced` (see `overlap_pairs.csv`'s `pair_class` column) and the
softer risk label `topical overlap (time-sequenced) — review editorially;
consider hub or internal linking` instead of the duplicate/overlap label;
whole clusters confined to one time-sequenced section get a "suggest
hub/roundup page" `suggested_canonical` in `clusters.csv` instead of a
canonical pick. These pairs/pages are excluded from `--fail-on duplicate`
gating by default but are never silently dropped — `run_manifest.json` and
the summary line report `time_sequenced_pairs`/`time_sequenced_pages` as
their own count. Cross-section pairs (e.g. a news post vs. an evergreen
service page) are unaffected and keep full duplicate/overlap treatment, since
those often are real cannibalisation.

**Thin content vs true duplicates.** Pages whose *signature* text (title + h1
+ meta description + extracted body — the same string that gets embedded)
has fewer than `--thin-signature-words` words (default `88`) carry little
distinguishing content, even when the raw crawled page is long — nav/footer/
player chrome inflates `word_count` without adding anything unique. When a
page's only `>= --dup-threshold` pairings are with other thin pages, its risk
is downgraded from `duplicate — decanonicalisation likely` (which prescribes
canonical/merge) to `thin content — add distinguishing content`; a pair where
only one side is thin keeps the normal duplicate risk on both pages but is
flagged `thin: asymmetric` in `overlap_pairs.csv` so the asymmetry isn't
hidden. `pages.csv` exposes the thin-content diagnostic surface next to
`word_count`: `main_text_words`, `main_text_chars`, `signature_words`,
`signature_chars`, and `signal_confidence` (same fields the ticket-106
`report_data.json` `pages[]` schema must carry). `clusters.csv` gains a
`thin` column, and `--fail-on duplicate` excludes thin-only pairs from the
duplicate count by default (the run summary reports thin page/pair counts
separately, so nothing is hidden). The `88` default came from calibrating
against a real run (thompsons-scotland.co.uk): its `/videos` hub + category
pages all share an *identical* signature (`signature_words=77`,
`signature_chars=545`) and extracted main text (`main_text_words=52`,
`main_text_chars=360`) — title, h1, a generic meta description, and a
site-wide footer disclaimer, no real body text — and pair at cosine 1.0
purely on that boilerplate, despite 820–1042 raw `word_count` each. A naive
40–60 word guess would miss that entirely. Recalibrate per site by comparing
`word_count` against `signature_*` / `main_text_*`: a persistent gap (high
raw count, low diagnostic lengths) is the tell.

Periodic re-runs: `crawl --refresh-days 30` skips URLs fetched successfully
within the window, and `--ua "domain=User Agent"` sets a per-domain User-Agent
(matches subdomains) for portfolio crawls.

### 2c. Audit reports

`report` prints SEO audit reports straight from a stored crawl run — no GUI or
API needed:

```bash
# All flag-free reports as aligned tables on stdout
crawler-cli report --postgres-dsn ... --crawl-run-id crawl-20260716-a

# Specific reports, tuned
crawler-cli report slowest cwv --limit 20 --postgres-dsn ...
crawler-cli report hub-pages --min-outlinks 10 --postgres-dsn ...

# Analytics coverage: pages missing a vendor, or missing a specific ID
crawler-cli report missing-analytics --vendor ga4 --postgres-dsn ...
crawler-cli report missing-expected-id --expected-id G-XXXX --postgres-dsn ...

# JSON-LD values affected by Google's single HTML-unescape parsing behavior
crawler-cli report schema-compatibility --postgres-dsn ... --crawl-run-id crawl-20260716-a

# Machine-readable output
crawler-cli report --format json --out report.json --postgres-dsn ...
crawler-cli report --format csv --out ./reports/ --postgres-dsn ...   # one CSV per report
```

Available reports: `orphans` (snapshot pages with no inlink), `indexability`
(meta/header/overall indexability per URL), `redirect-chains`, `hub-pages`
(pages with `--min-outlinks`+ outlinks), `slowest` (TTFB/duration),
`cwv` (lab LCP/CLS/INP — needs a crawl with `--web-vitals`),
`analytics-inventory`, `missing-analytics`, `missing-expected-id`, and
`schema-compatibility`. The schema report separates possible residual
double-escape warnings from JSON made invalid by the single unescape pass; it
does not claim that either observation alone determines rich-result
eligibility.
Reports that depend on an optional collector (`missing-analytics`,
`missing-expected-id` and `analytics-inventory` on `--analytics-detection`,
`cwv` on `--web-vitals`, `near-duplicates` on `--content-hashing`) return a
single `{"status": "not_collected", "reason": ...}` row when the run did not
collect it, rather than flagging every page. `image-issues-summary` groups
`image-issues` by image and issue with a page count.
Passing no report names runs everything except `missing-expected-id`, which
joins the default set only when `--expected-id` is supplied. Like the other
snapshot readers, `report` requires `--crawl-run-id` when the database holds
multiple runs.

`technical-audit` writes a run-scoped evidence bundle: the 44-check contract
(each check with its status, coverage state, denominator and evidence rows),
the `question_inputs` the question runner reads, and the run context
(completion, stored-HTML counts, rate-limit and timing facts) that gates every
answer. Incomplete or unmeasured coverage is never reported as a clean zero:

```bash
crawler-cli technical-audit --postgres-dsn ... --crawl-run-id crawl-20260716-a \
  --out ./audit-evidence/technical-audit.json
```

The bundle answers the audit template's Questions tab through
`technical-audit-questions`. Evidence a stored crawl cannot hold (rendered
pages, active probes, supplied Search Console records) reaches the runner as an
observation bundle written by `technical-audit-observations`:

```bash
crawler-cli technical-audit-observations --postgres-dsn ... --crawl-run-id crawl-20260716-a \
  --html-signals --tls-probe --ai-governance --probe-accept-language \
  --render-comparison ./renders.json --out ./audit-evidence/observed.json
crawler-cli technical-audit-questions --audit ./audit-evidence/technical-audit.json \
  --site-profile ./site-profile.json --observations ./audit-evidence/observed.json \
  --out ./audit-evidence/answers.json
```

`--ai-governance` fetches each seed origin's robots.txt and /llms.txt through
the guarded engine; `--probe-accept-language` probes the seed and locale roots
with a fixed Accept-Language set and persists the session; `--tls-probe` reads
Strict-Transport-Security headers from the stored HTTPS responses. The live
probes honour robots.txt, destination pinning and the run's allowed hosts, and
never escalate a challenge to a browser. Every observation kind is listed in
[`docs/technical-audit-observations.md`](docs/technical-audit-observations.md)
and the question registry in
[`docs/technical-audit-questions.md`](docs/technical-audit-questions.md).
Known URLs from Search Console or backlink exports are joined by
`reconcile-sources` (below), not by the audit.

The command also builds the template-column `ticket_register` in the JSON.
It contains evidence-backed remediation tickets and only the explicitly mapped
Improvement tickets for material missing inputs. Publish a fresh copy of the
Sheets template with the same run:

```bash
crawler-cli technical-audit --postgres-dsn ... --crawl-run-id crawl-20260716-a \
  --search-evidence ./search-console-records.json \
  --inventory-interaction-evidence ./listing-interactions.json \
  --google-sheets-template 'https://docs.google.com/spreadsheets/d/.../edit' \
  --out ./audit-evidence/technical-audit.json
```

`--search-evidence` accepts dated CSV/JSON records with `url`, `source` and
`export_date`; optional fields cover index status, Google/user canonical,
clicks, impressions and `priority_url`. `--inventory-interaction-evidence`
accepts source URL, action and initial/post-interaction document-link counts.
The audit records a finding only when that completed action exposes additional
URLs. The copied workbook receives the exact `Tickets` columns plus Overview,
Audit Log and URL-level evidence tabs.

The workbook reports actual issues only. For `technical-audit`, Overview lists
the run metadata and only the checks that have affected rows or produced a
ticket, and an evidence tab is written only for a check with affected rows;
passing, unavailable and not-applicable checks without a ticket, and the
tested-but-clean rows of a passing check, stay in the JSON only. For
`technical-audit-questions`, the Questions tab holds only the answers that
produce a ticket (same columns and header), and a data tab is written only for
those answers; Healthy, Pending, No and Needs-validation-without-a-ticket
answers appear nowhere in the workbook. The `--out` JSON always keeps every
check and every answer.

The template ID, Tickets tab name, ticket columns, allowed Priority and
Ticket Classification values and protected tabs (`Config`) come from
[`src/crawler_cli/templates/google-sheets-template-contract.json`](src/crawler_cli/templates/google-sheets-template-contract.json);
pass `--google-sheets-contract` to use another, and omit
`--google-sheets-template` to copy the contract's template. Generated tickets
are checked against the contract before anything is copied. After copying, the
publisher finds the full Tickets header in the copy (B5 in the current
template) and writes rows beneath it; if the header is missing, partial or
reordered it stops before any write. With a `drive.file` OAuth token, where
Drive refuses to copy a template the app did not create, it creates a new
workbook and copies each tab with `sheets.copyTo`, then restores the tab names
so the dropdowns sourced from `Config` still resolve. Evidence tabs are
inserted after `Tickets` and before `Config`. The template validates only a
fixed block of ticket rows (6–26 in the current template), so after writing
n tickets the publisher reads each dropdown column's rule from the copy's
first data row and applies it to every populated row (6 through 5+n) with one
`setDataValidation` per column; rows below the last ticket and the template
itself are not changed, and the receipt lists the ranges. Old ticket values
are cleared with `updateCells` limited to `userEnteredValue`, because
`values.clear` also deleted the template's dropdowns on the cleared cells. After writing, the publisher
reads back the ticket rows (`Tickets!B6:I<n>`) and each evidence tab's used
range and stops with `PublishReceiptError` if anything differs from what was
sent (numbers read back as text and trimmed empty cells are not differences);
on success it prints a receipt with the sheet ID, ranges and row counts.

To check the template's Priority and Ticket Classification dropdowns against
the contract without publishing anything, run

    crawler-cli technical-audit-questions --check-template \
      [--google-sheets-template <url-or-id>] [--google-sheets-contract <json>] \
      [--google-sheets-credentials <service-account.json>]

It reads the data validation on the first 100 rows under the Tickets header,
resolves `ONE_OF_LIST` values or `ONE_OF_RANGE` sources (for example
`Config!A2:A5`), prints each column's values against the contract, and exits
with code 2 on any difference. It makes no writes and needs no `--audit` or
`--out`; authentication is the same as for publishing
(`GOOGLE_DOCS_OAUTH_TOKEN_FILE` or `--google-sheets-credentials`).

#### Discovery source reconciliation

`reconcile-sources` joins one run's internal link graph with XML sitemaps, a
Search Console URL export and a backlink URL export, and puts every in-scope
URL in exactly one segment: `graph_and_sitemap`, `sitemap_orphan`,
`unmapped_in_sitemap`, `backlink_dead_end`, `gsc_unlinked`, plus the remainders
`linked_not_in_sitemap_other` and `crawled_unlinked_no_source`. No network
request is made unless `--fetch-current-sitemaps` is given.

```bash
crawler-cli reconcile-sources --postgres-dsn ... --crawl-run-id crawl-20260716-a \
  --sitemap-file ./sitemap.xml --gsc-export ./gsc-pages.csv \
  --backlinks-export ./backlinks.csv \
  --out ./reconciliation.json --csv-out ./reconciliation.csv
```

Exports are UTF-8 CSVs with a URL column (matched ignoring case, e.g. `URL`,
`Top pages`, `Target URL`; override with `--gsc-column` / `--backlinks-column`)
or one URL per line. URLs the crawl found through sitemaps (`url_sources`) also
count as sitemap members; disable with `--no-crawl-sitemap-provenance`. URLs on
hosts the run did not crawl are listed under `out_of_scope` and not joined. The
`coverage` block states whether the crawl fetched everything it discovered: when
it did not, unlinked rows mean "no inlinks from crawled pages", not confirmed
orphans.

### Run snapshots and retention

Each fetch is retained as an immutable page snapshot for its crawl run. The
normalised `pages`/`content` tables remain a convenient latest-state view, but
historical reporting and enrichment read snapshot values. When a database has
multiple runs, these commands require `--crawl-run-id`; they refuse to guess:

```bash
crawler-cli backfill-signatures --postgres-dsn ... --crawl-run-id crawl-20260716-a
crawler-cli generate-embeddings --postgres-dsn ... --crawl-run-id crawl-20260716-a
crawler-cli hreflang-groups --postgres-dsn ... --crawl-run-id crawl-20260716-a
crawler-cli intent-overlap --postgres-dsn ... --crawl-run-id crawl-20260716-a --out ./out
```

Snapshots retain HTML, metadata, extracted content/hashes, indexability,
canonical/hreflang/robots/schema/link/analytics facts, and run-specific
signatures, embeddings, and identity resolution. They consume more storage
than the current-state projection; use `compact-crawl --crawl-run-id RUN_ID`
to purge HTML for one retained run after its downstream analysis is complete.
Deleting a crawl truncates all runs and snapshots together.

### 3. Compare Crawls

Run a deep comparison between two saved crawl JSON files to identify missing URLs, title changes, schema regressions, and link drift:

```bash
crawler-cli compare baseline.json candidate.json --compare-links --persist
```

Either side may instead be pulled from a stored PostgreSQL crawl (one DB per site) rather than a JSON artifact. Keep DSNs in the environment — a DSN passed on the command line lands in shell history and the process list:

```bash
export CRAWLER_CLI_BASELINE_POSTGRES_DSN=postgresql://…/dev_site
export CRAWLER_CLI_CANDIDATE_POSTGRES_DSN=postgresql://…/prod_site

crawler-cli compare --baseline-run crawl-a --candidate-run crawl-b
```

Each side resolves its DSN in precedence order — `--<side>-store DSN` > `--<side>-store-env VAR` > the well-known variable:

| Side | Env var (also accepts the `PostgreSQLCrawler_` prefix) | Point at any var | Inline override |
| --- | --- | --- | --- |
| baseline | `CRAWLER_CLI_BASELINE_POSTGRES_DSN` | `--baseline-store-env VAR` | `--baseline-store DSN` |
| candidate | `CRAWLER_CLI_CANDIDATE_POSTGRES_DSN` | `--candidate-store-env VAR` | `--candidate-store DSN` |
| source (`compare-urls`) | `CRAWLER_CLI_SOURCE_POSTGRES_DSN` | `--source-store-env VAR` | `--source-store DSN` |
| target (`compare-urls`) | `CRAWLER_CLI_TARGET_POSTGRES_DSN` | `--target-store-env VAR` | `--target-store DSN` |

`--<side>-store-env` errors if the named variable is unset or empty, so a typo fails fast instead of silently falling back to a JSON artifact.

#### Near-site compare (dev vs prod)

Comparing two crawls of *the same site on different hosts* — `dev.domain.com` vs `domain.com`, or a local build vs production — otherwise drowns real content changes in host-derived noise (canonical points at the dev host, every internal link differs, a staging banner breaks every content hash). Supply ordered literal `--replace FROM=TO` substitutions (applied to page text before re-hashing, and to canonical/link/path URLs before diffing) so only material changes survive. `--simhash-threshold N` (default 4) classifies each page via Hamming distance on its simhash fingerprint as `identical` / `near` / `changed`:

```bash
crawler-cli crawl https://dev.domain.com --content-hashing --save-to dev.json
crawler-cli crawl https://domain.com     --content-hashing --save-to prod.json

crawler-cli compare dev.json prod.json --compare-links \
    --replace 'dev.domain.com=domain.com' \
    --replace 'https://dev.=https://' \
    --simhash-threshold 4 \
    --output near-site-diff.json
```

Every comparison row carries a `content_verdict` (`identical|near|changed|missing`) and `simhash_distance`; with the right `--replace` list the host-only pages report `identical`, banner-only pages report `near`, and canonical/link noise disappears.

#### Mapped compare / redirect validation (`compare-urls`)

Validate a site migration from a `source_url,target_url` mapping CSV: for each pair, `compare-urls` verdicts whether the source actually redirects to its mapped target and diffs the two pages' content. Page data for each side is resolved in order — saved JSON artifact → PostgreSQL store → live fetch (`--fetch-missing`, a single batched crawl per side through the real engine, so robots/throttle/backend all apply). `--fail-on` returns a non-zero exit code for CI gating.

```bash
# mapping.csv:  source_url,target_url,note
export CRAWLER_CLI_TARGET_POSTGRES_DSN=postgresql://…/prod_site

crawler-cli compare-urls --pairs mapping.csv \
    --target-run crawl-b \
    --fetch-missing \
    --output migration-report.csv \
    --fail-on redirect_mismatch
```

Each row reports both statuses, the redirect verdict (`redirect_ok`, `redirect_wrong_target`, `redirect_temporary`, `redirect_chain`, `no_redirect`, `error_status`, `not_crawled`) and captured hop chain, `sha256_equal` / `simhash_distance` / `content_verdict`, and per-field deltas (title/h1/meta/word_count). It also carries per-side final URL, HTML/X canonical declarations and self-canonical state, meta/X-Robots directives, the crawler's robots.txt allowance, and an evidence state. `target_migration_verdict` independently surfaces `target_noindex`, `target_cross_canonical`, `target_robots_disallowed`, missing/unknown evidence and a fully evidenced healthy target, so a correct redirect is never treated as a proof that its destination can index. `--fail-on` accepts `redirect_mismatch`, `content_changed`, or `any` and exits **3** (findings) when tripped — distinct from `2` (usage error). Replacements are literal strings applied in order (no regex in v1).

JSON outputs are wrapped in a versioned envelope (`{"schema_version": "crawler-cli/compare-urls/1", "rows": [...]}`; `compare` uses `crawler-cli/compare/1`, saved crawl artifacts carry `crawler-cli/crawl-artifact/10`). The exact shapes are frozen by the golden files in `tests/contract/` and documented in `docs/portal-integration-contract.md`.
JSON outputs are wrapped in a versioned envelope (`{"schema_version": "crawler-cli/compare-urls/1", "rows": [...]}`; `compare` uses `crawler-cli/compare/1`, saved crawl artifacts carry `crawler-cli/crawl-artifact/8`). The exact shapes are frozen by the golden files in `tests/contract/` and documented in `docs/portal-integration-contract.md`.

### 4. Storage lifecycle

```bash
# Gzip legacy uncompressed HTML already in the database
crawler-cli compact-html --postgres-dsn ... --dry-run
crawler-cli compact-html --postgres-dsn ... --confirm crawler_db_example

# Wipe a crawl (truncate tables in place, or drop the whole database)
crawler-cli delete-crawl --postgres-dsn ... --dry-run
crawler-cli delete-crawl --postgres-dsn ... --confirm crawler_db_example
crawler-cli delete-crawl --postgres-dsn ... --mode drop-database --confirm crawler_db_example

# Drop one retained run's HTML while retaining its snapshot facts and hashes
crawler-cli compact-crawl --postgres-dsn ... --crawl-run-id crawl-20260716-a --confirm crawler_db_example
```

Run `generate-embeddings` **before** `compact-crawl` if you need vectors — compact removes HTML required for embedding generation.

### 5. Generate a Sitemap

Generate a clean `sitemap.xml` from a completed crawl (indexable, self-canonical, 200-OK URLs). Splits into a sitemap index above 50,000 URLs:

```bash
crawler-cli generate-sitemap --postgres-dsn ... --crawl-run-id crawl-20260716-a -o sitemap.xml --base-url https://example.com
```

Connection to PostgreSQL can be configured via environment variables (`CRAWLER_CLI_POSTGRES_*` or `PostgreSQLCrawler_POSTGRES_*`) or CLI flags (`--postgres-dsn`, `--postgres-host`, etc.). CLI flags override env vars.

## HTTP API

The HTTP API is a **separate project**, `crawler_api`, which depends on `crawler_cli` and
wraps its engine in a Dockerized, token-authenticated FastAPI service. It lives in its own
repository (sibling `crawler_api/` checkout next to this one) and is **not** part of this
package — there is no `pip install '.[api]'` extra here. See that repo's README and tickets
for API endpoints, auth, and deployment.

## Package Layout

```text
src/crawler_cli/
  __init__.py          # public library surface
  __main__.py          # CLI entry (crawler-cli)
  config.py / engine.py / backends.py / models.py
  extract.py / schema.py / custom_extract.py / hashing.py
  robots.py / sitemap.py / sitemap_generate.py
  persistence.py / serialization.py / compression.py
  monitoring.py / archive.py / probes.py / variants.py
  compare_renders.py / comparison.py / reports.py
  embeddings.py / intent_signature.py / intent_overlap.py
  hreflang_groups.py / amp.py / challenge.py
  obscura_install.py / auth.py / cookies.py / csv_urls.py
  circuit_breaker.py / proxy_pool.py / exit_codes.py
  redaction.py / security_evidence.py / security_persistence.py
  detection/
    cms.py
    analytics.py
tests/                 # shipped in the sdist for install verification
```

## Security Evidence And Redaction

Security-adjacent reports share one versioned finding schema
(`crawler-cli/security-finding/1`) and one redaction policy. Detectors emit
structured facts, a policy turns them into findings, and a single serializer
applies redaction, evidence budgets and CSV formula-injection hygiene to every
output format. Sensitive headers, cookies, query values, proxy credentials and
database DSNs are removed from artifacts, logs, exception messages and
tracebacks; raw sensitive evidence is off by default and needs separate
explicit file and database choices.

Read `docs/security-evidence-contract.md` before building a report on top of
it — in particular the section on what remains sensitive even after automated
redaction.

## Default Behavior

- `robots.txt` is checked and honored by default (5xx/network unreachable → session disallow per RFC 9309; 4xx → allow-all)
- host `Crawl-delay` is honored when present unless you disable it
- plain `crawler-cli <url>` open crawls are bounded by default at `200` URLs
- unlimited open crawling requires an explicit `--max-pages 0`
- open crawl is expected to use PostgreSQL-backed frontier state so it can resume
- this package is expected to be used by other scripts for:
  - crawling a fixed list of URLs
  - resumable bounded open crawl from a seed set
  - saving crawl output and returning structured results

### Incomplete persistence and resume

Open-crawl JSON/JSONL summaries expose `persist_error_count` and
`frontier_mark_done_error_count`. Either condition records the crawl run as
`complete_with_errors` rather than `complete`; URLs in
`frontier_mark_done_failed_urls` were persisted but remain pending because
frontier bookkeeping failed. Re-run that explicit run with `--resume RUN_ID`
to reset pending URLs and finish the frontier. Mark-done failures return exit
code 1 even with `--allow-persist-failures`, so automation cannot mistake an
incomplete frontier for a completed crawl.

To bypass robots explicitly:

```python
config = CrawlConfig(respect_robots_txt=False)
```

### Authorisation and scope manifest

Ordinary aiohttp crawls deny loopback, private, link-local, metadata, and other
non-public destination addresses by default. Use `--destination-guard off`
only in a trusted environment. To crawl an owned private or local service,
the scope manifest must set `allow_private_network: true` and the invocation
must also pass `--allow-private-network`. Prefer a narrow repeatable exception,
for example `--allow-network-cidr 127.0.0.0/8`; omitting CIDRs permits all
RFC1918 and IPv6 ULA ranges but still does not permit metadata/link-local
addresses.

Ordinary public technical-SEO crawling does not require a manifest.
For work where the declared scope needs to be recorded and enforced, pass
`--scope-manifest PATH` with a `crawler-cli/scope-manifest/1` JSON document:

```json
{
  "schema_version": "crawler-cli/scope-manifest/1",
  "authorization_reference": "CHANGE-1234",
  "operator": "team-or-service-name",
  "valid_from": "2026-08-21T09:00:00Z",
  "valid_until": "2026-08-21T17:00:00Z",
  "allowed_origins": ["https://www.example.com:443"],
  "allowed_path_prefixes": ["/"],
  "excluded_path_prefixes": ["/customer/export"],
  "allowed_methods": ["GET", "HEAD"],
  "allow_private_network": false,
  "allow_ignore_robots": false,
  "notes": "Authorised pre-release exposure review"
}
```

- Origins are exact `scheme://host:port` entries. A parent domain does not
  authorise a subdomain, and version 1 has no wildcards.
- The UTC validity window is mandatory and is checked before any DNS or HTTP
  activity, so an expired or not-yet-valid manifest stops the run at startup.
- One compiled predicate governs every URL class: seeds, discovered anchors,
  hreflang targets, sitemap documents, sitemap locs, robots.txt, redirect hops,
  and generated probes. A refusal is reported as
  `scope_manifest_denied:<reason>`, never as an HTTP failure, because no request
  was made.
- `--allowed-hosts`, `--offsite`, `--path-restriction`, and `--path-exclude` may
  narrow the manifest; an option that would widen it fails at startup.
- `--ignore-robots` needs both `allow_ignore_robots` in the manifest and the
  explicit `--confirm-ignore-robots` flag. The default remains to honour robots
  and crawl-delay.
- Runs record a secret-free scope snapshot and its SHA-256 digest. A changed
  digest blocks `--resume` and is not waivable by `--allow-run-config-mismatch`.

**The manifest records the operator's own attestation of authorisation. It is
not proof of legal permission, it does not verify ownership of the target, and
it does not replace whatever approval your organisation requires.**

## Basic Crawl Example

```python
import asyncio

from crawler_cli import CrawlConfig, CrawlEngine


async def main() -> None:
    config = CrawlConfig(
        backend="aiohttp",
        max_concurrency=5,
        rate_limit_per_second=2.0,
        user_agent="canonicalbot/0.1",
    )
    engine = CrawlEngine(config)

    result = await engine.crawl("https://example.com")

    print(result.status)
    print(result.final_url)
    print(result.extracted.title if result.extracted else None)
    print(result.extracted.canonical if result.extracted else None)


asyncio.run(main())
```

## Crawl A Defined List

```python
import asyncio

from crawler_cli import AsyncpgStore, CrawlConfig, CrawlEngine


async def main() -> None:
    store = AsyncpgStore("postgresql://crawler_user:secret@localhost:5432/crawler_db")
    await store.initialize()

    engine = CrawlEngine(
        CrawlConfig(
            backend="curl_cffi",
            max_concurrency=10,
            rate_limit_per_second=5.0,
        ),
        store=store,
    )

    job = await engine.crawl_list(
        [
            "https://example.com",
            "https://example.com/about",
            "https://example.com/contact",
        ],
        save_to="output/list-crawl.json",
    )

    for result in job.results:
        print(result.requested_url, result.status)

    await store.close()


asyncio.run(main())
```

## Use Playwright

Use this for pages that need JS rendering.

```python
from crawler_cli import CrawlConfig, CrawlEngine

config = CrawlConfig(
    backend="playwright",
    timeout_seconds=45,
    max_concurrency=2,
    max_requests_per_context=50,
    playwright_network_idle_timeout_seconds=5.0,
    memory_high_watermark_percent=85.0,
    rate_limit_per_second=1.0,
)
engine = CrawlEngine(config)
```

For long JS-enabled crawls, `max_requests_per_context` recycles Playwright contexts before they bloat, and the engine will temporarily reduce batch concurrency if system memory usage crosses `memory_high_watermark_percent`.

### Drive Real Chrome or Edge Profiles

For sites that only behave correctly in a real signed-in browser profile, launch
Playwright against Chrome/Edge directly instead of the bundled Chromium:

```bash
crawler-cli https://example.com \
  --playwright-channel msedge \
  --playwright-user-data-dir "$HOME/.config/microsoft-edge" \
  --playwright-profile-directory "Default"
```

You can also point at an explicit browser binary with
`--playwright-executable-path /path/to/chrome`. When a real user-data dir is
used, `crawler_cli` defaults that Playwright launch to headed mode so the
profile behaves like a normal browser session. If the profile is already open in
another Chrome/Edge process, Chromium may refuse to start because the profile is
locked.

### Attach To Existing Edge Or Chrome

If you already launched a real browser yourself with remote debugging enabled,
`crawler_cli` can attach to it over CDP instead of launching another browser.

```bash
microsoft-edge --remote-debugging-port=9222

crawler-cli https://example.com --playwright-cdp-port 9222
```

Equivalent explicit form:

```bash
crawler-cli https://example.com \
  --playwright-cdp-endpoint http://127.0.0.1:9222
```

An attached browser's session is shared, not copied. crawler_cli opens each
page as a new tab in the browser's existing default context, so the crawl sends
that browser's cookies, including a Cloudflare `cf_clearance` you earned by
passing a challenge by hand, and keeps its real User-Agent. Your own tabs stay
open when the crawl disconnects. To crawl a Cloudflare-protected site this way:

```bash
# Chrome 136+ refuses remote debugging on the default profile, so use a
# dedicated --user-data-dir (it persists between runs).
chromium --remote-debugging-port=9222 --user-data-dir="$HOME/.cache/crawl-chrome"
# pass the challenge manually in that window, then, from the same egress IP:
crawler-cli --csv-file urls.csv --playwright-cdp-port 9222 \
  --max-workers 1 --rate-limit 0.2
```

Don't pass `--user-agent`, `--impersonate` or a per-domain UA map in this mode:
clearance is bound to the UA (and IP) that solved the challenge.

Use `--playwright-cdp-host` if the debugging browser is bound somewhere other
than `127.0.0.1`. CDP attach flags are mutually exclusive with `--obscura` and
with the local Playwright launch/profile flags (`--playwright-channel`,
`--playwright-executable-path`, `--playwright-user-data-dir`,
`--playwright-profile-directory`).

## Obscura Browser Backend

`crawler_cli` can use [Obscura](https://github.com/user256/obscura) as its JS rendering backend. Obscura runs as a stealth CDP server that is harder for anti-bot systems to detect.

### Installing the Obscura binary

Obscura is a **native binary**, not a Python dependency, so it can't ship inside the
`crawler_cli` wheel. The easiest way to get it (Playwright-style):

```bash
crawler-cli install-obscura
```

This downloads the prebuilt Obscura release for your OS/architecture from GitHub,
verifies its pinned SHA-256 digest, safely unpacks `obscura` + `obscura-worker`
into `~/.local/share/crawler_cli/obscura/`, and swaps it into place only after the
staged binaries validate. `--obscura` then finds it automatically — no
`--obscura-binary` needed. Pin a supported version with `--obscura-version vX.Y.Z`
or re-fetch with `--force`; unpinned versions fail closed until their release
digests are added to `crawler_cli`.

**Binary resolution order** (first hit wins), so any of these work:

1. `--obscura-binary <path>` (explicit override)
2. `OBSCURA_BINARY` environment variable
3. the `install-obscura` install dir (above)
4. `obscura` on `PATH`
5. a sibling source checkout at `../obscura/target/release/obscura`

If none resolve, `--obscura` fails with a clear "binary not found" error.

**Building from source instead** (Rust toolchain required) — useful for development or
unsupported platforms:

```bash
cd ../obscura            # sibling checkout of github.com/h4ckf0r0day/obscura
cargo build --release    # produces target/release/{obscura,obscura-worker}
ln -sf "$PWD/target/release/obscura"        ~/.local/bin/obscura
ln -sf "$PWD/target/release/obscura-worker" ~/.local/bin/obscura-worker   # needed for multi-worker serve / scrape
```

The Obscura `serve` subcommand must accept `--port`, `--workers`, `--stealth`, and
`--proxy`, and `fetch` must support `--dump`/`--eval`/`--stealth`, which current releases do.

### Managed mode (default)

Pass `--obscura` and `crawler_cli` will start `obscura serve` automatically, connect over CDP, and terminate the process when the crawl finishes:

```bash
crawler-cli https://www.example.com --obscura
```

Stealth is **enabled by default** in managed mode unless you explicitly disable it.

### Unmanaged mode

If you already have `obscura serve` running, pass `--obscura-unmanaged`:

```bash
crawler-cli https://www.example.com --obscura --obscura-unmanaged
```

In unmanaged mode, `crawler_cli` can only report the stealth state if you explicitly supplied `--obscura-stealth` or `--no-obscura-stealth`. Otherwise the connected server is treated as `stealth: unknown` in logs and saved crawl JSON.

### One-shot fetch mode (`--obscura-fetch`)

By default `--obscura` drives a **persistent CDP browser** (`connect_over_cdp` +
`page.goto`). In some sandboxed/headless environments that long-lived CDP session
can hang on connect or navigation. `--obscura-fetch` is a more robust alternative:
each request shells out to the one-shot `obscura fetch` subprocess, which renders
the page in a stealth browser and returns the HTML. No `obscura serve` process or
port is involved.

```bash
# Each page is a separate `obscura fetch` — no persistent CDP, no port.
crawler-cli https://www.example.com --obscura --obscura-fetch
```

Trade-offs:

- **More robust**: no persistent CDP session to hang; a stuck fetch is bounded by
  `--timeout` and killed without wedging the crawl.
- **Safe concurrency**: each fetch is its own process, so `--max-workers` /
  `--per-host-concurrency` > 1 work without the shared-V8-isolate corruption that
  affects concurrent `page.content()` over a single `obscura serve`.
- **Slower per page**: pays a process-spawn per request.
- Sitemaps and other XML/feed/`.txt` URLs are fetched with `obscura fetch --dump
  original` (raw HTTP body); HTML pages use `--eval` to return the rendered DOM and
  final (post-redirect) URL together. HTTP status is reported as `200` on success
  and `0` on fetch failure (Obscura does not surface the raw status code here).

### Stealth policy

| Situation | Effective stealth |
|---|---|
| `--obscura` alone | `enabled` |
| `--obscura --obscura-stealth` | `enabled` (explicit) |
| `--obscura --no-obscura-stealth` | `disabled` (explicit) |
| `--obscura --obscura-unmanaged` | `unknown` unless you also choose an explicit stealth flag |
| `--obscura --analytics-detection` | **Error** — requires explicit `--obscura-stealth` or `--no-obscura-stealth` |

Passing both `--obscura-stealth` and `--no-obscura-stealth` is an error.

Stealth blocks trackers and fingerprinting scripts. That is desirable for resilient crawling, but it can **invalidate analytics audits** because tags may be blocked before they fire. For measurement-focused runs, use `--no-obscura-stealth` or plain `--js` Playwright/Chromium instead.

## Extracted Data Shape

Each crawl returns a `CrawlResult` dataclass. The main fields are:

- `requested_url`
- `final_url`
- `status`
- `headers`
- `content_type`
- `fetch_backend`
- `raw_html`
- `extracted`

`extracted` contains:

- `title`
- `meta_description`
- `meta_robots`
- `x_robots_tag`
- `canonical`
- `x_canonical`
- `hreflang_links`
- `html_lang`
- `headings`
- `text`
- `word_count`
- `metadata`

## Sitemap Example

```python
from crawler_cli import SitemapParser, discover_sitemap_paths

paths = discover_sitemap_paths("https://example.com")
print(paths)

parser = SitemapParser()
document = parser.parse(
    "https://example.com/sitemap.txt",
    b"https://example.com/\nhttps://example.com/about\n",
    "text/plain",
)

print(document.kind)
print([item.loc for item in document.urls])
```

## PostgreSQL Persistence Example

```python
import asyncio

from crawler_cli import AsyncpgStore, CrawlConfig, CrawlEngine


async def main() -> None:
    store = AsyncpgStore("postgresql://crawler_user:secret@localhost:5432/crawler_db")
    await store.initialize()

    engine = CrawlEngine(
        CrawlConfig(backend="aiohttp"),
        store=store,
    )

    await engine.crawl("https://example.com")
    await store.close()


asyncio.run(main())
```

The store initializes and writes the main normalized tables used by the extracted module:

- `urls`
- `pages`
- `content`
- `robots_directives`
- `canonical_urls`
- `hreflang_http_header`
- `hreflang_html_head`
- `hreflang_sitemap`
- `page_metadata`
- `indexability`
- `frontier`
- `crawl_metadata`

## Open Crawl With Upper Limit

```python
import asyncio

from crawler_cli import AsyncpgStore, CrawlConfig, CrawlEngine


async def main() -> None:
    store = AsyncpgStore("postgresql://crawler_user:secret@localhost:5432/crawler_db")
    await store.initialize()

    engine = CrawlEngine(
        CrawlConfig(
            backend="aiohttp",
            max_concurrency=5,
            default_open_crawl_limit=200,
            same_host_only=True,
        ),
        store=store,
    )

    job = await engine.crawl_open(
        ["https://example.com/"],
        max_urls=200,
        save_to="output/open-crawl.json",
    )

    print(job.crawled_count)
    print(job.blocked_count)

    await store.close()


asyncio.run(main())
```

## URL Variant Probes

Test canonicalisation of trailing-slash, suffix, and case variants:

```python
from crawler_cli import generate_variants, probe_variant

variants = generate_variants("https://example.com/about")
for v in variants:
    result = await probe_variant(engine, "https://example.com/about", v)
    print(v.kind, result.verdict)
```

## Render Parity (JS vs No-JS)

For an analyst-facing raw-versus-rendered audit, use one Playwright navigation:
the baseline is the main-document response that browser received and the other
side is its hydrated DOM. This avoids treating a separate HTTP request's cache,
experiment, cookie, or timing variation as a JavaScript difference.

```bash
# One URL; JSON/CSV and a self-contained, redacted HTML summary are optional.
crawler-cli compare-renders https://example.com/product/widget \
  --wait-for-selector "main" \
  --output render-parity.json \
  --html-report render-parity.html

# A bounded exact URL set. --max-pages defaults to 20 and browser concurrency
# is deliberately capped at 2.
crawler-cli compare-renders https://example.com/ \
  --seed-url https://example.com/products/ \
  --csv-file representative-pages.csv \
  --max-pages 20 --render-concurrency 1

# Recheck a deterministic, bounded live sample from one stored crawl run.
# Stored HTML selects candidates only; it is never compared with a current DOM.
crawler-cli compare-renders --crawl-run-id crawl-20260825T120000Z-example \
  --max-pages 20 --persist --postgres-dsn "$CRAWLER_CLI_POSTGRES_DSN"
```

The output separates complete, partial, and inconclusive comparisons. It
reports indexing directives, canonical, title, description, hreflang, language,
H1, structured data, main-content and internal-link differences independently;
a partial browser settle is never presented as an equivalent page. A rendered
DOM difference is crawler evidence, not proof of Googlebot behavior—use Search
Console URL Inspection, Rich Results Test, or verified Googlebot logs for that
specific conclusion.

`--csv-file` accepts an optional `template` column (rename it with
`--csv-template-column`) holding operator template labels. A labelled URL keeps
that label as its stratum; every other URL falls back to a computed *path
stratum* from host, HTML language, path section, and depth. Computed strata are
never presented as inferred templates. JSON, CSV, and the HTML report all carry
the per-URL `stratum` and `stratum_source`, and the HTML report adds a sample
provenance block, a per-stratum coverage table, and a stratum filter.

`--crawl-run-id` selects only successful snapshots that retained decoded HTML,
then distributes the cap deterministically across host, HTML language, path
section, and URL depth strata. The output records the source run's status (so
an interrupted source is never presented as complete), every selected URL, and
stratum coverage. `--persist` stores the redacted, bounded signal evidence and
typed findings in a separate comparison session linked to that source run; it
does not duplicate either HTML document.

The older library helper remains available when deliberately comparing two
independent clients. Its result is labelled `independent_http`, because it is
not the same-navigation evidence used by the CLI command.

```python
from crawler_cli import compare_renders, CrawlConfig

result = await compare_renders(
    "https://example.com/",
    nojs_config=CrawlConfig(backend="aiohttp"),
    js_config=CrawlConfig(backend="playwright"),
)
print(result.verdict)  # ok, nav_js_injected, content_js_only, meta_drift
```

## Soft-404 Detection

```python
from crawler_cli import soft_404_fingerprint

fp = await soft_404_fingerprint(engine, "https://example.com")
print(fp.status, fp.simhash)
```

## Robots.txt Introspection

```python
from crawler_cli import RobotsPolicyCache, CrawlConfig

cache = RobotsPolicyCache(CrawlConfig())
decision = await cache.check("https://example.com/wp-admin/")
print(decision.allowed, decision.matched_rule, decision.matched_user_agent)
```

## Archive.org Audit

```python
from crawler_cli import audit_archive_urls, CrawlConfig

result = await audit_archive_urls("example.com", store, CrawlConfig())
print(len(result.missing_urls), len(result.legacy_issues))
```

## Run Tests

```bash
python -m pytest -q
```

### Static anchor inventory in saved crawl artifacts

Crawl artifact schema `crawler-cli/crawl-artifact/10` adds `static_link_inventory`
per result. Version `static-anchor-inventory/1` records deduplicated absolute
HTTP(S) anchor destinations, including off-host destinations. It resolves the
first HTML base URL and removes fragments. It does not change frontier policy.
At most 5,000 destinations of at most 2,048 UTF-8 bytes each are retained;
exceeding either limit makes the inventory partial. Complete and empty means
no HTTP(S) anchors were found in a complete static response. Truncated bodies,
invalid bases and invalid or oversized destinations are partial. Skipped,
non-HTML, unsuccessful and browser-rendered responses without a raw baseline
are unavailable. Consumers must treat missing legacy inventories as unavailable. Query strings are retained
verbatim for URL matching and may contain secrets; restrict artifact access and retention.
Ambiguous backslashes yield partial evidence.

Per-page completeness does not prove whole-site coverage: v0.3.0 does not
record all frontier drops or certify that a resumed run covers the entire site.

Open-crawl summaries also carry `frontier_coverage` (`frontier-coverage/1`).
`frontier_drained` describes only whether the recorded frontier has queued or
pending rows at termination; it is not a site-coverage verdict. The summary
records session-only observed link-candidate occurrences omitted at the page
limit (which can include duplicates or previously queued URLs), exclusions
observed by frontier scope checks, failed enqueue batches, pages without a
complete static inventory, interruptions, refresh skips and budget stops.
Host filtering occurs before frontier scope checks. A separate
`observed_static_offhost_exclusions` count records retained per-page static
destinations excluded by host policy; unavailable or partial inventories and
sitemap discovery can omit entries, so these counts are not an exhaustive
omission census. Coverage signals do not independently change the normal crawl exit code. Budget stops return exit 1.
Consumers must evaluate these fields and each page inventory before treating
evidence as complete. Failed enqueue batches produce `complete_with_errors`.
`sitemap_discovery_limited` is conservative: exhausting the sitemap budget
before the discovery work is exhausted marks the run incomplete even when the
unvisited documents might not contain any new URLs. Exceeding the configured
sitemap nesting or URL limits also marks discovery incomplete.
`sitemap_discovery_failed` marks fetch failures, truncated or unparseable
documents, and non-success responses from explicitly declared or indexed
sitemaps. For guessed well-known sitemaps, only 404 and 410 are treated as absent; other non-success responses mark failure.
`sitemap_rejected_declared_source_count` counts distinct observed robots-declared
or sitemap-index document URLs rejected by scope or URL validation. It is a
JSON-only session observation, null on resume or when discovery did not run.
It is a lower bound if discovery stops early; zero does not certify scope.
Invalid index children can also mark discovery failed, while an intentional
scope rejection alone does not. These signals do not change the exit code.
`scope_coverage` therefore remains `unknown`, even when the frontier is drained.
The sitemap failure flag records observed sitemap-fetch failures and known
unreachable robots.txt sources. `robots_sitemap_discovery` remains `unknown`
until robots response completeness can be authenticated.
`prior_session_evidence` is `unknown` for resumed runs. When robots
completeness is unproven, `sitemap_discovery_failed` is null unless a failure
is actually observed; null is not a successful discovery, including when
sitemap discovery was not requested.
`sitemap_discovery_limited` is null when discovery did not run or the crawl resumed; otherwise it records observed local limits.
Resumed output contains this session's observations, not a complete run history;
prior-session evidence remains unverified even when the run status is complete. Sitemap failure and limit flags are null on resume. PostgreSQL stores best-effort start and finish session
observations in `crawl_session_observations`, removed with the run. These rows
are unverified observations: writes can fail, older workers do not record them,
and crashes or cancellation can leave gaps. A finished event and a complete
status cannot establish a complete history or certify source scope. The run
status and observation writes are not atomic; never use them as attestation.

List crawls and older artifacts do not provide this summary.
