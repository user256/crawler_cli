# Ticket 435: destination guard gaps in curl_cffi and browser redirects

**Status:** proposed · **Priority:** P2 (security) · Follows ticket 149

The destination guard is on by default, but:

- `curl_cffi` (including `--impersonate`) does not implement it. `destination_capabilities` records this as a
  limitation and the crawl still runs, so a private or metadata address is not refused.
- In the browser, the context route sees only the first request of a redirect chain. Redirect hops are checked by
  the CDP interception in `PlaywrightBackend._scope_browser_headers`, which returns early when there is no auth,
  configured cookie or configured header other than User-Agent. A plain `--js` crawl therefore does not check the
  address of redirect hops.

Obscura is not guarded either.

## Acceptance

- [ ] `curl_cffi` refuses denied addresses on the first request and every redirect hop, or fails closed unless the
      guard is explicitly off.
- [ ] Browser redirect hops are checked whether or not auth, headers or cookies are configured.
- [ ] Tests with local servers cover both, and `destination_capabilities` matches what is enforced.
