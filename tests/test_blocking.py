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


def test_a_challenge_that_clears_is_logged(browser, caplog):
    caplog.set_level(logging.INFO, logger="ricardo_scraper")
    flags = []

    def title():
        flags.append(browser.challenged)
        return CHALLENGE if len(flags) < 3 else "Real page"

    browser.page.title.side_effect = title

    browser.goto(URL)

    assert f"Cloudflare challenge (HTTP 403) on {URL}" in caplog.text
    assert "challenge cleared after 4s" in caplog.text
    assert flags == [False, True, True]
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
