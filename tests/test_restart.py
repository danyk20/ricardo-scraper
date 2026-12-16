"""Tests for replacing the browser with a fresh one every PAGES_PER_BROWSER pages.
A real BrowserSession over mocked Camoufox instances: no network, no real browser."""

from unittest.mock import MagicMock

import pytest
from playwright.sync_api import Error as PlaywrightError

import ricardo_scraper as scraper
from ricardo_scraper import BASE_URL, BrowserSession, TimeLimitError, _BrowserPool, visit_all_listings

URL = f"{BASE_URL}/de/a/x-1/"


@pytest.fixture
def events(monkeypatch):
    """What happened, in order: "open 1", "close 1", "sleep 1.0", "open 2", ..."""
    log = []
    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    monkeypatch.setattr(scraper, "PAGES_PER_BROWSER", 3)
    monkeypatch.setattr(scraper.time, "sleep", lambda seconds: log.append(f"sleep {seconds}"))
    return log


@pytest.fixture
def browsers(monkeypatch, events):
    """Every Camoufox instance started, in order. Put an exception in
    `browsers.failures[n]` to make the n-th start fail."""

    class Browsers(list):
        def __init__(self):
            super().__init__()
            self.failures = {}  # browser number -> exception

    created = Browsers()

    def factory(**options):
        number = len(created) + 1
        camoufox = MagicMock(options=options)
        page = camoufox.__enter__.return_value.new_page.return_value
        page.title.return_value = "Real page"

        def enter():
            events.append(f"open {number}")
            if number in created.failures:
                raise created.failures[number]
            return camoufox.__enter__.return_value

        camoufox.__enter__.side_effect = enter
        camoufox.__exit__.side_effect = lambda *_exc: events.append(f"close {number}")
        created.append(camoufox)
        return camoufox

    monkeypatch.setattr(scraper, "Camoufox", factory)
    return created


def test_defaults_are_100_pages_and_a_1_second_pause():
    assert scraper.PAGES_PER_BROWSER == 100
    assert scraper.RESTART_PAUSE == 1.0


def test_the_browser_is_replaced_once_it_has_loaded_its_pages(browsers, events):
    session = BrowserSession(headless=False)
    first_page = session.page

    for _ in range(3):
        session.goto(URL)
    assert events == ["open 1"]  # the limit is reached, but no further page was asked for

    session.goto(URL)

    assert events == ["open 1", "close 1", "sleep 1.0", "open 2"]
    assert session.page is not first_page
    assert session.pages == 1
    assert first_page.goto.call_count == 3
    assert session.page.goto.call_count == 1
    assert browsers[1].options == {"headless": False, "humanize": True}


def test_a_page_that_fails_to_load_counts_too(browsers, events):
    session = BrowserSession()
    session.page.goto.side_effect = PlaywrightError("NS_BINDING_ABORTED")
    for _ in range(3):
        with pytest.raises(PlaywrightError):
            session.goto(URL)

    session.goto(URL)

    assert events[-1] == "open 2"


def test_a_used_browser_that_fails_to_close_is_still_replaced(browsers, events, caplog):
    session = BrowserSession()
    session.pages = 3
    browsers[0].__exit__.side_effect = RuntimeError("stuck")

    session.goto(URL)

    assert "could not close the used browser cleanly (stuck)" in caplog.text
    assert events[-1] == "open 2"


def test_a_failed_start_is_a_browser_error_and_the_next_page_tries_again(browsers, events):
    session = BrowserSession()
    session.pages = 3
    browsers.failures[2] = RuntimeError("no browser for you")

    with pytest.raises(PlaywrightError, match="could not start a fresh browser: no browser for you"):
        session.goto(URL)
    assert events[-1] == "close 2"  # the half-started one is cleaned up

    session.goto(URL)

    assert events[-2:] == ["sleep 1.0", "open 3"]
    assert session.pages == 1


def test_a_failed_cleanup_does_not_hide_why_the_start_failed(browsers, monkeypatch):
    session = BrowserSession()
    session.pages = 3
    broken = MagicMock()
    broken.__enter__.side_effect = RuntimeError("no browser for you")
    broken.__exit__.side_effect = RuntimeError("nothing to stop")
    monkeypatch.setattr(scraper, "Camoufox", lambda **_options: broken)

    with pytest.raises(PlaywrightError, match="no browser for you"):
        session.goto(URL)


def test_no_fresh_browser_is_started_after_the_deadline(browsers, events):
    session = BrowserSession()
    session.pages = 3
    session.deadline = scraper.time.monotonic() - 1

    with pytest.raises(TimeLimitError):
        session.goto(URL)

    assert events == ["open 1"]


def test_closing_twice_closes_the_browser_once(browsers, events):
    session = BrowserSession()
    session.close()
    session.close()
    assert events == ["open 1", "close 1"]


def test_listings_scraped_before_a_restart_are_kept_in_order(browsers, events, monkeypatch, summary_item_factory):
    def visit(session, item):
        session.goto(item["url"])
        return {"id": item["id"]}

    monkeypatch.setattr(scraper, "_visit_listing", visit)
    items = [summary_item_factory(listing_id=str(i)) for i in range(8)]
    session = BrowserSession()
    pool = _BrowserPool(session, delay=0, workers=1)

    visited = visit_all_listings(session, items, pool=pool)
    pool.close()

    assert [item["id"] for item in visited] == [str(i) for i in range(8)]
    assert len(browsers) == 3  # 3 + 3 + 2 pages
