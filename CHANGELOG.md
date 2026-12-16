# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.0] - 2026-12-16

### Changed

- The default `delay` is now 0 (was 1.5 s). The pause after Cloudflare challenges
  is unchanged.
- A browser is replaced after 100 pages (`PAGES_PER_BROWSER`, search pages
  included): it's closed, and 1 s later (`RESTART_PAUSE`) a new one starts with an
  empty profile, so no cookies, storage or cache carry over. Listings scraped so
  far are kept. This also applies to a `BrowserSession` you pass in: the object
  stays the same, but its `page` is replaced.

### Added

- `BrowserSession.restart()`: replace the browser with a fresh one now.
- `BrowserSession.pages`: how many pages the current browser has loaded.

## [0.4.1] - 2026-12-16

### Fixed

- `ScrapeResult.incomplete` is now set when listings fail to load, not only when
  the scrape stops early. With no other reason, it reads "N of M listings could
  not be loaded (most common error: ...)", where the error is the one stored in
  the listings' `error` fields. A block, a time limit or a stopped search is
  still reported first, unchanged. The per-listing errors, retries and the
  listings kept are as before.

## [0.4.0] - 2026-12-16

### Changed

- Pages load without waiting for the full page load. `BrowserSession.goto()`
  returns once the HTML is parsed, which is where ricardo.ch's data is,
  instead of waiting for the load event plus a fixed 2 s settle. The earlier
  measurements were a median of about 3.3 s per page (sometimes 60 s), against
  about 0.8 s until the HTML is parsed.
- An interstitial page is re-checked every 250 ms for up to `settle_ms` before
  it's taken for a Cloudflare challenge, so a brief "Loading..." isn't logged
  as one.
- After a slow Cloudflare challenge (10 s or more) or a blocked page, the
  pause between pages grows for the whole run: it doubles, up to 8 times the
  usual pause. Quick challenges (under 10 s) double it only every third time,
  so they can still add up. Ten clean pages in a row halve it again and forget
  the quick challenges. The pause is at least 1.5 s times the factor, even when
  `delay` is lower.
- A search page that comes back empty is read once more after 2 s before it's
  taken as the end of the results. The page isn't navigated to again.

### Added

- `BrowserSession.challenges`: how many Cloudflare challenges have been
  declared on that browser.
- `BrowserSession.last_challenge_seconds`: how long the latest page's challenge
  lasted, or `None`.

## [0.3.1] - 2026-12-16

### Fixed

- Repeated scrapes no longer stall. 0.3.0 ran one browser per CPU core, and
  Cloudflare challenged each of them (HTTP 403/429), which cost up to 105 s
  per page with nothing logged. The default is now 1 browser
  (`DEFAULT_WORKERS`). In five back-to-back searches of 5 listings, 1 browser
  was faster overall than 2 (185 s against 197 s) and never stalled.
- A Cloudflare block is no longer mistaken for an empty search or a listing
  without product data. A challenge that hasn't cleared after 60 s raises
  `BlockedError` (a `playwright.sync_api.Error`), or sets the listing's
  `error`. Blocked listings aren't retried, and the scrape stops trying after
  2 blocked pages in a row.

### Added

- `workers` argument and `--workers` flag: how many browsers to use.
- `timeout` argument and `--timeout` flag: an overall time limit that keeps
  what was collected so far.
- `ScrapeResult.incomplete`: why a scrape stopped early, or `None`.
- Log messages when a Cloudflare challenge appears, clears, or is given up on.

## [0.3.0] - 2026-12-16

### Changed

- `scrape()` runs one Firefox per CPU core (`os.cpu_count()`) instead of one,
  so search and detail finish in a fraction of the time. Output is the same
  as before: same listings, same content, same order. Each browser is a
  separate process, so a scrape uses more memory, puts more load on
  ricardo.ch, and is more likely to hit a Cloudflare block. `delay` now
  applies per browser.
- A listing that fails to load, or has no product data, gets one more try at
  the end of the detail phase. Under load, a page could fail once on a busy
  browser ("Execution context was destroyed", missing product data).

### Added

- `search_listings()` and `visit_all_listings()` take an optional `pool`
  argument to reuse one browser pool across phases. `BrowserSession` has a
  `headless` attribute, which the extra browsers match.

### Fixed

- Location, seller rating, delivery options, attributes, questions & answers
  and the `article_*` fields are filled in again. ricardo.ch dropped the
  `#__NEXT_DATA__` blob they were read from, which left them silently empty
  and cost 3 s of pointless retries per listing. They're now read from the
  `__next_f` script stream that replaced it, and a listing without either
  logs a warning.
- A search page that comes back blank while later pages have results is
  fetched again instead of being taken for the end of the results.

## [0.2.4] - 2026-11-19

### Fixed

- A short network outage no longer fails the whole scrape. Seen live: a
  momentary DNS failure (`Page.goto: NS_ERROR_UNKNOWN_HOST`) on one listing
  page aborted `scrape()` and threw away every listing already fetched.
  `BrowserSession.goto()` now retries transient network errors (DNS
  failure, dropped/refused connection, navigation timeout) up to 3 times,
  2 seconds apart. A listing that still can't be loaded in the detail phase
  is kept with an `error` field holding the reason, and the run moves on to
  the next listing. Such listings are kept by the category filter too, so a
  failure is never silently dropped.

## [0.2.3] - 2026-10-05

### Added

- `ricardo_scraper.CATEGORIES`: every ricardo.ch category (1,704) shipped
  with the package as a flat list of `{id, name, slug, parent_id, depth,
  path}` dicts, the same records as `docs/categories.json`, so library
  users can list or validate category ids and rebuild the hierarchy from
  `parent_id` without the repo. Generated into `ricardo_categories.py` by
  `update_categories.py`.

### Fixed

- `category` filtering now matches a category's whole subtree. A listing's
  JSON-LD breadcrumbs only hold its own category and its two nearest
  ancestors, so filtering by a high-level id (e.g. `63788`, *Büro &
  Gewerbe*) used to silently drop listings filed more than 2 levels below
  it. The full ancestry is now rebuilt from `ricardo_categories.py`, a
  generated copy of the category tree shipped with the package (written
  by `update_categories.py` alongside the docs). Listings' `categories`
  output is unchanged.

## [0.2.2] - 2026-10-05

### Added

- `docs/CATEGORIES.md` and `docs/categories.json`: every ricardo.ch category
  (1,704, German names) with its id, slug, parent, depth and full path, i.e.
  every value `--category` / `scrape(category=...)` can match. Both are
  generated by the new `update_categories.py` from ricardo.ch's own
  category API (`/api/mfa/categories`), fetched through `BrowserSession`.
- Documented that a listing's breadcrumbs only hold its own category and
  its two nearest ancestors, so a `category` filter on a high-level id
  misses listings filed more than 2 levels below it.

## [0.2.1] - 2026-07-28

### Added

- Detail-mode listings now also carry `color`/`model` (from the JSON-LD
  `Product` node) and `attributes` -- a generic, category-agnostic flattening
  of the site's own structured characteristics panel (e.g. `auto_mileage`/
  `car_brand` for a car listing, different keys for other categories) out of
  the `#__NEXT_DATA__` blob. Any other top-level `#__NEXT_DATA__` article
  field not already mapped to a named output field is now also carried
  through generically as `article_<key>` (internal-only state such as
  `moneyGuardMaxPrice`/`feedbackState` is excluded), so newly-added fields on
  ricardo.ch's side no longer need a code change to be captured -- all of
  this data was already being fetched on every detail-page visit, just
  discarded before `scrape()` returned it.

## [0.2.0] - 2026-07-07

### Added

- Detail-mode listings now also carry `location_city`/`location_zip`,
  `seller_rating_score`/`seller_ratings_count`, `delivery_options`, and
  `questions_and_answers` -- pulled from the same detail-page load's
  `#__NEXT_DATA__` blob (Next.js's own server-rendered props), alongside
  the existing JSON-LD-derived fields. Missing/unparseable `#__NEXT_DATA__`
  degrades to defaults (`null`/`[]`) rather than dropping the listing,
  since it's supplementary to the JSON-LD record.

### Fixed

- `category` filtering now also accepts a category name (e.g.
  `"notebooks"`), not just Ricardo's numeric id (`"39272"`) -- previously
  any non-numeric value silently matched nothing.

## [0.1.0] - 2026-07-06

Initial release.

### Added

- Scraper for ricardo.ch marketplace listings, usable both as a CLI
  (`ricardo-scraper` / `python ricardo_scraper.py`) and as a library
  (`from ricardo_scraper import scrape`).
- Free-text search across any item type (not a fixed taxonomy), with
  optional `locale` (`de`/`fr`/`it`) and client-side price/category
  filters.
- Drives a fingerprint-patched Firefox (`camoufox`) to get past
  ricardo.ch's Cloudflare Managed Challenge, with retry handling for
  Cloudflare's challenge-redirect races and a pinned, verified browser
  build (`pin_camoufox_browser.py`) to avoid a known-broken "latest"
  build camoufox's own installer would otherwise select.
- Full-detail mode (default): visits every matching listing individually
  and parses its schema.org `Product` JSON-LD block for the full record
  (description, condition, seller, brand, category breadcrumbs, images);
  `--no-detail`/`detail=False` for a faster summary-only pass.
- Every listing's raw JSON and flattened CSV row both carry a direct
  `url` back to the original ad.
- `ScrapeResult` dataclass return value (`.rows`, `.listings`,
  `.to_csv()`, `.to_json()`) for library use, with the CLI as a thin
  wrapper around the same `scrape()` function -- modeled directly on
  [`danyk20/autoscout24-scraper`](https://github.com/danyk20/autoscout24-scraper)'s
  interface for drop-in interoperability between the two.
- Console script entry point (`ricardo-scraper`) and `pip install`
  support via `pyproject.toml` packaging metadata; `--version` flag.
- Logging-based output (`-v`/`--verbose`, `-q`/`--quiet`) instead of bare
  `print()`, so library consumers can configure/suppress it via the
  standard `logging` module.
- Full type hints throughout, checked with mypy; linted and formatted
  with Ruff.
- Unit test suite (100% coverage, the browser layer fully mocked via
  `FakeBrowserSession`) plus a smaller end-to-end suite against the real
  live site.
- CI (GitHub Actions) running lint, type-check, and the unit suite on
  every push/PR across Python 3.11 and 3.12.
- MIT license with an explicit statement welcoming AI agents/bots to use
  the project under the same terms as a human developer.
- Project governance docs: `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`,
  `SECURITY.md`, issue/PR templates.
