"""Tests for the browser worker pool (_BrowserPool) and for how search, detail
and scrape() use it.

Everything runs on fake browsers with real threads, and no test touches the
network or a real browser. Every wait has a timeout, so a bug shows up as a
failed assertion rather than a hung test.
"""

import logging
import threading

import pytest
from playwright.sync_api import Error as PlaywrightError

import ricardo_scraper as scraper
from ricardo_scraper import BASE_URL, BlockedError, _BrowserPool, scrape, search_listings, visit_all_listings

TIMEOUT = 5  # seconds; any wait that could block forever gets this
CRASH = "Target page, context or browser has been closed"
NET_RESET = "Page.goto: NS_ERROR_NET_RESET"


@pytest.fixture(autouse=True)
def four_browser_workers(monkeypatch):
    """Pools in this module use four browsers; scrape() calls pass workers= themselves."""
    monkeypatch.setattr(scraper, "DEFAULT_WORKERS", 4)


@pytest.fixture(autouse=True)
def _no_delays(no_sleep):
    """The default 1.5 s delay would make these tests slow. Tests that check the delay patch time.sleep themselves."""


class _Session:
    """Stands in for a BrowserSession in pool-level tests. Records the threads that used it."""

    def __init__(self, *, headless=True, close_error=None):
        self.headless = headless
        self.close_error = close_error
        self.threads: set[int] = set()
        self.closed = False

    def close(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture
def helpers(monkeypatch):
    """Every BrowserSession a pool opens for a helper thread, in creation order."""
    created: list[_Session] = []

    def factory(headless=True):
        session = _Session(headless=headless)
        created.append(session)
        return session

    monkeypatch.setattr(scraper, "BrowserSession", factory)
    return created


def _url(query, page, locale="de"):
    return f"{BASE_URL}/{locale}/s/{query}?page={page}"


@pytest.fixture
def pooled_browsers(monkeypatch, fake_session_factory):
    """Returns setup(**responses) -> (caller, helper_list). The caller is a
    FakeBrowserSession; every helper browser the pool opens is another one
    built from the same canned responses."""
    helper_list = []

    def setup(**responses):
        def factory(headless=True):
            session = fake_session_factory(**responses)
            session.headless = headless
            helper_list.append(session)
            return session

        monkeypatch.setattr(scraper, "BrowserSession", factory)
        return fake_session_factory(**responses), helper_list

    return setup


def _flaky_class(base, url, failures):
    """A FakeBrowserSession subclass whose navigation to `url` fails the first
    `failures` times, counted across all browsers that share it."""
    budget = [failures]
    lock = threading.Lock()

    class Flaky(base):
        def goto(self, target, **kwargs):
            with lock:
                fail = target == url and budget[0] > 0
                if fail:
                    budget[0] -= 1
            if fail:
                raise PlaywrightError(NET_RESET)
            super().goto(target, **kwargs)

    return Flaky


# --- worker count and pool basics -------------------------------------------------


def test_items_run_on_several_threads_at_once_and_each_browser_stays_on_its_thread(helpers):
    # The barrier only passes once two items are in progress at the same time.
    barrier = threading.Barrier(2, timeout=TIMEOUT)
    caller = _Session()
    pool = _BrowserPool(caller, delay=0)

    def fn(session, item):
        barrier.wait()
        session.threads.add(threading.get_ident())
        return item

    try:
        assert pool.map(fn, ["a", "b"]) == ["a", "b"]
    finally:
        pool.close()

    assert len(helpers) == 1
    assert caller.threads == {threading.get_ident()}
    assert len(helpers[0].threads) == 1
    assert helpers[0].threads.isdisjoint(caller.threads)
    assert helpers[0].closed
    assert not caller.closed  # the calling thread's session is the caller's to close


def test_a_browser_is_never_used_from_more_than_one_thread(helpers):
    caller = _Session()
    pool = _BrowserPool(caller, delay=0)

    def fn(session, item):
        session.threads.add(threading.get_ident())
        return item

    try:
        assert pool.map(fn, list(range(40))) == list(range(40))
    finally:
        pool.close()

    assert caller.threads <= {threading.get_ident()}
    for helper in helpers:
        assert len(helper.threads) <= 1


def test_results_come_back_in_input_order_whatever_order_they_finish_in(helpers):
    pool = _BrowserPool(_Session(), delay=0)

    def fn(_session, item):
        threading.Event().wait(0.002 * (20 - item))  # later items finish first
        return item * 2

    try:
        assert pool.map(fn, list(range(20))) == [i * 2 for i in range(20)]
    finally:
        pool.close()


def test_never_starts_more_browsers_than_there_are_items(helpers):
    pool = _BrowserPool(_Session(), delay=0)
    try:
        assert pool.map(lambda _s, item: item, [1, 2, 3]) == [1, 2, 3]
    finally:
        pool.close()
    assert len(helpers) == 2  # the calling thread's browser does the third item


def test_an_empty_map_returns_nothing_and_starts_no_browsers(helpers):
    pool = _BrowserPool(_Session(), delay=0)
    try:
        assert pool.map(lambda _s, item: item, []) == []
    finally:
        pool.close()
    assert helpers == []


def test_a_helper_that_cannot_start_is_skipped_and_the_run_still_completes(monkeypatch, caplog):
    def broken_factory(headless=True):
        raise RuntimeError("no browser for you")

    monkeypatch.setattr(scraper, "BrowserSession", broken_factory)
    pool = _BrowserPool(_Session(), delay=0)
    try:
        assert pool.map(lambda _s, item: item + 1, [1, 2, 3, 4]) == [2, 3, 4, 5]
    finally:
        pool.close()
    assert "could not start an extra browser (no browser for you)" in caplog.text


def test_a_helper_that_fails_to_close_is_logged_not_raised(monkeypatch, caplog):
    monkeypatch.setattr(scraper, "BrowserSession", lambda headless=True: _Session(close_error=RuntimeError("stuck")))
    pool = _BrowserPool(_Session(), delay=0)
    try:
        assert pool.map(lambda _s, item: item, [1, 2]) == [1, 2]
    finally:
        pool.close()
    assert "could not close an extra browser cleanly (stuck)" in caplog.text


def test_helper_browsers_are_headed_or_headless_like_the_callers(helpers):
    pool = _BrowserPool(_Session(headless=False), delay=0)
    try:
        assert pool.map(lambda _s, item: item, [1, 2, 3]) == [1, 2, 3]
    finally:
        pool.close()
    assert helpers and all(helper.headless is False for helper in helpers)


def test_a_crashed_browser_hands_its_item_back_and_retires(helpers, caplog):
    crashed = threading.Event()
    caller = _Session()
    pool = _BrowserPool(caller, delay=0)

    def fn(session, item):
        if session is caller:
            # Hold the caller until the helper has crashed, so the helper is the
            # one that takes an item (and loses it to the crash).
            assert crashed.wait(TIMEOUT)
            return item * 10
        crashed.set()
        raise PlaywrightError(CRASH)

    try:
        assert pool.map(fn, [1, 2, 3]) == [10, 20, 30]
    finally:
        pool.close()

    # Both helpers were started and each retired (closed its browser); none was replaced.
    assert len(helpers) == 2 and all(helper.closed for helper in helpers)
    assert "an extra browser crashed" in caplog.text


def test_after_a_fatal_error_a_crashed_browser_drops_its_item(monkeypatch):
    # White-box: put the pool in the state a fatal error leaves behind, then let a
    # helper crash on the one item still counted as in progress.
    pool = _BrowserPool(_Session(), delay=0)
    pool._fatal = ValueError("an earlier failure")
    pool._pending = 1

    def crash(_session, _item):
        raise PlaywrightError(CRASH)

    pool._queue.append((0, crash, "page"))
    pool._work(_Session(), helper=True)

    assert not pool._queue
    assert pool._pending == 0  # dropped, not handed back, so the run can finish


def test_a_non_browser_error_stops_the_run_and_is_raised_without_hanging(helpers):
    pool = _BrowserPool(_Session(), delay=0)

    def fn(_session, item):
        if item == 0:
            raise ValueError("bad page")
        return item

    try:
        with pytest.raises(ValueError, match="bad page"):
            pool.map(fn, list(range(30)))
    finally:
        pool.close()


def test_a_worker_woken_from_its_delay_by_close_takes_no_more_work(monkeypatch):
    pool = _BrowserPool(_Session(), delay=10)
    ran = []
    # close() arrives while this worker is sleeping out its delay.
    monkeypatch.setattr(scraper.time, "sleep", lambda _seconds: pool.close())
    pool._local.last = scraper.time.monotonic()
    pool._queue.append((0, lambda _s, item: ran.append(item), "page"))
    pool._pending = 1

    pool._work(_Session(), helper=True)

    assert ran == []


def test_the_delay_applies_between_pages_of_one_browser(monkeypatch):
    monkeypatch.setattr(scraper, "DEFAULT_WORKERS", 1)
    slept = []
    monkeypatch.setattr(scraper.time, "sleep", slept.append)
    pool = _BrowserPool(_Session(), delay=2.0)

    assert pool.map(lambda _s, item: item, [1, 2, 3]) == [1, 2, 3]
    pool.close()

    assert len(slept) == 2  # none before the first page, one before each later page
    assert all(1.0 < seconds <= 2.0 for seconds in slept)


# --- adaptive slowdown after Cloudflare challenges ------------------------------------


SLOW = 10.0  # seconds a challenge lasts to count as slow
QUICK = 2.0  # seconds a challenge lasts when it clears quickly


def _run_pages(monkeypatch, count, *, challenged=(), delay=2.0, deadline=None, raises=False, seconds=SLOW):
    """Runs `count` pages on one browser. Each page whose number is in `challenged`
    counts a Cloudflare challenge lasting `seconds` (ending in a BlockedError if
    `raises`). Returns the pauses the pool slept between pages."""
    monkeypatch.setattr(scraper, "DEFAULT_WORKERS", 1)
    slept: list[float] = []
    monkeypatch.setattr(scraper.time, "sleep", slept.append)
    caller = _Session()
    caller.challenges = 0

    def fn(session, item):
        if item in challenged:
            session.challenges += 1
            session.last_challenge_seconds = seconds
            if raises:
                raise BlockedError("blocked by Cloudflare: test")
        return item

    pool = _BrowserPool(caller, delay=delay, deadline=deadline)
    try:
        pool.map(fn, list(range(count)))
    finally:
        pool.close()
    return slept


def test_a_challenge_doubles_the_pause_between_pages(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")

    slept = _run_pages(monkeypatch, 3, challenged={0}, delay=2.0)

    assert len(slept) == 2
    assert all(3.9 < seconds <= 4.0 for seconds in slept)  # max(2.0, 1.5) * 2
    assert caplog.text.count("pausing longer between pages (x2)") == 1


def test_a_blocked_page_brakes_even_when_its_challenge_was_quick(monkeypatch):
    slept = _run_pages(monkeypatch, 2, challenged={0}, delay=2.0, raises=True, seconds=QUICK)
    assert 3.9 < slept[0] <= 4.0


def test_a_quick_challenge_does_not_brake(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")

    slept = _run_pages(monkeypatch, 3, challenged={0}, delay=2.0, seconds=QUICK)

    assert all(1.0 < seconds <= 2.0 for seconds in slept)  # the plain delay throughout
    assert "pausing longer" not in caplog.text


def test_a_challenge_just_under_the_slow_limit_does_not_brake(monkeypatch):
    slept = _run_pages(monkeypatch, 2, challenged={0}, delay=2.0, seconds=SLOW - 0.1)
    assert 1.0 < slept[0] <= 2.0


def test_a_challenge_of_exactly_the_slow_limit_brakes(monkeypatch):
    slept = _run_pages(monkeypatch, 2, challenged={0}, delay=2.0, seconds=SLOW)
    assert 3.9 < slept[0] <= 4.0


def test_every_third_quick_challenge_brakes(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")

    slept = _run_pages(monkeypatch, 4, challenged={0, 1, 2}, delay=2.0, seconds=QUICK)

    assert 1.0 < slept[0] <= 2.0 and 1.0 < slept[1] <= 2.0  # the first two don't brake
    assert 3.9 < slept[2] <= 4.0  # the third does
    assert caplog.text.count("pausing longer between pages (x2)") == 1


def test_ten_clean_pages_forget_the_quick_challenges(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")

    # One quick challenge, then ten clean pages, then two more: three in all, but no brake.
    slept = _run_pages(monkeypatch, 13, challenged={0, 11, 12}, delay=2.0, seconds=QUICK)

    assert all(1.0 < seconds <= 2.0 for seconds in slept)
    assert "pausing longer" not in caplog.text


def test_a_quick_challenge_restarts_the_clean_streak(monkeypatch):
    # Quick challenges on pages 0, 9 and 19. Page 9 is not a clean page, so the
    # clean streak restarts there: pages 10-18 are only nine clean pages, not
    # enough to forget the quick challenges, so page 19 is the third and brakes.
    # Had page 9 counted as clean, the streak would have forgotten them by page 11.
    slept = _run_pages(monkeypatch, 21, challenged={0, 9, 19}, delay=2.0, seconds=QUICK)

    assert all(1.0 < seconds <= 2.0 for seconds in slept[:-1])
    assert 3.9 < slept[-1] <= 4.0


def test_a_crashed_helper_page_is_neither_clean_nor_challenged(monkeypatch):
    # White-box: a helper browser crashes on a page that had also counted a challenge.
    pool = _BrowserPool(_Session(), delay=0)
    pool._clean_pages = 5
    pool._quick_challenges = 2
    helper = _Session()
    helper.challenges = 0

    def crash(session, _item):
        session.challenges += 1
        session.last_challenge_seconds = SLOW
        raise PlaywrightError(CRASH)

    pool._queue.append((0, crash, "page"))
    pool._pending = 1
    pool._work(helper, helper=True)

    assert pool._clean_pages == 5  # not a clean page
    assert pool._quick_challenges == 2  # not a challenge either
    assert pool._slowdown == 1


def test_repeated_challenges_double_the_pause_up_to_eight_times_the_usual(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")

    slept = _run_pages(monkeypatch, 6, challenged=set(range(6)), delay=2.0)

    # x2 after the first page, x4 after the second, then capped at x8.
    assert [round(seconds) for seconds in slept] == [4, 8, 16, 16, 16]
    assert all(seconds <= 16.0 for seconds in slept)
    assert "(x8)" in caplog.text and "(x16)" not in caplog.text
    assert caplog.text.count("pausing longer between pages") == 3


def test_ten_clean_pages_halve_the_pause_again(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")

    slept = _run_pages(monkeypatch, 12, challenged={0}, delay=2.0)

    # Ten clean pages after the challenge bring the factor back to 1, so the pause
    # before the twelfth page is the plain delay again.
    assert len(slept) == 11
    assert all(3.9 < seconds <= 4.0 for seconds in slept[:10])
    assert 1.0 < slept[10] <= 2.0
    assert "pausing less between pages (x1)" in caplog.text


def test_with_no_delay_a_challenge_still_pauses(monkeypatch):
    slept = _run_pages(monkeypatch, 2, challenged={0}, delay=0)
    assert 2.9 < slept[0] <= 3.0  # max(0, 1.5) * 2


def test_no_delay_and_no_challenge_means_no_pause(monkeypatch):
    slept = _run_pages(monkeypatch, 3, delay=0)
    assert slept == [0.0, 0.0]


def test_the_pause_never_runs_past_the_deadline(monkeypatch):
    deadline = scraper.time.monotonic() + 1.0

    slept = _run_pages(monkeypatch, 2, challenged={0}, delay=2.0, deadline=deadline)

    assert 0.9 < slept[0] <= 1.0  # the slowed-down pause (4 s) cut to the time left


def test_the_plain_delay_is_capped_at_the_deadline_too(monkeypatch):
    deadline = scraper.time.monotonic() + 1.0

    slept = _run_pages(monkeypatch, 2, delay=2.0, deadline=deadline)

    assert 0.9 < slept[0] <= 1.0


# --- search_listings -----------------------------------------------------------


def test_search_fetches_in_waves_but_keeps_page_order_and_stops_at_the_first_empty_page(
    pooled_browsers, summary_item_factory
):
    caller, helpers = pooled_browsers(
        search_responses={
            _url("laptop", 1): [summary_item_factory(listing_id="1")],
            _url("laptop", 2): [summary_item_factory(listing_id="2")],
            _url("laptop", 3): [summary_item_factory(listing_id="3")],
            _url("laptop", 4): [],
        },
        # Page 5 is fetched speculatively in the same wave and then discarded,
        # so an error there must not surface.
        goto_errors={_url("laptop", 5): PlaywrightError(NET_RESET)},
    )

    listings = search_listings(caller, "laptop", verbose=False)

    assert [item["id"] for item in listings] == ["1", "2", "3"]
    assert helpers  # pages 2-5 went out as one wave, so helper browsers did some of them


def test_search_with_max_results_fetches_only_the_pages_it_needs(pooled_browsers, summary_item_factory):
    caller, _helpers = pooled_browsers(
        search_responses={
            _url("laptop", 1): [summary_item_factory(listing_id="1"), summary_item_factory(listing_id="2")],
            _url("laptop", 2): [summary_item_factory(listing_id="3"), summary_item_factory(listing_id="4")],
            _url("laptop", 3): [summary_item_factory(listing_id="5"), summary_item_factory(listing_id="6")],
        }
    )

    listings = search_listings(caller, "laptop", max_results=3, verbose=False)

    assert [item["id"] for item in listings] == ["1", "2", "3"]
    assert caller.goto_log == [_url("laptop", 1), _url("laptop", 2)]  # page 3 never fetched


def test_search_raises_a_page_error_that_comes_before_the_end(pooled_browsers, summary_item_factory):
    caller, _helpers = pooled_browsers(
        search_responses={
            _url("laptop", 1): [summary_item_factory(listing_id="1")],
            _url("laptop", 3): [summary_item_factory(listing_id="3")],
            _url("laptop", 4): [],
        },
        goto_errors={_url("laptop", 2): PlaywrightError(NET_RESET)},
    )

    with pytest.raises(PlaywrightError, match="NS_ERROR_NET_RESET"):
        search_listings(caller, "laptop", verbose=False)


def test_search_leaves_a_pool_it_was_given_open(pooled_browsers, summary_item_factory):
    caller, _helpers = pooled_browsers(
        search_responses={
            _url("laptop", 1): [summary_item_factory(listing_id="1")],
            _url("laptop", 2): [summary_item_factory(listing_id="2")],
            _url("laptop", 3): [],
        }
    )
    pool = _BrowserPool(caller, delay=0)
    try:
        search_listings(caller, "laptop", verbose=False, pool=pool)
        assert pool._threads and all(thread.is_alive() for thread in pool._threads)
    finally:
        pool.close()
    assert all(thread.is_alive() is False for thread in pool._threads)


# --- visit_all_listings --------------------------------------------------------


def test_visit_keeps_input_order_and_skips_listings_without_product_data(
    pooled_browsers, summary_item_factory, product_jsonld_factory
):
    listings = []
    detail = {}
    for i in range(1, 7):
        item = summary_item_factory(listing_id=str(i))
        item["url"] = f"{BASE_URL}/de/a/item-{i}/"
        listings.append(item)
        if i != 3:  # listing 3 has no product data at all
            detail[item["url"]] = product_jsonld_factory(listing_id=str(i))
    caller, helpers = pooled_browsers(detail_responses=detail)

    visited = visit_all_listings(caller, listings, verbose=False)

    assert [item["id"] for item in visited] == ["1", "2", "4", "5", "6"]
    assert helpers


def test_a_listing_that_fails_once_is_loaded_on_the_second_try(
    monkeypatch, fake_session_factory, summary_item_factory, product_jsonld_factory, caplog
):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")
    flaky_url = f"{BASE_URL}/de/a/flaky-1/"
    steady_url = f"{BASE_URL}/de/a/steady-2/"
    flaky_item = summary_item_factory(listing_id="1")
    flaky_item["url"] = flaky_url
    steady_item = summary_item_factory(listing_id="2")
    steady_item["url"] = steady_url
    responses = {
        "detail_responses": {
            flaky_url: product_jsonld_factory(listing_id="1"),
            steady_url: product_jsonld_factory(listing_id="2"),
        }
    }
    flaky_cls = _flaky_class(fake_session_factory, flaky_url, failures=1)
    monkeypatch.setattr(scraper, "BrowserSession", lambda headless=True: flaky_cls(**responses))

    visited = visit_all_listings(flaky_cls(**responses), [flaky_item, steady_item], verbose=True)

    assert [item["id"] for item in visited] == ["1", "2"]
    assert "error" not in visited[0]
    assert "retrying 1 listing" in caplog.text


def test_a_listing_that_fails_on_the_second_try_too_is_kept_with_an_error(
    fake_session_factory, summary_item_factory, product_jsonld_factory, caplog
):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")
    url = f"{BASE_URL}/de/a/broken-1/"
    item = summary_item_factory(listing_id="1")
    item["url"] = url
    flaky_cls = _flaky_class(fake_session_factory, url, failures=10)
    caller = flaky_cls(detail_responses={url: product_jsonld_factory(listing_id="1")})

    visited = visit_all_listings(caller, [item], verbose=True)

    assert visited == [{**item, "error": NET_RESET}]
    assert "retrying 1 listing" in caplog.text


# --- scrape() ------------------------------------------------------------------


def _scrape_responses(summary_item_factory, product_jsonld_factory):
    """Fresh canned responses for a 9-listing search, with two detail pages missing."""
    listings = [summary_item_factory(listing_id=str(i), slug=f"item-{i}", price=float(i)) for i in range(1, 10)]
    detail = {
        f"{BASE_URL}{item['url']}": product_jsonld_factory(listing_id=item["id"], price=item["price"])
        for item in listings
        if item["id"] not in ("4", "8")
    }
    return {
        "search_responses": {_url("laptop", 1): listings, _url("laptop", 2): []},
        "detail_responses": detail,
    }


def test_scrape_gives_the_same_listings_with_four_browsers_as_with_one(
    monkeypatch, pooled_browsers, summary_item_factory, product_jsonld_factory
):
    caller, helpers = pooled_browsers(**_scrape_responses(summary_item_factory, product_jsonld_factory))
    parallel = scrape("laptop", verbose=False, session=caller, workers=4)

    caller, _ = pooled_browsers(**_scrape_responses(summary_item_factory, product_jsonld_factory))
    sequential = scrape("laptop", verbose=False, session=caller, workers=1)

    assert helpers  # the four-browser run really used more than one browser
    # Listings 4 and 8 have no product data, so both runs skip them.
    assert [item["id"] for item in parallel.listings] == ["1", "2", "3", "5", "6", "7", "9"]
    assert parallel.listings == sequential.listings
    assert parallel.rows == sequential.rows


def test_scrape_closes_the_browsers_it_opened_and_leaves_the_callers_open(
    pooled_browsers, summary_item_factory, product_jsonld_factory
):
    caller, helpers = pooled_browsers(**_scrape_responses(summary_item_factory, product_jsonld_factory))

    scrape("laptop", verbose=False, session=caller, workers=4)

    assert helpers and all(helper.closed for helper in helpers)
    assert caller.closed is False


def test_scrape_still_closes_its_own_session_when_closing_the_pool_fails(
    monkeypatch, fake_session_factory, summary_item_factory
):
    owned = fake_session_factory(
        search_responses={_url("laptop", 1): [summary_item_factory(listing_id="1")], _url("laptop", 2): []}
    )
    monkeypatch.setattr(scraper, "BrowserSession", lambda headless=True: owned)

    def failing_close(self):
        raise RuntimeError("pool close failed")

    monkeypatch.setattr(scraper._BrowserPool, "close", failing_close)

    with pytest.raises(RuntimeError, match="pool close failed"):
        scrape("laptop", detail=False, verbose=False)
    assert owned.closed


@pytest.mark.parametrize("recovers", [True, False])
def test_search_does_not_mistake_a_blank_page_for_the_end_when_later_pages_have_results(
    monkeypatch, fake_session_factory, summary_item_factory, caplog, recovers
):
    blank_visits = []

    class BlankPage2(fake_session_factory):
        def evaluate(self, js):
            if self.current_url == _url("laptop", 2):
                blank_visits.append(1)
                if len(blank_visits) == 1 or not recovers:
                    return []
            return super().evaluate(js)

    responses = {_url("laptop", n): [summary_item_factory(listing_id=str(n))] for n in (1, 2, 3)}
    monkeypatch.setattr(scraper, "BrowserSession", lambda headless=True: BlankPage2(search_responses=responses))

    listings = search_listings(BlankPage2(search_responses=responses), "laptop", verbose=False)

    assert [item["id"] for item in listings] == (["1", "2", "3"] if recovers else ["1", "3"])
    # fetch_page reads a blank page twice; search_listings' own re-fetch reads it twice more.
    assert len(blank_visits) == (2 if recovers else 4)
    assert ("search page 2 stayed empty" in caplog.text) is not recovers
