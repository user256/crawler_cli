# Ticket 433: repeated response headers lose values

**Status:** in review · **Priority:** P1 · **Branch:** `fix/repeated-response-headers` · **Builder:** Claude Sonnet 5.6

The aiohttp backend (plain and policy-pinned) turned response headers into a `dict`, keeping only the first line
of a repeated field. `X-Robots-Tag: max-snippet:50` followed by `X-Robots-Tag: noindex` was stored as the first
line only, so the page was treated as indexable. curl_cffi joined the lines, which lost the agent scope of each.

| # | Fix | Regression test |
|---|---|---|
| 1 | `ResponseHeaders` (a `dict[str, str]`) combines repeated fields with ", ". Singleton fields (Content-Type, Location, Retry-After, Strict-Transport-Security, Set-Cookie and others) keep the first line. | `test_repeated_response_headers.py` |
| 2 | `X-Robots-Tag` is parsed line by line; an agent prefix, listed or not, scopes the rest of its own line. Rules for unlisted bots stay in the evidence but do not decide `x_robots_tag`. | `test_repeated_response_headers.py` |
| 3 | Playwright reads `headers_array()` (`response.headers` joined `Link` lines with a newline); the authenticated route records the lines before `route.fulfill` folds them. Cookies stay excluded. | `test_playwright_smoke.py::test_playwright_keeps_repeated_header_lines` |
| 4 | `Set-Cookie` lines are kept in memory only, for challenge, analytics and Accept-Language cookie names. | `test_repeated_response_headers.py` |

The artifact schema and `CrawlResult.headers` type are unchanged. On curl_cffi the stored `set-cookie` value is now
the first cookie instead of all of them joined by commas.

Not covered: the Obscura `fetch` CLI backend receives no response headers at all. Stored `headers_json` holds the
combined value, so line boundaries cannot be recovered from an old run.

## QA

Independent review pending.
