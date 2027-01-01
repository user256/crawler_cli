---
name: url-discovery-controls
description: Audit which URLs a site feeds to crawlers (internal links, canonical tags, hreflang, redirects, XML sitemaps and URLs left in HTML outside href) and find the non-indexable ones, using a crawler_cli crawl joined with Index Monitor URL Inspection data. Groups the offending internal links into template modules and proposes remove, replace or mask for each, and works out what Google still knows about that the site no longer exposes (301 or 410 decisions). Use when a GSC Page Indexing report has many "not indexed" URLs, for crawl-budget or index-bloat work, before a domain migration, or when asked about link masking or URL discovery controls.
---

# URL discovery controls

The method comes from Eoghan Henn's article *Improve Crawling and Indexing with
URL Discovery Controls* (rebelytics, November 2026). Its argument:

> Discovered → Crawled → Rendered → Indexed → Served

Nothing gets crawled until it has been discovered. robots.txt, noindex,
canonicals and redirects only deal with a URL after a crawler has found it.
Deciding which URLs a site exposes in the first place is the strongest control:
the crawl queue stays on the pages that matter, canonicals are more likely to
be respected, and new content is picked up faster.

This skill measures that **discovery surface**: every same-site URL the site
exposes to crawlers, which mechanism exposes it, and whether the URL is
indexable. It then joins Google's view from Index Monitor.

Script: `scripts/discovery_controls.py`, standard library only. Real path:
`/home/user256/GitRepos/crawler_cli/skills/url-discovery-controls`; index path
`~/resources/skills/url-discovery-controls`.

## Run it

One run folder per site and date, e.g.
`~/GitRepos/crawler_cli/runs/<site>-discovery-<yyyymmdd>/`.

```bash
S=~/resources/skills/url-discovery-controls/scripts/discovery_controls.py
R=~/GitRepos/crawler_cli/runs/example-discovery-20261130
ORIGIN=https://example.com

mkdir -p "$R"

# 1. Full crawl to an NDJSON artifact (see the crawler-cli skill). -q goes
#    before the subcommand. --max-pages 0 means unbounded: only on sites you
#    are authorised to crawl. Add --js for JavaScript-built links.
~/GitRepos/crawler_cli/.venv/bin/crawler-cli -q crawl $ORIGIN/ --max-pages 0 \
  --crawl-run-id example-discovery-20261130 --save-to $R/crawl.ndjson > $R/crawl.log 2>&1

# 2. robots.txt and every sitemap, as served today
python3 $S snapshot --origin $ORIGIN --run-dir $R

# 3. Index Monitor URL Inspection records, including Google's referring URLs
#    and sitemaps. Find this site's property id with the index-monitor-pull
#    skill; an sc-domain: property aggregates its prefix children.
eval "$(grep -E '^export INDEX_MONITOR' ~/.bashrc)"
PROPERTY_ID=...   # this site's Index Monitor property id
python3 $S im-pull --property-id "$PROPERTY_ID" --run-dir $R

# 4. Join and report
python3 $S analyse --origin $ORIGIN --run-dir $R --crawl $R/crawl.ndjson
```

`analyse` options: `--site-hosts www.example.com,shop.example.com` (other hosts
that count as the same site), `--probe-limit N` (default 1000; 0 disables),
`--probe-rate` (default 2/s), `--no-leak-scan`, `--top`. Steps 2 and 3 are
optional: without them the sitemap and Google sections are empty. `analyse`
drops inspection rows whose host is not `--origin` or in `--site-hosts`, counts
them in the report, and stops if none match.

The crawl artifact (`crawl-artifact/9`) does not record `rel`, so `analyse`
reads it back from the saved HTML, together with page-level `nofollow` in the
robots meta tag or `X-Robots-Tag`. A link is followed if any anchor to that
target lacks `nofollow`. Where the saved HTML cannot show this (none saved,
truncated, or the anchor is not in it, as with a link added by JavaScript) the
link is reported as follow state unknown, not as followed. A `--js` crawl saves
the rendered HTML. An HTTP crawl that also rendered a page saved only the HTML
from before rendering, so a `nofollow` anchor there is reported as unknown.
An anchor without `nofollow` there is still reported as followed: crawlers can
take URLs from the initial HTML before running JavaScript, so adding `nofollow`
by script later does not undo that exposed path. Followed means open to
discovery, not proof that a crawler used the link.

Robots directives count only when addressed to every bot or to `googlebot`. In
`X-Robots-Tag`, any leading `name:` that is not a valued directive names a bot,
which owns the rest of that line. The artifact joins header lines with commas, so
a later `noindex` or `nofollow` after another bot's name is reported as unknown.
An artifact without per-bot evidence falls back to its flattened fields, and the
report says so.

The probe requests each URL that Google knows about but the crawl never
reached, without following redirects, and caches the result in
`$R/probe-status.json`. It only runs when the robots.txt snapshot exists and was readable (200 or 4xx; a 5xx or unreachable robots.txt is treated as disallow-all, per RFC 9309), only
requests URLs on the origin (same scheme and host) that robots.txt allows for Googlebot, and
stops after repeated 429/503 responses or a `Retry-After` longer than 60 s.
Robots rules for extra `--site-hosts` hosts are not fetched: those hosts are
judged against the origin's robots.txt and never probed. It runs against the live site, so keep it to sites you are
authorised to audit.

## Outputs (`$R/discovery-controls/`)

| File | What it holds |
|---|---|
| `report.md` | The narrative: surface, link patterns, other mechanisms, Google join |
| `summary.json` | All headline numbers |
| `link-patterns.csv` | Internal links to non-indexable URLs grouped by source section, template module (XPath without indices) and target pattern, with a candidate action |
| `link-to-nonindexable.csv`, `link-nofollow-…`, `link-unknown-…`, `canonical-…`, `hreflang-…`, `redirect-…`, `sitemap-…` | Every offending edge, per mechanism |
| `indexable-only-via-nonindexable.csv` | Indexable pages whose only followed inlinks come from non-indexable pages. Check it before removing or masking links on non-indexable pages (pagination especially): these pages would lose every followed internal link seen in the crawl (the sitemap column shows which keep a sitemap path) |
| `urls-outside-href.csv` | Non-indexable or unlinked same-site URLs found in `data-*`, inline handlers, form `action`/`value`, or inline scripts |
| `google-join.csv` | Each Index Monitor URL with coverage state, crawl state, which mechanisms expose it today, Google's referring URLs and sitemaps, and the live probe status |

A URL is **non-indexable** when it is blocked by robots.txt (the Googlebot
group if there is one, else `*`; the crawl's own robots decision applies only
without a snapshot or on extra `--site-hosts`),
redirects, returns
4xx/5xx, carries noindex (meta or `X-Robots-Tag`), or has a canonical pointing
elsewhere. Non-HTML files are left out. Self-links (skip links), self-canonicals
and self-hreflang are not discovery edges and are excluded; noindex pages with
a self-canonical are counted separately as a mixed signal.

## Working through the findings

### Internal links (most of the work)

For each row of `link-patterns.csv`, in this order:

1. **Remove.** The link has no value for users or crawlers. Check click data
   first (the `ga4-report` skill, or event tracking): only remove links nobody
   uses.
2. **Replace.** Point the link at an indexable page that serves the same need:
   a redirect target, the canonical URL, or a new indexable landing page (with
   a self-canonical and a sitemap entry) in place of a search or filter URL.
   Replacements can create new landing pages, not just remove noise.
3. **Mask.** Users need it, crawlers do not. Replace the link with a control
   that produces the URL only when a user acts:
   - filters, sorting, facets: one `<form method="get">` with radios,
     checkboxes and a select that submit on change, plus a `<noscript>` submit
     button;
   - links to noindexed items on listing pages: one hidden
     `<form id="resolver" method="get" action="/go">` per page and
     `<button type="submit" form="resolver" name="id" value="456">`; `/go`
     redirects to the item and is disallowed in robots.txt as a safeguard,
     because its path is in the HTML;
   - "advanced search" style links: a button that submits the existing form
     with an extra hidden field.

The candidate actions in the CSV are starting points, not verdicts. Pagination
gets its own advice: masking it hides every item deeper in the listing, so
either make page 2+ indexable with a self-canonical, or keep noindex and make
sure every item is linked from an indexable page or listed in the sitemap.

**Masking rules:**

- The URL must disappear from the raw **and** rendered HTML. Moving it into
  `data-url`, `onclick`, or a JSON blob does not hide it; Google has been seen
  discovering URLs from data attributes and crawling from one such page to the
  next. `urls-outside-href.csv` lists these.
- It is not cloaking: users and crawlers get the same page. It does cost
  something: a button cannot be opened in a new tab or copied, and screen
  readers announce a button. Mask only what has no reason to be crawled.
- Masking adds code and points of failure. Recommend it only where the client
  can build and maintain it.
- Keep robots.txt, noindex and canonicals on masked URLs where users can still
  reach them, since other sites can still link to them.

### The other mechanisms

- **XML sitemaps:** only 200, indexable, self-canonical, robots-allowed URLs.
  Every row in `sitemap-to-nonindexable.csv` is a fix in the sitemap generator.
- **hreflang:** never point at non-indexable alternates, and drop hreflang
  from non-indexable pages.
- **Canonical tags:** must point at an indexable, self-canonical, 200 URL.
- **Redirects:** every redirect should land on an indexable URL; otherwise
  change the target or return 410. Fix internal links that hit redirects.
- **IndexNow:** the crawl cannot see it. If the site submits (often a
  Cloudflare toggle or a CMS plugin), check what it sends in Bing Webmaster
  Tools (`bing-webmaster` skill); only indexable URLs should go.
- **Rendered HTML:** a raw-HTML crawl misses links that JavaScript adds. If the
  site builds navigation or listings client-side, re-crawl with `--js`, or
  check one URL per template with `crawler-cli compare-renders`.

### Google's side (`google-join.csv`)

- Not indexed and **still exposed** by links or the sitemap: either the page
  should not be exposed (go back to the link work), or it is an indexable
  page that Google has not crawled or chose not to index. That second group is
  a quality or crawl-priority question, not a discovery fault.
- Not indexed and **`not-observed`**: no edge to the URL was seen in the
  crawl or sitemap snapshot. If those inputs are complete (check the Inputs
  line at the top of the report), Google knows it from history, external
  links or an old sitemap. Use the probe status: `301->indexable` is correct
  and will clear over time; `410` is correct; `200-not-linked` is a live page
  nothing links to (link it or retire it); `200-noindex` is fine;
  `200-unverified` (body truncated before `</head>`) and `not-probed` need a
  manual look; `301->non-indexable` and `404` want a decision (301 to an
  indexable equivalent, or 410). Absence of evidence is not proof: do not
  retire a URL on `not-observed` alone after an incomplete crawl.
- Index Monitor's tracked set is not the full GSC Page Indexing report, and
  referring URLs are a bounded sample of Google's hints, not a link graph.
- "Not indexed" in GSC is not the same as non-indexable: it includes pages the
  site wants indexed.

### Migrations

Do not blanket-redirect an old domain. For each old URL: 301 to its exact
equivalent when that equivalent is indexable, otherwise 410 with a page that
explains the move and links to the new home page (not the exact URL). Skip the
GSC Change of Address tool if it would expose non-indexable paths. Run this
skill on the new site before launch. `crawler-cli compare-urls` validates a
redirect mapping.

## Reporting

Use the crawler's vocabulary: "observed", "candidate", "manual review". Lead
with the discovery-surface ratio and the few link patterns that make up most
of the edges, then sitemaps, canonicals, hreflang and redirects, then the
Google join. Give before and after numbers when re-running after fixes, from
the same crawl scope.

## Do not

- Call a data-attribute or `onclick` URL "masked"
- Remove links without checking whether users click them
- Mask pagination without another path to the items it lists
- Treat a "not indexed" GSC row as proof that a URL is non-indexable
- Report the Index Monitor tracked set as the whole GSC report
- Print `INDEX_MONITOR_TOKEN` or write it into a run folder
