# Reference

Full API surface, return types, and data schema for anyone integrating with
this project as a library — a human developer or an AI agent — without
reading the source. See [README.md](../README.md) for the pitch, install,
and CLI usage.

## How it works

ricardo.ch is a Next.js app sitting behind a Cloudflare Managed Challenge —
a JS-execution/fingerprinting check that a plain HTTP client (`requests`,
`cloudscraper`, etc.) cannot solve, and there is no separate, unauthenticated
JSON API the way `api.autoscout24.ch` is for AutoScout24. So instead of
talking to an API, this scraper drives a real, fingerprint-patched Firefox
via [`camoufox`](https://github.com/daijro/camoufox) — a drop-in
[Playwright](https://playwright.dev/) browser build patched against the
CDP-level fingerprints Cloudflare's challenge platform uses to detect plain
automation — which passes the challenge like a normal browser. This runs
fully headless by default (`--show-browser` shows the window, for
debugging a future Cloudflare or site-structure change).

Two-phase scraping, mirroring AutoScout24's search-then-detail split:

1. **Search** (`search_listings()`): walks `ricardo.ch/<locale>/s/<query>?page=N`,
   extracting a summary per listing (id, title, url, price, thumbnail) from
   the search-results page DOM, paginating until a page returns zero
   results. Ricardo can pin a "boosted" listing into the first slot of
   every page, which would otherwise make it reappear across pages;
   de-duplicating by id as it paginates handles this automatically.
2. **Detail** (`visit_all_listings()`, the `detail=True` default): visits
   each listing's own page and parses two things out of the same page load:
   its embedded schema.org `Product` JSON-LD block (`<script
   id="pdp-json-ld">`, rendered server-side for SEO) for description,
   condition, seller, brand, category breadcrumbs, and full-resolution
   images; and its Next.js server-rendered props (the `__next_f` script
   stream, or the Next.js props on older pages) for fields Ricardo
   doesn't put in the JSON-LD: the listing's location (city/zip), the
   seller's rating, structured delivery options, and questions & answers.

### Detail mode

The search-results page alone already carries id, title, price, and a
thumbnail — that's what `detail=False` (`--no-detail` on the CLI) returns:
fast, no per-listing browser navigation. `detail=True` (the default)
additionally visits every listing's own page for the full record described
above. Unlike AutoScout24's detail fetch (a second HTTP call against a
reliable JSON API), this one drives an actual browser navigation per
listing, so it's the slower, heavier path — reach for `--no-detail` when
you only need the summary fields for many listings quickly.

One consequence: **`category` filtering requires `detail=True`** —
category breadcrumbs only exist in the JSON-LD block, not the search
summary — `scrape(..., category=..., detail=False)` raises `ValueError`
immediately rather than silently ignoring the filter.

`category` matches against each listing's breadcrumb slugs (e.g.
`"notebooks-39272"`), and accepts either Ricardo's numeric category id
(`"39272"`) or a case-insensitive name (`"notebooks"`, `"Notebooks"`, or a
multi-word slug like `"computer-netzwerk"`) — Ricardo's JSON-LD doesn't
expose a separate human-readable category name, only the slug, so the name
match works off the slug's non-numeric part (`_category_matches()` in
`ricardo_scraper.py`).

Every valid category id, name and slug (all 1,704, German) is listed in
[CATEGORIES.md](CATEGORIES.md), with a machine-readable copy in
[`categories.json`](categories.json) (one category per line, with
`parent_id`, `depth` and full `path`). The same records ship with the
package as `ricardo_scraper.CATEGORIES`, a flat list of dicts in
depth-first order (each category followed by its subtree), so library code
can list, validate or build a tree from them without the repo. All three
are generated from ricardo.ch's own category API by `update_categories.py`.
Rerun it when Ricardo changes its taxonomy.

A category matches its **whole subtree**: `--category 63788` (*Büro &
Gewerbe*) also keeps a listing filed 4 levels below it. That takes one
extra step, because a listing's breadcrumbs only name its own category and
its **two nearest ancestors**, not the full path to the top level. So
`_with_ancestors()` rebuilds the rest of the path from
`ricardo_categories.py`, a generated copy of the category tree that ships
with the package (written by the same `update_categories.py` run).
Name matching goes through the same ancestry, so a name also matches every
category below one whose slug contains it. A listing in a category newer
than that copy falls back to its breadcrumbs alone (2 levels up) until the
copy is regenerated.

### Cloudflare

Getting `camoufox` to reliably render ricardo.ch pages took two fixes
beyond a plain `Camoufox()` launch, both baked into this project rather
than left for a caller to discover:

- **Challenge-redirect races.** Cloudflare occasionally kicks off a second
  (challenge-solving) navigation while the first is still in flight, and/or
  the challenge is still resolving after a navigation call returns, leaving
  the page on an interstitial state (observed titles: `"Loading..."`,
  `"Just a moment..."`, `"Ricardo Captcha"`). `BrowserSession.goto()`
  retries through the first. It returns once the HTML is parsed
  (`document.readyState` is no longer `"loading"`), without waiting for the
  full load event. An interstitial found then is re-checked every 250 ms for
  up to `settle_ms` (2 s) before it counts as a challenge, so a brief
  `"Loading..."` isn't logged as one. A challenge is polled every `settle_ms`
  until it clears.
- **A pinned, verified browser build.** camoufox's own installer
  (`camoufox fetch`) resolves "latest" using a version-support check that
  happens to skip every current browser release and fall back to a
  ~1.5-year-old build with a real bug: it crashes on any ricardo.ch page
  with an uncaught JS error missing a `location` field. `scrape()` calls
  `pin_camoufox_browser.ensure_pinned_browser()` itself before launching a
  browser, which installs a specific, verified-working build instead —
  see that module's docstring for the full story. You never need to run
  `camoufox fetch` yourself, and shouldn't — it would reintroduce the bug.

If you hit persistent challenges, wait a few minutes before retrying —
repeated rapid attempts from the same IP appear to raise Cloudflare's risk
score, and a cooldown reliably clears it.

### Challenges, blocks and the time limit

- **Challenges are logged:** a warning when one appears (with the HTTP
  status) and a line when it clears. While one browser is challenged, the
  others take no new pages.
- **Then pace down.** A challenge that lasts 10 s or more, or a blocked page,
  doubles the pause between pages for the whole run, up to 8 times the usual
  pause (see `delay`). A quick challenge (cleared in under 10 s) doubles it
  only every third time, so quick ones that pile up still count. After 10
  clean pages in a row the pause halves again and quick challenges are
  forgotten. Each change is logged.
- **A block is an error.** A challenge that hasn't cleared after 60 s
  (`goto()`'s `challenge_timeout`) raises `BlockedError`, a subclass of
  `playwright.sync_api.Error`. On the first search page it reaches the
  caller, so a block never looks like a search with no results. On a
  listing it goes into the `error` field.
- **Then back off.** After a block the scrape continues with one browser,
  and after 2 blocked pages in a row the remaining pages aren't tried, so a
  fully blocked scrape ends after roughly 2 minutes. Blocked listings aren't
  retried.
- **`timeout`** (`--timeout`) limits the whole call in seconds, not counting
  browser start-up and shutdown. Listings not reached keep their summary
  fields plus an `error` starting with `"time limit reached"`. The limit
  can't interrupt the calling thread's own browser if that browser stops
  responding altogether.
- **`ScrapeResult.incomplete`** says why results are missing. A scrape that
  stopped early or had blocked pages gets that reason. If listings failed to
  load for any other reason, it says how many, e.g. `"71 of 200 listings could
  not be loaded (most common error: NS_BINDING_ABORTED)"`, with the error
  stored in each listing's `error` field. Otherwise it's
  `None`. So a set value doesn't always mean the scrape stopped early. Listings
  skipped for having no product data aren't counted; they only log a warning.

### Network errors

A short network outage partway through a run (DNS failing for a moment
after a VPN reconnect, Wi-Fi switch or wake from sleep — observed live as
`Page.goto: NS_ERROR_UNKNOWN_HOST`) no longer costs the whole scrape:

- **Retries.** `BrowserSession.goto()` retries a transient network error
  (DNS failure, dropped/refused connection, navigation timeout) **up to 3
  times, 2 seconds apart** (`network_retries`/`network_retry_ms`), logging
  a warning for each retry.
- **Then move on.** If a listing's page still can't be loaded in the detail
  phase, it's kept in the results as its summary record (`id`, `title`,
  `url`, `price`, `image`) plus an **`error`** field holding the reason,
  e.g. `"Page.goto: NS_ERROR_UNKNOWN_HOST"`, and the next listing is tried.
  It survives the category filter (it has no categories to check), so a
  failure is never silently dropped. `scrape()` logs a warning with the
  number of failed listings at the end of the detail phase.
- **Search phase.** A search page that still fails after the retries
  raises, as before — without the search there's nothing to return.

### Browser workers

`scrape()` uses `workers` browsers (`--workers` on the CLI, default
`DEFAULT_WORKERS`). The calling thread uses its own session, and each extra
browser is a separate Firefox process on its own helper thread, opened and
closed by the call. Playwright's sync API is bound to the thread that
created it, so a browser is never shared between threads. A scrape with
fewer pages or listings than workers starts fewer browsers.

**More browsers can be slower.** Cloudflare challenges a new browser on one
of its first pages, and a burst of them gets HTTP 429 as well. 0.3.0 ran one
browser per CPU core and could spend minutes waiting on challenges for 5
listings. Try a higher number only for large scrapes, and watch the log for
challenge warnings.

- **Search** fetches page 1 alone, then consecutive pages in waves of one
  per browser, and processes them strictly in page order. Pages after the
  first empty page, or after `max_results` is reached, are discarded.
- **Detail** visits listings the same way and returns them in input order.
- **Output is the same as a single-browser run:** same listings, same
  content, same order. The one exception is a listing that fails the first
  time (see below).
- **A fresh browser every 100 pages.** After `PAGES_PER_BROWSER` pages (search
  pages included) a browser is closed, and 1 s later a new one starts with an
  empty profile: no cookies, storage or cache carry over. Listings scraped so far
  are kept. Each browser counts its own pages. If the new browser can't start, that
  page counts as failed and the next page tries again. The restart counts towards
  `timeout`.
- **`delay` is per browser.** Each browser waits `delay` seconds between its
  own pages, so the combined request rate grows with `workers`. Raise `delay` to slow the whole run down.
- **`delay` grows after challenges.** The pause between pages is
  `max(delay, 1.5 s)` times a factor shared by all browsers. The factor starts
  at 1 and doubles (up to 8) when a challenge lasts 10 s or more, when a page
  is blocked, or on every third quick challenge. It halves after 10 clean pages
  in a row. At factor 1 the pause is `delay` as before. A crashed browser's
  page counts for neither. The pause never runs past the `timeout` deadline.
- **Cost.** Each browser is a Firefox process, so memory use grows with
  `workers`. More simultaneous requests also mean more load on ricardo.ch
  and a higher chance of a Cloudflare block (see [Cloudflare](#cloudflare)).
- **Retry.** After the first detail pass, every listing that failed to load
  or had no product data gets one more try, run in the same pool, unless
  Cloudflare blocked it or the time limit ran out. A listing
  that still fails is kept with its `error` field, as above. A listing with
  no product data on both tries is skipped.

A helper browser that cannot start is skipped with a warning, and the run
continues on the browsers that did start. A helper browser that crashes
(its Playwright target has been closed) hands its item back to the queue,
retires, and is not replaced. Errors other than browser errors stop the run
and are raised.

## Locale

Every function and the CLI accept a `locale` (default `"de"`), matching
`ricardo.ch/<locale>/s/...` and `/<locale>/a/...`. `"de"`, `"fr"`, and
`"it"` are Ricardo's three real site locales — unlike AutoScout24's
`domain` (which selects an entirely different country's site, and mostly
isn't confirmed to work), Ricardo's locales are the same Swiss marketplace
and inventory, just presented in a different language. Price/category
filtering logic doesn't depend on locale-specific text (see
`SEARCH_SUMMARY_JS`'s comment in `ricardo_scraper.py` for how the price
extraction stays locale-agnostic), so all three are expected to work
equally well.

## `scrape()` signature

```python
def scrape(
    query: str,  # e.g. "laptop" or "iphone 13" -- required
    *,
    locale: str = "de",  # "de" / "fr" / "it"
    category: str | None = None,  # optional Ricardo category id or name; requires detail=True
    detail: bool = True,  # visit every listing individually for full fields (slower)
    price_from: float | None = None,  # CHF, inclusive, filtered client-side
    price_to: float | None = None,  # CHF, inclusive, filtered client-side
    delay: float = 0,  # seconds between requests, per browser (see Browser workers)
    max_results: int | None = None,  # optional cap on listings collected
    verbose: bool = True,  # emit progress via the "ricardo_scraper" logger
    headless: bool = True,  # no window at all by default -- see Cloudflare section
    session: BrowserSession | None = None,  # reuse a browser session across calls if given
    workers: int = DEFAULT_WORKERS,  # number of browsers (see Browser workers)
    timeout: float | None = None,  # overall limit in seconds; keeps what was collected
) -> ScrapeResult: ...
```

Raises `ValueError` immediately (before launching a browser) if `price_from
> price_to`, or if `category` is given with `detail=False`, or if `workers` or
`timeout` is out of range. Raises `BlockedError` (a
`playwright.sync_api.Error`) if Cloudflare's challenge never clears on the
first search page, and `playwright.sync_api.Error` on other navigation failures — the
direct analog of `requests.RequestException` in AutoScout24's interface,
for a browser-driven transport instead of an HTTP one.

**Logging.** Library code never configures logging itself (no
`basicConfig`, no handlers) — it only emits through
`logging.getLogger("ricardo_scraper")`, same as any well-behaved library.
To see progress when calling `scrape()` from your own script:

```python
import logging

logging.basicConfig(level=logging.INFO)
```

The CLI is the one place that *does* configure real handlers automatically
(via `-v`/`-q`) — that's the only difference between running this as a
script versus importing it.

**Reusing a browser session.** `session` is the analog of AutoScout24's
`requests.Session` reuse — same purpose (avoid the overhead of tearing
down and relaunching per call), different concrete type since this scrapes
through a real browser rather than an HTTP client:

```python
from ricardo_scraper import BrowserSession, scrape

with BrowserSession() as session:
    laptops = scrape("laptop", session=session)
    phones = scrape("iphone 13", session=session)
# session closes here; a scrape() call that creates its own session (the
# common case, when session=None) closes it automatically instead.
```

The session's browser is still replaced every 100 pages, counted across calls.
The session object stays valid, but `session.page` is a new page afterwards and
cookies you set yourself are gone.

The session you pass in is used by the calling thread only. The helper
browsers a scrape opens for itself are never your session, and they are
closed when the call returns, so your session is never shared between
threads. A session's `headless` attribute tells the helper browsers
whether to run headless.

## `ScrapeResult` — the return value

```python
@dataclass
class ScrapeResult:
    query: str  # the query that was searched
    locale: str
    category: str | None  # the category filter used, if any
    total_elements: int  # number of unique listings found by the search phase
    listings: list[dict]  # raw per-listing records -- see "Data structure" below
    rows: list[dict]  # flattened dicts, one per listing, CSV-ready, sorted by price ascending
    incomplete: str | None  # why results are missing (stopped early, or N listings failed to load), or None

    def to_csv(self, path: str) -> None: ...  # writes self.rows
    def to_json(self, path: str) -> None: ...  # writes self.listings
```

`len(result.rows) == len(result.listings)` always holds. `total_elements`
counts every listing the search phase found *before* any price/category
filtering — `len(result.listings)` reflects the post-filter count.

## Data structure

### JSON (`result.listings` / the `.json` file)

A JSON array of listing objects, one per matching listing. The shape
depends on whether detail mode ran (see [Detail mode](#detail-mode)):

**Summary shape** (`detail=False` / `--no-detail`):

| Field | Type | Description |
|---|---|---|
| `id` | `string` | Ricardo's internal listing id |
| `title` | `string` | Listing title |
| `url` | `string` | Canonical listing URL |
| `price` | `number \| null` | The buy-now/fixed price, or `null` if none was rendered |
| `image` | `string` | Thumbnail URL |

**Detail shape** (`detail=True`, the default) — everything above except
`image`, plus:

| Field | Type | Description |
|---|---|---|
| `description` | `string` | Full listing description |
| `currency` | `string` | e.g. `"CHF"` |
| `condition` | `string \| null` | e.g. `"NewCondition"`, `"UsedCondition"`, `"DamagedCondition"` (schema.org `itemCondition`, suffix only) |
| `availability` | `string \| null` | e.g. `"InStock"` (schema.org `availability`, suffix only) |
| `availability_ends` | `string \| null` | ISO 8601 timestamp — auction/listing end time |
| `seller_name` | `string \| null` | Seller's Ricardo username |
| `seller_url` | `string \| null` | Seller's shop/offers page |
| `brand` | `string \| null` | Free-form brand name, when Ricardo has one for the category |
| `categories` | `list[string]` | Category breadcrumb slugs, e.g. `["notebooks-39272", "computer-netzwerk-39091", "de"]` |
| `images` | `list[string]` | Full-resolution image URLs |
| `location_city` | `string \| null` | Listing's town/village, e.g. `"Biberist"` |
| `location_zip` | `string \| null` | Listing's postal code, e.g. `"4562"` |
| `seller_rating_score` | `number \| null` | Seller's positive-rating percentage (0-100), e.g. `98.94`. `null` if the seller has zero ratings yet (not `0`) |
| `seller_ratings_count` | `int \| null` | Number of ratings the percentage above is based on |
| `delivery_options` | `list[object]` | One entry per shipping/pickup option: `{"id": string, "price": number, "cumulative": bool}` — `price` in CHF (converted from the raw Rappen/cents value), `id` e.g. `"parcel_b_2kg"`/`"get_by_buyer"` |
| `questions_and_answers` | `list[object]` | One entry per public Q&A thread on the listing: `{"question": string, "question_date": string, "answer": string \| null, "answer_date": string \| null}` — `answer`/`answer_date` are `null` for an unanswered question |

**Failed listings** (detail mode only): a listing whose page couldn't be
loaded even after retries keeps the summary shape above plus:

| Field | Type | Description |
|---|---|---|
| `error` | `string` | Why it failed, e.g. `"Page.goto: NS_ERROR_UNKNOWN_HOST"` — only present on failed listings. See [Network errors](#network-errors) |

Check `item.get("error")` before using a detail-mode record's other fields.

Location/seller-rating/delivery/Q&A come from a different source than the
rest of the detail shape (the page's Next.js props, not the JSON-LD
block — see [How it works](#how-it-works)) and degrade independently: a
listing missing this data (e.g. a genuinely different page shape) still
gets included with these fields left at their defaults (`null`/`[]`) rather
than being dropped, since the JSON-LD-derived fields are the ones that
actually make a record usable.

There is no fixed/versioned schema published by Ricardo for either shape —
the tables above reflect fields observed in practice as of this writing.
Treat unknown/missing fields defensively (`.get(...)`, not `[...]`).

### CSV (`result.rows` / the `.csv` file)

A **flattened** version of the same data — one row per listing, same
rows/listings correspondence and order (sorted by price ascending).
Flattening rules (also available programmatically as `flatten_listing()`):

- Lists are joined into one semicolon-separated cell, e.g. `categories` →
  `"notebooks-39272; computer-netzwerk-39091; de"`; a list of objects (like
  `delivery_options`/`questions_and_answers`) becomes one JSON-per-entry
  cell joined the same way, e.g. `{"id": "get_by_buyer", "price": 0.0,
  "cumulative": false}; {"id": "parcel_b_2kg", "price": 9.0, "cumulative":
  false}`.
- Nested objects become `parent_child` columns (no top-level field is
  nested in the current shape, but this is handled generically).
- Columns are the union of every field seen across all rows (heterogeneous
  rows — e.g. mixing summary- and detail-shape listings — don't crash the
  writer; missing values are an empty string), with `id, title, price,
  currency, condition, brand, location_city, location_zip, seller_name,
  seller_rating_score, seller_ratings_count, categories, url` pinned first
  and everything else sorted alphabetically after them.

## Test coverage by area

Unit tests mock the browser layer entirely via `FakeBrowserSession`
(implements the same `goto()`/`evaluate()` interface `BrowserSession`
does, returning canned search/detail payloads instead of driving a real
browser), gated at 100% coverage of `ricardo_scraper.py`
(`--cov-fail-under=95` in `pyproject.toml`; the one line excluded via
`# pragma: no cover` is the `if __name__ == "__main__":` guard itself,
exercised for real by the e2e suite's CLI subprocess tests instead).
The browser pool (see [Browser workers](#browser-workers)) is tested in
`tests/test_parallel.py` with real threads and fake browsers, and
challenges, blocks and the time limit in `tests/test_blocking.py`. Every wait there has a timeout, so a bug fails a test
rather than hanging it.

E2E tests make real calls against ricardo.ch through a real camoufox
browser. A small `max_results` (rather than a small-inventory query, the
trick AutoScout24's e2e suite uses) keeps these fast regardless of how many
listings actually match on any given day. Expect occasional failures
unrelated to a real regression — see [How it works](#cloudflare) — rerun
after a cooldown rather than assuming the code broke.

## Notes on filter fidelity

`price_from`/`price_to`/`category` are **client-side** filters, not real
server-side ones — verified by comparing ricardo.ch's own result price
ranges with and without `price_from`/`price_to` query params (identical
either way). Ricardo's real filter mechanism (`range_filters`,
`attribute_groups.*` per its `robots.txt`) is a serialized, per-category
facet system not reverse-engineered here. This is the one place this
project's interface deviates from AutoScout24's (whose price/mileage/year
filters are real server-side ones, cutting down what the detail phase
even has to visit) — documented here rather than silently different.

If ricardo.ch changes its page structure, `SEARCH_SUMMARY_JS` (the search
results selector) and `extract_product_jsonld`/`_listing_from_product`
(the detail-page parsing) in `ricardo_scraper.py` are the places to look.
