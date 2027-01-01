# Ticket 435: redirect-time address and scope checks are incomplete

**Status:** proposed · **Priority:** P2 (security) · Follows tickets 148 and 149

The destination guard (on by default) and the scope manifest are not applied before every request.

| Path | Address check on redirect hops | Scope check on redirect hops |
|---|---|---|
| aiohttp, guard `resolver` (default) | Before connecting (with a proxy, literal IPs only) | After: the target is requested, then the result is discarded |
| aiohttp, guard `pinned`, or Portal policy | Before | Before |
| aiohttp, guard `off` | None | After |
| `curl_cffi` | None, on the first request too | Before (since PR #138) |
| Browser with auth, cookies or a non-User-Agent header | Literal and denied names only, before | After |
| Browser without them | None | After |
| Browser page resources | URL filter only | None |
| Obscura fetch | None, on the first request too | Final URL of HTML only, after |

Code: `AiohttpBackend.fetch` follows redirects itself and `_guard_redirect` checks the destination only; only
`_fetch_through_policy` and `CurlCffiBackend.fetch` call `scope_predicate.require` per hop;
`CurlCffiBackend.fetch` does not check the destination address;
`PlaywrightBackend._scope_browser_headers` returns early when nothing is configured; `CrawlEngine._assert_response_in_scope`
is the after-the-fact check.

Also:

- With guard `off`, no Portal policy and no browser, robots.txt uses its own session, which follows redirects with no
  scope check at all.
- Challenge escalation and auxiliary render discovery call the browser backend directly, so their redirects are not
  rechecked and an escalated response can be kept.
- After an after-the-fact refusal the log still says "no request was made".

Reproduced 2027-01-01 with two local origins and a manifest allowing one: aiohttp `off`, `curl_cffi` and Playwright each
requested the other origin; `pinned` did not. A browser page also loaded an image from the other origin.

Re-run after merging PR #138 (`daf0572`): `curl_cffi` no longer requests it; the other results are unchanged.

## Acceptance

- [ ] Denied addresses and out-of-scope redirect targets are refused before they are requested on every path, or the
      path fails closed.
- [ ] Browser page resources, escalation and render discovery follow the manifest.
- [ ] `destination_capabilities`, logs and documentation match what is enforced.
- [ ] Tests with local servers cover each row.
