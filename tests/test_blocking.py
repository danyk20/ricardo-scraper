"""Tests for what happens when Cloudflare challenges or blocks the scraper, and
for scrape()'s time limit. No network, no real browser; time is faked or tiny."""

import logging
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

import ricardo_scraper as scraper
from ricardo_scraper import BASE_URL, BlockedError, BrowserSession, TimeLimitError, _BrowserPool, scrape

URL = f"{BASE_URL}/de/a/x-1/"
CHALLENGE = "Just a moment..."


class _Clock:
    """Replaces time.monotonic(); waiting on the page moves it forward."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def wait(self, ms):
        self.now += ms / 1000


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(scraper.time, "monotonic", fake)
    return fake


@pytest.fixture
def browser(monkeypatch, clock):
    """A real BrowserSession over a mocked page."""
    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    camoufox = MagicMock()
    page = camoufox.__enter__.return_value.new_page.return_value
    page.goto.return_value.status = 403
    page.wait_for_timeout.side_effect = clock.wait
    with patch.object(scraper, "Camoufox", return_value=camoufox):
        yield BrowserSession()


# --- BrowserSession.goto() ------------------------------------------------------


def test_a_challenge_that_clears_is_logged(browser, clock, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")
    start = clock.now
    flags = []

    def title():
        flags.append(browser.challenged)
        return CHALLENGE if clock.now < start + 4 else "Real page"

    browser.page.title.side_effect = title

    browser.goto(URL)

    assert f"Cloudflare challenge (HTTP 403) on {URL}" in caplog.text
    # Declared once the interstitial outlasts settle_ms (2 s), then cleared by the first poll.
    assert "challenge cleared after 2s" in caplog.text
    assert flags[0] is False and flags[-1] is True
    assert browser.challenged is False


@pytest.mark.parametrize("title", [CHALLENGE, "Ricardo Captcha"])
def test_a_challenge_that_never_clears_raises_within_the_limit(browser, clock, caplog, title):
    browser.page.title.return_value = title
    start = clock.now

    with pytest.raises(BlockedError, match="blocked by Cloudflare"):
        browser.goto(URL, challenge_timeout=60)

    assert clock.now - start <= 64
    assert "did not clear after 60s -- giving up" in caplog.text
    assert browser.challenged is False


def test_a_challenge_also_gives_up_after_the_last_attempt(browser):
    browser.page.title.return_value = CHALLENGE
    with pytest.raises(BlockedError):
        browser.goto(URL, attempts=2, challenge_timeout=1000)
    assert browser.page.goto.call_count == 2


def test_a_challenge_whose_reload_times_out_counts_as_blocked(browser):
    browser.page.title.return_value = CHALLENGE
    browser.page.goto.side_effect = [None, PlaywrightTimeoutError("Timeout exceeded")]
    with pytest.raises(BlockedError):
        browser.goto(URL)


def test_a_title_read_interrupted_by_the_challenge_is_read_again(browser):
    browser.page.title.side_effect = [PlaywrightError("Execution context was destroyed"), "Real page"]
    browser.goto(URL)
    assert browser.page.title.call_count == 2


def test_other_errors_while_reading_the_title_are_raised(browser):
    browser.page.title.side_effect = PlaywrightError("Target page has been closed")
    with pytest.raises(PlaywrightError, match="has been closed"):
        browser.goto(URL)


def test_the_deadline_cuts_a_challenge_short(browser, clock):
    browser.page.title.return_value = CHALLENGE
    browser.deadline = clock.now + 5
    with pytest.raises(TimeLimitError):
        browser.goto(URL)
    assert clock.now <= 1000 + 6
    assert browser.page.goto.call_args.kwargs["timeout"] == 5000  # the page load is capped too


# --- BrowserSession.goto(): waiting for the HTML, and brief interstitials ----------------


def test_a_clean_page_takes_no_fixed_wait(browser):
    browser.page.title.return_value = "Real page"

    browser.goto(URL)

    browser.page.wait_for_timeout.assert_not_called()
    browser.page.title.assert_called_once()
    assert browser.challenges == 0


def test_navigation_commits_then_waits_for_the_html_to_parse(browser):
    browser.page.title.return_value = "Real page"

    browser.goto(URL)

    assert browser.page.goto.call_args.kwargs == {"wait_until": "commit", "timeout": 60000}
    browser.page.wait_for_function.assert_called_once_with("document.readyState !== 'loading'", timeout=60000)


def test_a_parse_wait_that_times_out_is_retried_like_a_load_timeout(browser):
    browser.page.title.return_value = "Real page"
    browser.page.wait_for_function.side_effect = [PlaywrightTimeoutError("Timeout 60000ms exceeded."), None]

    browser.goto(URL, network_retry_ms=0)

    assert browser.page.goto.call_count == 2


def test_a_parse_wait_that_times_out_during_a_challenge_gives_up(browser):
    browser.page.title.return_value = CHALLENGE
    browser.page.wait_for_function.side_effect = [None, PlaywrightTimeoutError("Timeout exceeded")]

    with pytest.raises(BlockedError):
        browser.goto(URL)

    assert browser.page.goto.call_count == 2


def test_a_parse_wait_cut_short_by_a_challenge_goes_on_to_the_interstitial_check(browser, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")
    browser.page.wait_for_function.side_effect = [
        PlaywrightError("Execution context was destroyed, most likely because of a navigation"),
        None,
    ]
    browser.page.title.side_effect = [CHALLENGE, "Real page"]

    browser.goto(URL)

    assert browser.page.goto.call_count == 1  # not a failure: no reload
    assert browser.page.title.call_count == 2  # the interstitial was checked, and then cleared
    assert browser.page.wait_for_function.call_count == 2  # and the HTML waited for again


def test_a_brief_interstitial_is_not_logged_as_a_challenge(browser, clock, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")
    start = clock.now
    browser.page.title.side_effect = lambda: CHALLENGE if clock.now < start + 1 else "Real page"

    browser.goto(URL)

    assert "Cloudflare challenge" not in caplog.text
    assert browser.challenges == 0
    assert browser.challenged is False
    # Re-checked every 250 ms, not after a fixed settle_ms.
    assert [c.args[0] for c in browser.page.wait_for_timeout.call_args_list] == [250, 250, 250, 250]


def test_the_html_is_waited_for_again_once_a_challenge_clears(browser, clock):
    start = clock.now
    parsed_at = []
    browser.page.wait_for_function.side_effect = lambda *_args, **_kwargs: parsed_at.append(clock.now)
    browser.page.title.side_effect = lambda: CHALLENGE if clock.now < start + 3 else "Real page"

    browser.goto(URL)

    assert parsed_at == [start, start + 4]  # after the commit, and again once the challenge cleared
    assert browser.challenges == 1


def test_a_reload_that_comes_back_clean_ends_the_challenge(browser, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")
    # The first load stays on the challenge through its 10 polls; the reload is clean.
    browser.page.title.side_effect = lambda: CHALLENGE if browser.page.goto.call_count < 2 else "Real page"

    browser.goto(URL)

    assert browser.page.goto.call_count == 2
    assert "challenge cleared after 20s" in caplog.text
    assert browser.challenges == 1


def test_a_cleared_challenge_records_how_long_it_lasted(browser, clock):
    start = clock.now
    browser.page.title.side_effect = lambda: CHALLENGE if clock.now < start + 4 else "Real page"

    browser.goto(URL)

    assert browser.last_challenge_seconds == pytest.approx(2.0)  # declared after 2 s, cleared at 4 s


def test_a_blocked_challenge_records_how_long_it_lasted(browser):
    browser.page.title.return_value = CHALLENGE

    with pytest.raises(BlockedError):
        browser.goto(URL, challenge_timeout=60)

    assert browser.last_challenge_seconds == pytest.approx(60.0, abs=0.01)


def test_a_challenge_cut_short_by_the_deadline_records_how_long_it_lasted(browser, clock):
    start = clock.now
    browser.deadline = start + 5
    browser.page.title.return_value = CHALLENGE

    with pytest.raises(TimeLimitError):
        browser.goto(URL)

    assert browser.last_challenge_seconds == pytest.approx(clock.now - (start + 2))


def test_the_challenge_duration_is_reset_on_each_navigation(browser, clock):
    start = clock.now
    browser.page.title.side_effect = lambda: CHALLENGE if clock.now < start + 4 else "Real page"
    browser.goto(URL)
    assert browser.last_challenge_seconds is not None

    browser.goto(URL)  # clean this time

    assert browser.last_challenge_seconds is None


def test_the_wait_for_the_html_after_a_challenge_honours_the_deadline(browser, clock):
    start = clock.now
    browser.deadline = start + 3
    browser.page.title.side_effect = lambda: CHALLENGE if clock.now < start + 3 else "Real page"

    with pytest.raises(TimeLimitError):
        browser.goto(URL)


def test_the_brief_interstitial_check_honours_the_deadline(browser, clock):
    browser.deadline = clock.now + 0.5
    browser.page.title.return_value = CHALLENGE

    with pytest.raises(TimeLimitError):
        browser.goto(URL)


# --- the pool --------------------------------------------------------------------


class _Session:
    def __init__(self, headless=True):
        self.challenged = False

    def close(self):
        pass


def test_after_two_blocks_in_a_row_the_rest_is_not_tried():
    tried = []

    def fn(_session, item):
        tried.append(item)
        if item in (0, 2, 3):
            raise BlockedError("blocked by Cloudflare: test")
        return item

    pool = _BrowserPool(_Session(), delay=0, workers=1)
    outcomes = pool.map(fn, list(range(6)))

    assert tried == [0, 1, 2, 3]  # the success in between reset the count
    assert outcomes[1] == 1
    assert all(isinstance(outcomes[i], BlockedError) for i in (0, 2, 3, 4, 5))
    assert "not tried" in str(outcomes[5])


def test_after_a_block_only_the_calling_threads_browser_carries_on(monkeypatch, caplog):
    monkeypatch.setattr(scraper, "BrowserSession", _Session)
    helper_blocked = threading.Event()
    caller = _Session()
    users = []

    def fn(session, item):
        if session is not caller:
            helper_blocked.set()
            raise BlockedError("blocked by Cloudflare: test")
        assert helper_blocked.wait(5)
        while pool.workers > 1:
            time.sleep(0.001)
        users.append(session)
        return item

    pool = _BrowserPool(caller, delay=0, workers=2)
    outcomes = pool.map(fn, list(range(6)))
    for thread in pool._threads:
        thread.join(5)
        assert not thread.is_alive()  # retired, not just idle
    pool.close()

    assert sum(isinstance(o, BlockedError) for o in outcomes) == 1
    assert len(users) == 5
    assert "continuing with a single browser" in caplog.text


def test_no_new_page_is_taken_while_another_browser_is_challenged(monkeypatch):
    caller, other = _Session(), _Session()
    other.challenged = True
    pool = _BrowserPool(caller, delay=0, workers=1)
    pool._sessions.append(other)
    waits = []

    def wait(_seconds):
        waits.append(1)
        other.challenged = len(waits) < 3

    monkeypatch.setattr(pool._cond, "wait", wait)
    assert pool.map(lambda _s, item: (item, len(waits)), ["a"]) == [("a", 3)]


def test_a_helper_that_stops_responding_cannot_outlast_the_time_limit(monkeypatch, caplog):
    monkeypatch.setattr(scraper, "BrowserSession", _Session)
    monkeypatch.setattr(_BrowserPool, "GRACE", 0.05)
    stuck, release = threading.Event(), threading.Event()
    caller = _Session()

    def fn(session, item):
        if session is caller:
            assert stuck.wait(5)
            return item
        stuck.set()
        release.wait(5)
        return item

    pool = _BrowserPool(caller, delay=0, workers=2, deadline=time.monotonic() + 0.3)
    try:
        outcomes = pool.map(fn, ["a", "b"])
        pool.close()
        assert sum(isinstance(o, TimeLimitError) for o in outcomes) == 1
        assert "leaving it behind" in caplog.text
    finally:
        release.set()
        for thread in pool._threads:
            thread.join(5)


# --- scrape() ----------------------------------------------------------------------


def _url(page):
    return f"{BASE_URL}/de/s/laptop?page={page}"


def _item_url(i):
    return f"{BASE_URL}/de/a/test-laptop-{i}/"


BLOCK = BlockedError("blocked by Cloudflare: test")


@pytest.mark.parametrize("kwargs", [{"workers": 0}, {"timeout": 0}])
def test_scrape_rejects_bad_limits(fake_session_factory, kwargs):
    session = fake_session_factory()
    with pytest.raises(ValueError, match=next(iter(kwargs))):
        scrape("laptop", session=session, **kwargs)
    assert session.goto_log == []


def test_scrape_opens_no_more_browsers_than_workers(
    monkeypatch, fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    responses = dict(
        search_responses={_url(1): [summary_item_factory(listing_id=str(i)) for i in range(8)]},
        detail_responses={_item_url(i): product_jsonld_factory(listing_id=str(i)) for i in range(8)},
    )
    opened = []

    def factory(headless=True):
        opened.append(fake_session_factory(**responses))
        return opened[-1]

    monkeypatch.setattr(scraper, "BrowserSession", factory)

    assert len(scrape("laptop", workers=2, verbose=False).listings) == 8
    assert len(opened) == 2
    opened.clear()
    assert scrape("laptop", verbose=False).incomplete is None
    assert len(opened) == scraper.DEFAULT_WORKERS


def test_a_blocked_first_search_page_raises_instead_of_looking_empty(fake_session_factory):
    with pytest.raises(BlockedError):
        scrape("laptop", session=fake_session_factory(goto_errors={_url(1): BLOCK}))


def test_a_later_blocked_search_page_keeps_what_was_found(fake_session_factory, summary_item_factory, no_sleep):
    session = fake_session_factory(
        search_responses={_url(1): [summary_item_factory(listing_id="1")]}, goto_errors={_url(2): BLOCK}
    )
    result = scrape("laptop", detail=False, session=session)
    assert [item["id"] for item in result.listings] == ["1"]
    assert result.incomplete == "blocked by Cloudflare: test"


def test_search_listings_called_directly_also_keeps_what_was_found(
    fake_session_factory, summary_item_factory, no_sleep
):
    session = fake_session_factory(
        search_responses={_url(1): [summary_item_factory(listing_id="1")]}, goto_errors={_url(2): BLOCK}
    )
    assert len(scraper.search_listings(session, "laptop")) == 1


def test_blocked_listings_say_so_and_are_not_retried(fake_session_factory, summary_item_factory, no_sleep):
    session = fake_session_factory(
        search_responses={_url(1): [summary_item_factory(listing_id=str(i)) for i in range(4)]},
        goto_errors={_item_url(i): BLOCK for i in range(4)},
    )
    result = scrape("laptop", session=session, category="39272")
    assert len(result.listings) == 4
    assert all(item["error"].startswith("blocked by Cloudflare") for item in result.listings)
    assert result.incomplete == "blocked by Cloudflare: test"
    assert [url for url in session.goto_log if "/a/" in url] == [_item_url(0), _item_url(1)]


def test_the_time_limit_returns_what_was_collected(
    clock, fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    class Slow(fake_session_factory):
        def goto(self, url, **kwargs):
            super().goto(url, **kwargs)
            clock.now += 10

    session = Slow(
        search_responses={_url(1): [summary_item_factory(listing_id=str(i)) for i in range(5)]},
        detail_responses={_item_url(i): product_jsonld_factory(listing_id=str(i)) for i in range(5)},
    )
    result = scrape("laptop", session=session, max_results=5, timeout=25)

    assert ["error" in item for item in result.listings] == [False, False, True, True, True]
    assert result.incomplete.startswith("time limit reached")
    assert session.deadline is None  # a reused session isn't left with an expired limit


def test_a_time_limit_before_any_result_gives_an_empty_incomplete_result(fake_session_factory):
    session = fake_session_factory(goto_errors={_url(1): TimeLimitError("time limit reached")})
    result = scrape("laptop", session=session, timeout=5)
    assert result.listings == []
    assert result.incomplete == "time limit reached"


# --- listings that fail to load make the result incomplete ---------------------------

NET = "Page.goto: NS_ERROR_NET_RESET"
ABORT = "Page.goto: NS_BINDING_ABORTED"


def _session_with_listings(fake_session_factory, summary_item_factory, product_jsonld_factory, outcomes, **extra):
    """A session whose search finds one listing per entry of `outcomes`. An entry is
    None (the listing loads), a message (its page fails with that PlaywrightError
    every time), or an exception instance (raised as-is)."""
    goto_errors = {
        _item_url(i): outcome if isinstance(outcome, Exception) else PlaywrightError(outcome)
        for i, outcome in enumerate(outcomes)
        if outcome is not None
    }
    return fake_session_factory(
        search_responses={_url(1): [summary_item_factory(listing_id=str(i)) for i in range(len(outcomes))]},
        detail_responses={_item_url(i): product_jsonld_factory(listing_id=str(i)) for i in range(len(outcomes))},
        goto_errors=goto_errors,
        **extra,
    )


def test_one_failed_listing_makes_the_result_incomplete(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    session = _session_with_listings(
        fake_session_factory, summary_item_factory, product_jsonld_factory, [None, NET, None]
    )

    result = scrape("laptop", session=session)

    assert len(result.listings) == 3
    assert result.incomplete == f"1 of 3 listings could not be loaded (most common error: {NET})"


def test_the_most_common_error_is_reported(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    session = _session_with_listings(
        fake_session_factory, summary_item_factory, product_jsonld_factory, [NET, ABORT, NET, ABORT, ABORT]
    )

    result = scrape("laptop", session=session)

    assert result.incomplete == f"5 of 5 listings could not be loaded (most common error: {ABORT})"


@pytest.mark.parametrize(("outcomes", "common"), [([ABORT, NET, NET, ABORT], ABORT), ([NET, ABORT, ABORT, NET], NET)])
def test_on_a_tie_the_error_seen_first_is_reported(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep, outcomes, common
):
    session = _session_with_listings(fake_session_factory, summary_item_factory, product_jsonld_factory, outcomes)

    result = scrape("laptop", session=session)

    assert result.incomplete == f"4 of 4 listings could not be loaded (most common error: {common})"


def test_a_block_keeps_priority_over_failed_listings(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    session = _session_with_listings(
        fake_session_factory, summary_item_factory, product_jsonld_factory, [BLOCK, NET, None]
    )

    result = scrape("laptop", session=session)

    assert result.incomplete == "blocked by Cloudflare: test"


def test_a_time_limit_keeps_priority_over_failed_listings(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    session = _session_with_listings(
        fake_session_factory,
        summary_item_factory,
        product_jsonld_factory,
        [TimeLimitError("time limit reached"), NET],
    )

    result = scrape("laptop", session=session)

    assert result.incomplete == "time limit reached"


def test_failures_are_counted_before_the_category_filter(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    session = fake_session_factory(
        search_responses={_url(1): [summary_item_factory(listing_id=str(i)) for i in range(3)]},
        detail_responses={
            _item_url(0): product_jsonld_factory(listing_id="0", categories=("computer-netzwerk-1",)),
            _item_url(2): product_jsonld_factory(listing_id="2"),
        },
        goto_errors={_item_url(1): PlaywrightError(NET)},
    )

    result = scrape("laptop", session=session, category="39272")

    assert [item["id"] for item in result.listings] == ["1", "2"]  # listing 0 is filtered out
    assert result.incomplete == f"1 of 3 listings could not be loaded (most common error: {NET})"


def test_nothing_is_incomplete_when_every_listing_loads(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    session = _session_with_listings(fake_session_factory, summary_item_factory, product_jsonld_factory, [None, None])

    assert scrape("laptop", session=session).incomplete is None
