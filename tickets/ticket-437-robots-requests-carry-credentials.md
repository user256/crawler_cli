# Ticket 437: robots.txt requests carry custom headers, cookies and credentials

**Status:** proposed · **Priority:** P1 (security)

`CrawlEngine` routes robots.txt through the page backend whenever the destination guard is not `off`, a Portal policy is
set, or the backend is Playwright. Only the pinned/Portal path asks for the minimal header set. Otherwise the backend
builds ordinary page headers, so the request carries `--header` values, cookies and `Authorization`. The default guard is
`resolver`, so this is the default behaviour. The documentation of `RobotsPolicyCache._fetch_robots_txt` says they are
omitted, which is true of its own session only (guard `off`).

Reproduced 2027-01-01 against a local server with bearer auth, a cookie and a custom header: all three reached
`/robots.txt` with aiohttp `resolver`, `curl_cffi` and Playwright; none did with `pinned` or `off`.

Auth and custom headers stay limited to their configured host. Cookies without a domain go to every host, robots.txt
included. The 0.4.0 changelog, README and `--header` help describe the current behaviour.

## Acceptance

- [ ] robots.txt requests carry only the User-Agent on every backend and guard setting, or the exception is a
      deliberate, documented decision.
- [ ] Tests cover each backend with the default guard.
- [ ] Changelog, README and `--header` help are updated.
