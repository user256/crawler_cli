# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.0] - 2027-01-01

### Upgrade notes

Read these before upgrading from 0.3.0.

- **The default `aiohttp` backend now refuses `localhost`, private and other
  non-public addresses.** In a trusted environment use
  `--destination-guard off`; otherwise pass a `--scope-manifest` that sets
  `allow_private_network: true` together with `--allow-private-network` (and
  preferably `--allow-network-cidr`). `curl_cffi`, the Obscura fetch mode and
  some browser redirects are not covered (see Security).
- **The default User-Agent is now `canonicalbot/0.1`** (it was
  `crawler_cli/0.1`). `robots.txt` groups, firewall rules and allowlists that
  name the old value no longer match. Use `--custom-ua` to keep it.
- With `--impersonate` and no explicit User-Agent, `robots.txt` matching uses
  only the `*` group.
- Page-level indexability (`meta_robots`, `x_robots_tag`) uses generic and
  Googlebot rules only. Rules for `bingbot` and other named bots no longer make
  a page non-indexable.
- The `orphans` report now means "no observed inbound link from a page in the
  same run". It used to mean "no parent in the crawl queue".
- `aiohttp` 3.12 or later is required (was 3.10). `publicsuffixlist` is a new
  dependency.
- Custom headers and configured cookies are now limited in where a redirect can
  carry them (see Security).
- Header names are case-insensitive: when `--header` or `--headers-file`
  repeats a header in any letter case, the last one wins. A lowercase
  `authorization` header combined with bearer auth still sends both values.
- A run started with 0.3.0 no longer matches its saved configuration, so
  `--resume` needs `--allow-run-config-mismatch`.
- Crawls made with older versions can show run integrity as `partial` in
  `technical-audit`, and question Q26 as needing validation, because they did
  not record what the check needs. Crawl again to get a full result.
- Saved crawl artifacts are now `crawler-cli/crawl-artifact/9` (0.3.0 wrote
  `/2`). Version 9 adds image references, URL-discovery evidence, JSON-LD
  diagnostics, robots declarations and a nullable `authorization_scope`.
  Consumers that compare the schema string must accept `/9`. Older known
  versions and unstamped files still load.
- If you used `technical-audit` from a source checkout made between the two
  releases: it has been replaced. The manual-review register, the ticket
  register publisher, the version 1 and 2 Sheets templates, and the structured
  data, performance, rendered and mobile, URL-variant and soft-404,
  external-link and live-recheck collectors were removed. Current `robots.txt`
  and sitemap collection is back behind `--fetch-current-robots-sitemaps`.
  `technical-audit-observations` can collect external-link and desktop and
  mobile render evidence again, but these are new probes with their own flags
  and formats. The manual-review register, the publisher, the old templates,
  the structured data and performance collectors, the URL-variant and soft-404
  probes and the live recheck of failed crawl URLs have no like-for-like
  replacement.

### Added

- `technical-audit` writes an evidence bundle for a stored crawl run,
  including an `audit-run-integrity` check that says whether the run is
  complete enough to trust. `--fetch-current-robots-sitemaps` also checks the
  site's current `robots.txt` and sitemaps; without it the site is not
  contacted, and
  those two checks cannot pass unless run integrity passes.
- `technical-audit-questions` answers a registry of audit questions (Q1-Q104)
  from that bundle and can publish the results to Google Sheets. Questions
  without an automatic answer or enough evidence are reported as pending or
  needing validation. Publishing needs
  the new `google-sheets` extra.
- `technical-audit-observations` adds evidence a crawl does not hold, including
  AI-crawler governance and `llms.txt`, Accept-Language behaviour and HSTS
  headers. It can also probe non-production hosts (`--probe-hosts`) and
  approved utility paths (`--probe-utility-paths`), recheck external links
  (`--recheck-external-links`) and measure rendered desktop and mobile pages
  (`--render-trace`, `--mobile-render`; these need the Playwright extra). All
  of these are opt-in and capped. Host and external-link probes require
  `--scope-manifest`. The manifest governs the pages a render visits, not the
  resources those pages load. Refused, failed, capped or unmeasured evidence
  never counts as clean.
- `compare-renders` compares the initial HTML with the rendered page from one
  browser visit. It takes URLs, a CSV or a stored crawl, writes JSON, CSV and
  HTML, and can persist results and fail a CI job on findings.
- `reconcile-sources` compares a crawl's link graph with current sitemaps,
  Search Console exports and backlink exports. `import-backlinks` attaches a
  backlink export to a run.
- `exposure-inventory` inventories non-production hosts and error-template
  exposure for a site you are authorised to test. It requires a scope manifest.
- `--scope-manifest PATH` declares what a run is authorised to fetch: exact
  origins, path prefixes, methods and a time window. It records your own
  attestation and is not proof of permission. Other options can narrow it but
  not widen it, and a changed manifest blocks `--resume`. URLs outside it are
  not queued or requested directly, but only `curl_cffi`,
  `--destination-guard pinned` and a Portal policy check a redirect before
  following it. The default `aiohttp` path and browser fetches request an
  out-of-scope redirect target and then discard the result.
  Page resources loaded by a browser are not checked. The Obscura fetch mode
  can only check the final URL of an HTML page, and browser fetches made to
  get past a challenge or to discover rendered links are not rechecked.
- `--header 'Name: Value'` (repeatable) and `--headers-file PATH` send your own
  request headers, such as Shopify Web Bot Auth signatures, to the first seed
  host. Their values are registered with the secret scrubber. A `User-Agent`
  given this way is also matched against `robots.txt` rules, and wins over
  `--custom-ua` and `--ua`.
- `--rate-limit N` sets the request rate (default 5 per second; `0` turns the
  limit off).
- `--adaptive-rate` measures the site's response time first, then slows down on
  429, 503, `Retry-After` or slow responses.
- `--discover-js-urls`, `--discover-css-urls` and `--discover-style-attributes`
  list URLs found in JavaScript and CSS, fetching linked scripts and
  stylesheets to do so (not under `--portal-url-policy`).
  `--render-discover` renders pages in a browser, which makes the page's own
  requests, and lists links and requests that only appear then. The URLs found
  are not added to the crawl unless you ask: `--follow-js-urls` and
  `--follow-speculative-urls` add page-like JavaScript and CSS candidates (by
  default at most 50 per host waiting at a time), and `--follow-rendered-links`
  adds eligible links from the rendered page, never observed network requests.
  New reports show the results.
- New reports for images (`image-issues`, `image-issues-summary`, including
  non-integer width or height values), links
  (`internal-link-quality`, `tracking-parameter-links`, `internal-authority`,
  `empty-anchor-links`, `crawl-depth-pages`), content and markup
  (`metadata-duplicates`, `near-duplicates`, `semantic-html`, `stored-html`,
  `hreflang-validation`, `schema-compatibility`), and indexing and delivery
  (`nonhtml-search-assets`, `profile-indexability-pages`,
  `soft404-error-routes`, `discovery-source-provenance`, `performance-pages`).
  `near-duplicates` compares main content and ignores pages under 50 words of
  it; `internal-link-quality` covers same-host links only.
- JSON-LD is read the way Google reads it (one round of HTML unescaping), and
  parser problems are recorded.
- Shopify Web Pixels tags (GA4, Google Ads, Google tag, Meta pixel) and the
  Klaviyo onsite script are detected.
- `compare-urls` output now includes canonical, robots-directive and evidence
  state for each side, and a verdict on the target's indexability.
- `compact-crawl` can also purge a run's security evidence
  (`--drop-security-evidence`, `--drop-security-findings`).
- A versioned security-finding format (`crawler-cli/security-finding/1`) with
  redaction and storage support, for code that uses the library. No command
  produces findings from a crawl yet. See `docs/security-evidence-contract.md`.
- Saving a crawl with `--save-to` also writes a run metadata file next to it.
- In the source checkout (not the installed package): the web GUI shows more
  saved evidence and can resume a run, and there is a new
  `url-discovery-controls` skill that audits which URLs a site exposes to
  crawlers.

### Changed

- `<a>` links to images, CSS, JavaScript, fonts and media (recognised by their
  URL) are recorded but no longer fetched as pages. `--follow-asset-links` restores the old behaviour.
- `indexability` leaves out responses that are not HTML.
- `https://host` and `https://host/` are treated as one page.
- `analytics-inventory`, `missing-analytics`, `missing-expected-id`, `cwv`
  and `near-duplicates` return a single `not_collected` row when the run did not collect that data.
- A `--csv-file` list crawl creates its own run, so its results can be
  reported.
- On `curl_cffi`, the stored `set-cookie` header holds the first cookie only,
  not all of them joined.
- If the archive.org lookup fails, it now tries a limited number of smaller
  pages instead of repeating the same large request. It sends only your
  User-Agent, none of your other headers.

### Fixed

- Every live `technical-audit-observations` probe of a run crawled under an
  authorisation scope now requires `--scope-manifest`.
- `curl_cffi` now refuses an out-of-scope redirect hop before requesting it.


- With `--impersonate` and no `--custom-ua`, a blank User-Agent was sent. The
  impersonated browser's own User-Agent is now used.
- A response that repeated a header lost all but one line on some backends, so
  a later `X-Robots-Tag: noindex` could be missed. Repeated list headers are now
  kept and each `X-Robots-Tag` line keeps its bot scope. Single-value headers
  such as `Content-Type` and `Location` keep the first value.
- `curl_cffi` now records every redirect hop, so a 301 is no longer stored as
  a 200.
- `curl_cffi` now reads headers regardless of letter case, so it decodes the
  declared charset and skips binary bodies.
- HTTP and HTTPS versions of a host no longer share cached `robots.txt` rules,
  and a cut-off `robots.txt` counts as unreachable instead of being applied in
  part.
- `--js` crawls fetch sitemaps as plain HTTP, not as the browser's rendering of
  them.
- `--cookie` values are now sent to the crawled site on `--js` crawls.
- Authenticated `--js` crawls now report the real final URL after a redirect.
- Crawling through your own browser over CDP no longer adds the cookies and
  Web Vitals script again each time the browser context would be recycled.
- Links inside `<template>` are no longer treated as links.
- `drop-database` and `--confirm` work out the database name from a DSN the
  same way the database driver does, and refuse an ambiguous DSN.

### Security

- Your custom headers follow a redirect only within the registrable domain
  first requested, and never from HTTPS to HTTP. `User-Agent` is the exception:
  it is kept on redirects. `Authorization`, `Proxy-Authorization` and `Cookie`
  headers that you set go only to the exact origin.
- **Known gap:** with the default destination guard, and on browser crawls,
  `robots.txt` requests carry your `--header` values, cookies and credentials
  as page requests do (within the same host and redirect limits).
- Cookies without a domain (`--cookie`) follow a redirect under the same
  domain and HTTPS rule. When several configured cookies share a name, only the
  most specific one is sent.
- Response headers in saved artifacts and streamed JSONL are redacted,
  including `Set-Cookie`. This covers headers only: URLs in artifacts are
  stored as crawled and may contain tokens.
- A destination-address guard is on by default for the `aiohttp` backend
  (`--destination-guard resolver`; `pinned` is stricter). With a proxy, it
  checks only literal IP addresses. Not covered:
  - `curl_cffi` (including `--impersonate`) and the Obscura fetch mode are not
    guarded.
  - Browser crawls filter requests by URL but cannot check the address a
    hostname resolves to.
  - Browser redirects are checked only when auth, cookies or a header other
    than `User-Agent` is configured. Otherwise a redirect can reach a private
    address.
- Sitemaps that contain a DTD are rejected.

## [0.3.0] - 2026-08-10

### Added

- Run-scoped network budgets for the Portal-guarded aiohttp path (ticket 3685):
  `--max-requests` and `--max-bytes`. Both are rejected by configuration
  validation on any other backend or without a Portal connection policy,
  because no other path can truthfully guard every request. A request slot is
  consumed immediately before each policy-pinned connection, and every body
  read takes a bounded byte lease rather than reserving the full per-response
  ceiling up front.
- Wire, decoded and accounted byte counters on results and run summaries.
  `max_bytes` is charged as `sum(max(response wire bytes, response decoded
  bytes))`, so a compressed response is accounted for what it expands to and a
  decompression bomb cannot outrun the ceiling.
- Typed terminal budget stops. A run that exhausts a budget ends as a clean
  partial crawl with `budget_stop_reason` of `max_requests` or `max_bytes` and
  `crawl_run_status: partial_budget_exhausted`, never as an uncaught error.
- `crawler_cli.runtime_budget.enforcement_capabilities()`, a no-network probe
  declaring which limits this build enforces.
- Brotli decoding on the guarded path. `br` is advertised and decoded under the
  same bounded leases as gzip and deflate. `Brotli>=1.1` is therefore a new
  **declared runtime dependency**, and the guarded request advertises exactly
  `gzip, deflate, br` instead of inheriting whichever codecs happen to be
  importable in the deployment environment.

### Changed

- **Breaking for artifact consumers:** saved crawl artifacts are stamped
  `crawler-cli/crawl-artifact/2`. Consumers pinning the schema string with
  strict equality must accept `/2` before installing this release. Loaders here
  still read legacy artifacts that carry no `schema_version`, but reject a
  stamped unknown one.
- A body stopped by a run budget or a broken transfer encoding is opaque on the
  guarded path: no extraction, link discovery, or content hash from a prefix.
  Unguarded backends are unchanged, including a page clipped at
  `max_response_bytes`.
- robots.txt resolution on the guarded path goes through the same connection
  pinning and budget admission as page, redirect and sitemap fetches, and keeps
  the credential-free header set the legacy robots fetch already used.
- Redirect-target matching normalises percent-encoding spelling per RFC 3986
  section 6.2.2 (ticket 3755), so `%c8%99` matches `%C8%99` and raw non-ASCII
  matches its encoded form.

### Fixed

- `crawl --save-to` accepts bare CSV seed files.
- A missing robots.txt no longer refetches on every URL check: CDN cache
  headers on a 4xx are not treated as robots policy, and `no-cache` or
  `max-age=0` falls back to the session default TTL.

## [0.2.2] - 2026-07-29

### Added

- Portal-managed HTTP connection policy hook (ticket 130): `crawl
  --portal-url-policy MODULE:FACTORY` loads an operator-installed async policy
  that authorizes and pins the initial URL, every HTTP redirect, and sitemap
  fetch to one literal IP address.  The policy capability report deliberately
  leaves browser navigation, browser subresources, and live comparison false;
  callers must keep those paths disabled until they have their own guard.

### Changed

- The Portal integration contract is prepared for the `0.2.2` artifact.  Its
  schemas and existing CLI/output guarantees remain at major version 1; this
  patch adds the opt-in connection-policy seam without changing an unguarded
  crawl's behaviour.

## [0.2.0] - 2026-07-20

### Added

- Site-to-site compare tooling (ticket 122):
  - `compare --replace FROM=TO` (ordered literal host/path remapping) and
    `--simhash-threshold N` for near-site (dev-vs-prod) diffs. Every comparison
    row now carries a `content_verdict` (`identical|near|changed|missing`) and
    `simhash_distance`; canonical/link/path diffs and content re-hashing are
    remap-aware so host-derived differences stop drowning real changes.
  - Either `compare` side can be loaded from a stored PostgreSQL crawl via
    `--baseline-store`/`--candidate-store` (+ run selector), backed by a new
    `AsyncpgStore.fetch_pages_for_comparison()` loader. Per-side DSNs resolve
    from the environment (`CRAWLER_CLI_<SIDE>_POSTGRES_DSN`, or
    `--<side>-store-env VAR` to name any variable) so credentials stay out of
    shell history and the process list; the inline `--<side>-store DSN` flag
    remains as an override (ticket 127).
  - New `compare-urls` subcommand: validate a `source_url,target_url` mapping
    CSV — redirect verdict + captured hop chain per pair, content diff, field
    deltas — resolving each side artifact → store → live (`--fetch-missing`),
    with `--output` (CSV/JSON), `--persist`, and `--fail-on` CI gating.
  - `hashing.hamming64()` (consistent with the signed/unsigned BIGINT mapping)
    and redirect-chain capture on `FetchResponse`/`CrawlResult`
    (aiohttp/curl_cffi `history`, Playwright request chain), persisted to
    artifact JSON.
- Portal integration contract (portal ticket 3344):
  - Versioned output schemas: saved crawl artifacts carry
    `"schema_version": "crawler-cli/crawl-artifact/1"`; `compare` `--output`
    JSON and its stdout summary carry `crawler-cli/compare/1`; `compare-urls`
    `--output` JSON/CSV and its stdout summary carry
    `crawler-cli/compare-urls/1`. The `--output` JSON files are now a
    `{"schema_version": …, "rows": […]}` envelope (previously an unreleased
    bare list). Artifact loaders keep accepting legacy files without the
    field.
  - Golden contract suite (`tests/contract/`, shipped in the sdist) freezing
    JSON/CSV output fields, redirect chains, signed/unsigned simhash BIGINT
    handling and exact hash-algorithm outputs, missing-page verdicts, exit
    policies, and security proofs (argv/log/artifact credential hygiene;
    cross-origin redirect credential stripping with same-origin retention for
    the aiohttp and curl_cffi backends). Contract reference:
    `docs/portal-integration-contract.md`.
  - `--auth-token-env VAR` / `--auth-token-file PATH`: bearer tokens accept
    the same argv-free secret sources as basic-auth passwords.

- Compare review hardening (ticket 123): hash-less flag-free compares retain
  their prior behaviour, store-backed remaps can rehash stored HTML, CSV reports
  expose redirect hops, identity mappings are accepted, and CI check failures
  use a distinct exit code.
- Live GUI Chrome profile support (ticket 128): local profile discovery,
  lock/default-directory preflight, persistent Playwright launch wiring, and
  Obscura/profile mutual exclusion.

### Changed

- `compare-urls --fail-on` findings now exit **3** (`EXIT_FINDINGS`, matching
  `intent-overlap --fail-on`) instead of conflating with the validation/usage
  code 2, so automation can tell a failed gate from a bad invocation. The
  `compare-urls` CSV gains a dedicated `redirect_hops` column and
  `source_final_url` is now always a clean URL (the hop count was previously
  appended to it as text). Both surfaces were unreleased (ticket 122 line).
- Packaging metadata, install matrix, license, and release documentation
  (ticket 098). The sdist now also ships `docs/`.

### Security

- The Playwright backend applies auth as context-wide headers/credentials
  without origin scoping and is excluded from the redirect credential-scoping
  guarantees (upstream ticket 129); dispatch authenticated crawls on the
  aiohttp or curl_cffi backends until it lands.

## [0.1.0] - 2026-07-15

### Added

- Initial public packaging baseline for the reusable `crawler-cli` module:
  async crawl engine, extraction, sitemap parsing, robots-aware fetch control,
  Playwright/Obscura backends, PostgreSQL persistence, and intent-overlap
  analysis extras.
