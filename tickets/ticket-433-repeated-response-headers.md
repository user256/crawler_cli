# Ticket 433: repeated response headers lose values

**Status:** done, merged in [PR #141](https://github.com/user256/crawler_cli/pull/141) · **Priority:** P1 · **Branch:** `fix/repeated-response-headers` · **Builder:** Claude Sonnet 5.6

The aiohttp backend (plain and policy-pinned) turned response headers into a `dict`, keeping only the first line
of a repeated field. `X-Robots-Tag: max-snippet:50` followed by `X-Robots-Tag: noindex` was stored as the first
line only, so the page was treated as indexable. curl_cffi joined the lines, which lost the agent scope of each.

| # | Fix | Regression test |
|---|---|---|
| 1 | `ResponseHeaders` (a `dict[str, str]`) combines repeated fields with ", ". Singleton fields (Content-Type, Location, Retry-After, Set-Cookie and others) keep the first line; `Strict-Transport-Security` and `Content-Length` stay joined because reports count or compare their instances. Settled: `X-Canonical` keeps one value, the first non-empty line; it is non-standard and not a canonical signal Google documents. | `test_repeated_response_headers.py` |
| 2 | `X-Robots-Tag` is parsed line by line; an agent prefix, listed or not, scopes the rest of its own line. Rules for other bots stay in the evidence but do not decide `x_robots_tag`. | `test_repeated_response_headers.py` |
| 3 | Playwright reads `headers_array()` (`response.headers` joined `Link` lines with a newline). Cookies stay excluded. Interception (PR #140) continues requests, so response lines and `Set-Cookie` reach the crawler and the jar unchanged. | `test_playwright_smoke.py::test_playwright_keeps_repeated_header_lines` |
| 4 | `Set-Cookie` lines are kept in memory only, for challenge, analytics and Accept-Language cookie names. | `test_repeated_response_headers.py` |
| 5 | `x_robots_tag` and `meta_robots` use generic and `googlebot` rules only, most restrictive wins; `bingbot` and others no longer decide indexability. | `test_repeated_response_headers_qa.py` |
| 6 | `monitoring.extract_page` and the artifact loader keep `X-Robots-Tag` scopes; the loader rebuilds the lines from the saved directive evidence. | `test_repeated_response_headers_qa.py` |
| 7 | An `unavailable_after` date with a comma after the weekday stays one directive. | `test_repeated_response_headers_qa.py` |
| 8 | Headers are read case-insensitively, so curl_cffi now decodes the declared charset and skips binary bodies (sitemap and robots.txt reads are exempt by purpose, ticket 430); a repeated `Location` uses the first. | `test_repeated_response_headers_qa.py` |

The artifact schema and `CrawlResult.headers` type are unchanged. On curl_cffi the stored `set-cookie` value is now
the first cookie instead of all of them joined by commas.

Not covered: the Obscura `fetch` CLI backend receives no response headers at all. Stored `headers_json` holds the
combined value, so line boundaries cannot be recovered from an old run.

## QA

| Round | Revision | Reviewer | Verdict | Outcome |
|---|---|---|---|---|
| 1 | `4bed9ab` | Codex | FAIL | Rows 5 to 8. |
| 2 | `c2e9daa` | Codex | FAIL | P1: sitemaps served as binary were sniffed on curl_cffi. P2: a sniff over several chunks was not marked truncated. Both fixed by merging master (#139) and using its purpose-based reads and truncation flags; stored comma-joined `Content-Type` and `Content-Length` are now read by `technical-audit`. Re-review pending. |
| 3 | `bd37224` | Codex | One P2 | Only the first `Strict-Transport-Security` line was stored, so the report lost `header_instances`. Fixed, and the other first-value fields audited. |
| 4 | `bdea5af` | Codex | Three findings | All from multi-line `X-Canonical` support, which was reverted (settled decision above). |
| 5 | `6cb6633` | Codex | One P2 | An analytics cookie with no attributes matched into the next `Set-Cookie` line. Each line is now matched alone. Re-review pending. |
| 6 | final head of PR #141 | Codex | PASS | Passed after one finding was withdrawn as pre-existing. Merged. |
