# Technical audit observation bundles

Some audit questions need evidence that a stored crawl does not hold: a rendered
or mobile page, an active probe, or a record from a third-party tool. That
evidence reaches the question runner as an **observation bundle**. The runner
never makes the request itself.

```sh
crawler-cli technical-audit --crawl-run-id RUN --out audit.json
crawler-cli technical-audit-observations --crawl-run-id RUN --out observed.json \
  --html-signals \
  --render-comparison renders.json \
  --exposure-inventory exposure.json \
  --robots-txt example.com=robots.txt
crawler-cli technical-audit-questions --audit audit.json --site-profile profile.json \
  --observations observed.json --observations supplied-gsc.json --out answers.json
```

- `--html-signals` scans the run's stored raw HTML
  (`crawler_cli.audit_html_signals`). It needs the run's database.
- `--render-comparison` takes the JSON written by
  `compare-renders --crawl-run-id RUN --output`. A comparison sampled from
  another run, or from explicit URLs, is refused. It answers Q85 only:
  compare-renders does not extract footer links, so Q46 stays Pending until a
  `render-parity` collection with `footer` fields is written by hand or by a
  future collector.
- `--exposure-inventory` takes an `exposure-inventory` artifact. Hosts the
  inventory did not request remain untested.
- `--robots-txt HOST=FILE` takes a robots.txt body saved by the operator.
- `--ai-governance` fetches each seed origin's robots.txt and /llms.txt through
  the guarded engine and writes `robots-txt` records (status, body,
  llms_txt_status). A robots.txt that was not read (timeout, denied
  destination, challenge, truncated body, no response) is kept as a record with
  `fetch_outcome: "unknown"`, a null status and an `unknown_reason`, and makes
  the collection partial. `--ai-governance-max-origins` caps the probed seed
  origins; the collection's `population` records the eligible, selected and
  omitted origins, and a cap below the eligible count makes coverage partial,
  so Q96 cannot reach Healthy from a sample. The /llms.txt probe carries its
  own `llms_txt_outcome` (`fetched` or `unknown`) and, when unread (timeout,
  denied destination, challenge, robots unavailable or disallowed),
  `llms_txt_unknown_reason`; the scope lists unread hosts and Q96 reports them
  as untested, never absent. /llms.txt is reported only, so it does not change
  robots coverage. Bundles without these fields still load; an unread
  `llms_txt_status` there is also read as untested.
- `--probe-accept-language` probes the seed and locale roots with a fixed
  Accept-Language set (ticket 260), persists the session (ticket 264) and
  writes `locale-probe` records.
- `--tls-probe` reads Strict-Transport-Security headers from the run's stored
  HTTPS responses and writes `tls-probe` records. The preload list is not
  queried and OCSP stapling is not observed, so `preload_status` and
  `ocsp_stapled` stay null and Q63 cannot reach Healthy from this source.

Other kinds, such as listing controls, image resources and supplied Google
records, are written directly in the format below by the tool or analyst that
collected them.

### Live probes: hosts, paths, links and renders (ticket 409)

```sh
crawler-cli technical-audit-observations --crawl-run-id RUN --out observed.json \
  --site-profile profile.json --scope-manifest manifest.json \
  --probe-hosts \
  --probe-utility-paths paths.json \
  --recheck-external-links \
  --render-trace --mobile-render
```

Each probe is opt-in. All of them fetch through the guarded engine, so robots
rules, scope, the destination guard, the circuit breaker, `--probe-delay` and
challenge detection apply, and the command sends no cookies or credentials. The
HTTP probes take the transport options above; the browser probes use only
`--custom-ua`, `--probe-delay` and `--no-challenge-detection`.

`--scope-manifest` (`crawler-cli/scope-manifest/1`) is required by
`--probe-hosts` and `--recheck-external-links`, and by every live probe when the
crawl run itself used an authorisation scope. Without a manifest, path and
render probes stay on the run's seed and declared hosts.

| Flag | Kind | What is requested | Cap (default, maximum) |
|---|---|---|---|
| `--probe-hosts` | `host-probe` | `https://HOST/` for each `nonproduction_hosts` entry of `--site-profile` that the manifest authorises; others are not even resolved | `--probe-hosts-max` 10, 25 |
| `--probe-utility-paths FILE` | `utility-path-probe` | each approved path on each seed origin | `--utility-paths-max` 20, 100 |
| `--recheck-external-links` | `external-link-recheck` | external `<a href>` targets found in stored HTML whose origin the manifest lists | `--external-links-max` 25, 25; 10,000 link instances, 25 source pages per target |
| `--render-trace`, `--mobile-render` | `render-trace`, `mobile-render` | saved 200 HTML pages, round-robin by template; mobile is a 390x844 touch viewport | `--render-per-template` 3; `--render-max-pages` 10, 50 |

A link is reported broken only when it and one retry both return a 4xx other
than 401, 403, 408 or 429. A working retry clears it; a blocked, untested or failed retry
leaves it `inconclusive`. Live probes of the run's own site use its recorded
seed origins, scheme and port included.

The utility path policy is the operator's approved list:

```json
{
  "protected": ["/admin/", {"path": "/drafts/", "protected_content_marker": "Unpublished draft"}],
  "public-utility": ["/preview/example"]
}
```

A protected URL is counted as denied on a 401, 404, 410 or a redirect to a
login URL (which is not followed), and as exposed only when a 200 body contains
its `protected_content_marker`. A 200 that asks for a password and lacks the
marker is denied. Any other 200, including a login page with no marker to
compare against, is `inconclusive`.

Redirects of a probed URL are never left to the backend or browser. Each hop is
a new request with the same scope, destination, robots, delay and circuit-breaker
checks as the first one, including the hops of a redirected robots.txt. A hop
that may not be requested is recorded as `redirect_refused` with the reason; more
than 10 hops is `capped`. In a render this covers server redirects of the
top-level page.

### What a render may request, and what it measures

- The browser makes one top-level navigation to an admitted URL. A later
  meta-refresh or script navigation is not requested and not followed: the record
  is `inconclusive` (`client_side_navigation`), because a second page would not
  keep the first one's state. A history API change to another path or query is
  treated the same way.
- A document replaced without a request (`about:blank`, `blob:`, `javascript:`,
  `document.open`) is `inconclusive` (`document_replaced`). A form POST is
  `redirect_refused`. Popups are blocked.
- Settled decision: a scope manifest governs the pages a render navigates to,
  including top-level redirects and script navigations, and not the subresources
  or iframes those pages load. That matches ordinary `--js` crawls, and the render
  trace exists to measure those resources. Iframes, subresources, workers and
  speculative loads (prefetch, prerender) therefore need no manifest entry and
  are not checked against robots.txt. The destination guard applies to all of
  them.
- Every connection the browser opens goes through a loopback proxy that refuses a
  private or otherwise denied address and connects to the address it checked.
  This includes each server redirect hop of an iframe or subresource. WebRTC and
  WebTransport, whose UDP the proxy does not carry, are disabled or unusable. The
  proxy serves only the browser of the current run, which authenticates with a
  random secret that is never forwarded or stored; a browser that cannot keep it
  from sites makes the record `unavailable`. Connections (128), heads (64 KiB,
  10 s), request bodies (10 MiB), responses and each direction of a tunnel
  (64 MiB), connects (10 s) and unanswered waits (30 s; 120 s for a tunnel,
  which is longer than a render waits) are bounded; a render during which a
  bound was reached is `capped` (`proxy_limit:...`). A spare or kept-alive
  connection that is closed for being quiet loses nothing and is not counted. The
  proxy connects directly, so a render cannot be combined with another proxy,
  Obscura or a CDP endpoint, and an environment proxy is not used.
- Headers, cookies and credentials configured through the library (the command
  has no options for them) follow the same rules as a `--js` crawl: credentials
  stay on their own origin, other custom headers and domainless cookies follow a
  redirect only within the first URL's registrable domain, and a scoped
  User-Agent stays with a redirect. Probes and robots matching use the same
  effective User-Agent. robots.txt is fetched without credentials, by the
  engine's own guarded HTTP request and not through the browser or its proxy.

Every record has a `state`. Only `answered` records carry the fields the
answerers read. The others are `blocked` (403), `challenged`, `rate_limited`,
`server_error`, `http_error` (renders only), `redirect_refused`, `robots_disallowed`,
`robots_unavailable`, `timeout` (including a render that never settled),
`transport_error`, `destination_denied`, `out_of_scope`, `not_authorised`,
`not_admitted`, `capped`,
`inconclusive` (including a link that failed once and whose retry was not a
second broken answer, and a mobile render whose raw HTML was missing or
truncated or had no words, so the content ratio is unknown; see also the two
reasons above) and `unavailable` (Playwright missing or unable to start; the
record and collection scope carry the reason). Any of these, or a cap that left
something out, makes the collection partial.

Limits of these sources:

- `host-probe` covers the profile list only; hosts found in links or
  certificate logs are not discovered, so it is always `partial` and Q27 and Q77
  never read Healthy from it. The same applies to `--exposure-inventory`.
- The curl_cffi probes resolve a name to check it before requesting it, but
  connect on their own lookup; the default aiohttp probes and the browser probes
  pin the checked address.
- A subresource that asks for a login can leave the page loading, so the render
  is `timeout`.
- A speculative load is a GET that scope and robots rules do not cover, like any
  other request a page makes for itself. Chromium offers no reliable switch to
  turn speculation rules off.
- The browser probes fetch the top-level document with Playwright's network
  stack, so that redirects can be held back. A site that fingerprints TLS may
  challenge it; that is recorded as `challenged`.
- External links come from stored raw HTML, so links added by JavaScript are
  not rechecked.
- Renders are lab measurements without interaction, so INP is not recorded.

### The mobile overlay share

`overlay_viewport_share` is the share of the 390x844 viewport visibly covered, on
load, by all overlays together, each point counted once and unrounded.
`overlay_kind` (`cookie-consent`, `age-gate` or `fixed overlay`, from its text)
describes the overlay covering most of it, written as `overlays (mainly ...)`
when there are several. It is 0 with a null kind when there is none.

- An overlay is an outermost `fixed` or `sticky` element, with everything inside
  it. One containing `main` or `role="main"` is a page wrapper, not an overlay,
  unless it is itself a dialog. Open shadow roots are included.
- The viewport is hit-tested on a 4px grid, so clipping, stacking order and
  rounded corners are the browser's. A point belongs to the topmost element that
  paints there (a background of at least 5% alpha, an image or other replaced
  content, or a dimming pseudo-element). A positioned, painted `::before` or
  `::after` counts only as a dimmer, when its used width times height is at least
  half the viewport's area and it is visible at 10% opacity or more; a smaller one
  is decoration, and its host counts only if it paints by itself. Clear wrappers cover nothing;
  click-through (`pointer-events: none`) overlays still count. Layers behind the
  page or under 10% opacity do not.
- A backdrop, the dialog over it and any other bar all add to the share. A modal
  `<dialog>` holds the whole viewport.
- Site furniture is not an overlay: a `header` or `nav` element, or a banner,
  navigation or toolbar role, up to 30% of the viewport high; and a bar along the
  top up to 20% high with no cookie, consent or age wording. A bottom bar without
  that markup is measured as an overlay. A header or navigation inside a painted
  box is part of that box.
- Limit: click-through layers are found by overriding `pointer-events` for the
  measurement, so one set to `none` inline with `!important` is not seen.

## Format

```json
{
  "schema_version": "crawler-cli/audit-observations/1",
  "crawl_run_id": "RUN",
  "collections": [
    {
      "kind": "render-trace",
      "source": "Playwright 1.47 mobile trace, Moto G4 profile",
      "collected_at": "2026-10-06T09:00:00Z",
      "scope": "3 URLs per key template from run RUN",
      "coverage_state": "partial",
      "records": [{"url": "https://example.com/reviews/x", "template": "review", "lcp_ms": 3100}]
    }
  ]
}
```

- `crawl_run_id` must equal the audit's run. The runner refuses a bundle from
  another run, so observations stay keyed to the same run and URL identity as
  the crawl evidence.
- `source`, `collected_at` (ISO 8601) and `scope` are required. Every answer row
  copies them as `observation_source`, `observed_at` and `coverage`.
- `coverage_state` is `complete` only when the collection covers the whole
  population the question asks about. Use `partial` for a sample. A partial
  collection can produce Yes, but it never produces Healthy.
- Each record must carry its kind's identity fields. A record without a field
  that a rule needs is counted as untested, which keeps the answer below
  Healthy, unless a field it does carry already proves the defect (a 404 link
  is a finding even when its `rel` was not recorded). If no record of a kind
  is tested, the question stays Pending.

## Kinds

| Kind | Identity fields | Fields the answerers read | Questions |
|---|---|---|---|
| `html-signals` | url | is_https, mixed_content, insecure_internal_links, forms, tracking_preloads, font_faces_without_swap, font_preloads, head_blocking_stylesheets, head_sync_scripts, spam_matches, hidden_links, hreflang_alternates, linked_alternates, followed_external_links | Q5, Q33, Q43, Q45, Q65, Q67, Q86, Q92 |
| `render-parity` | url, state | findings[] (compare-renders codes, for Q85); footer.raw_links, footer.rendered_links (for Q46; not written by compare-renders, so they need a hand-written or future collection) | Q85, Q46 |
| `render-trace` | url | template, api_request_count, uncacheable_api_urls, lcp_ms, cls, inp_ms, images_total, images_missing_dimensions, critical_origins, preconnect_origins, lcp_element {type, src, loading, fetchpriority, width, height, is_background} | Q29, Q35, Q64, Q68, Q69 |
| `mobile-render` | url | template, overlay_viewport_share (0–1), overlay_kind, raw_primary_words, rendered_primary_words | Q95 |
| `listing-controls` | url, control | template, element, changes_listing, crawlable_href | Q38 |
| `image-resources` | image_url, content_type | page_url, in_content | Q66 |
| `locale-probe` | url, variant | baseline_status, variant_status, baseline_location, variant_location (null when there is no Location header), primary_content_differs (visible text of `<main>` or `<body>`, scripts and attributes ignored, null unless a repeated header-less control matched; raw_body_differs is review-only); a probe is clean only when all five are recorded. A status of 0 or null means the request was never answered (fetch error, timeout, robots or scope rejection; see baseline_failure/variant_failure), so that variant is untested, never a status change. baseline_outcome/variant_outcome and the failure `outcome` say why: `fetch_failed` (sent, never answered: a connection error or timeout, skip reason `fetch_error:...`), `not_admitted` (the crawler refused to send it: robots, scope, destination guard, budget), each with a `redirect_target_` form for a later hop, or `fetch_error` (status 0 with no reason). Bundles saved before this split label a timeout `not_admitted`; the adapter reads its `fetch_error:...` skip reason as `fetch_failed` | Q25 |
| `host-probe` | host | status, content_type (unknown when null, so a 200 is a candidate for review, not an Issue), auth_required, noindex, canonical_to_main_host, robots_blocked, discovered_via | Q27, Q77 |
| `utility-path-probe` | url | path_class (`protected` or `public-utility`, from the approved policy), status, auth_required, exposes_content, noindex, robots_blocked (a public-utility path needs both noindex and robots_blocked recorded) | Q102 |
| `external-link-recheck` | source_url, target_url | status, rel (required for an affiliate link; null when the anchor has none), affiliate | Q28 |
| `tls-probe` | host | hsts_header (null when absent), preload_status, ocsp_stapled | Q63 |
| `robots-txt` | host; plus an integer status, or `fetch_outcome: "unknown"` with an `unknown_reason` and no status | body (required with a 2xx status; a 404 or 410 means no file and allows everything; a redirect, any other 4xx or a 5xx is unread), llms_txt_status, llms_txt_outcome (`fetched` needs llms_txt_status; `unknown` needs llms_txt_unknown_reason) | Q96 |
| `google-render-inspection` | url, template, tool | primary_content_present, blocked_resources, render_error | Q18 |
| `verified-google-fetch` | url | content_differs, links_differ, directives_differ (all three must be recorded for a matching fetch), google_fetch_method | Q31 |
| `competitor-topic-gap` | topic, site_covers, competitors_covering | query, method | Q50 |
| `search-host-review` | review_type, reviewed_at, permitted_hosts | date_range, unapproved_hosts, queries | Q104 (recorded only) |

Q104 is a manual review. A `search-host-review` record documents it, but the
runner always leaves Q104 Pending and never drafts a ticket for it.

## Status rules

- Heuristic questions (Q29, Q33, Q35, Q38, Q68, Q69, Q95) answer at most Needs
  validation and never draft a ticket.
- Template-unit questions count templates. Pages are grouped by the record's
  `template`, then by the first matching site-profile template, then by their
  first non-locale path segment (so /ar/casino/ and /casino/ group together); the answer notes when grouping fell back to the path.
- Supplied-input questions (Q18, Q30, Q31, Q50) classify the supplied records
  only. They do not claim that crawler_cli queried Google or observed all
  search results.
- A failed Q26 run gate downgrades every observed Yes answer to Needs validation.
- `host-probe`, `utility-path-probe`, `external-link-recheck`, `render-trace`
  and `mobile-render` answers are never Healthy unless the audit's
  `audit-run-integrity` check passed. Defects they did observe are still
  reported.
- A status of 304, 408, 429, 5xx or below 200 says nothing about the page, as
  in the current site-file checks: such a record is untested, and a probe
  records it as `rate_limited`, `server_error`, `timeout` or `inconclusive`.
