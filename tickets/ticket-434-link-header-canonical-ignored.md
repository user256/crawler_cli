# Ticket 434: compare-urls and sitemap generation ignore HTTP Link rel=canonical

**Status:** proposed · **Priority:** P2

Extraction records a `Link: <url>; rel="canonical"` response header only in `canonical_evidence` (source
`http_header_link`, `extract.py`). `extracted.canonical` holds the HTML value only.

- `compare_urls._canonical_state` reads `canonical` or `x_canonical`, so a target canonicalised elsewhere by a
  `Link` header is reported as `missing`, and its `target_migration_verdict` can be `target_canonical_missing`
  instead of `target_cross_canonical`.
- `persistence.py` builds `canonical_urls_json` from `canonical` and `x_canonical` only, and
  `sitemap_generate.INDEXABLE_URLS_QUERY` reads that column, so such a page is still put in the sitemap.

## Acceptance

- [ ] Both treat a `Link` canonical as a declared canonical, resolved against the response URL.
- [ ] A disagreement between the HTML and header values is visible, and a page naming a different URL in either is
      left out of the sitemap.
- [ ] Tests cover header-only, agreeing and conflicting declarations, including a saved-artifact round trip.
