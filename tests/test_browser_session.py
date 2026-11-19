"""Unit tests for the real BrowserSession class itself (as opposed to
FakeBrowserSession, which stands in for it everywhere else). Camoufox and
the browser-pin check are mocked out here so this stays a fast, no-network
unit test rather than an e2e one."""

from unittest.mock import MagicMock, patch

import ricardo_scraper as scraper
from ricardo_scraper import BrowserSession


def _mock_camoufox_stack():
    """Builds the mock chain BrowserSession.__init__ drives: Camoufox(...)
    used as a context manager, whose __enter__ returns a browser, whose
    .new_page() returns a page."""
    fake_page = MagicMock()
    fake_browser = MagicMock()
    fake_browser.new_page.return_value = fake_page
    fake_camoufox = MagicMock()
    fake_camoufox.__enter__.return_value = fake_browser
    return fake_camoufox, fake_browser, fake_page


def test_init_pins_the_browser_and_creates_a_page(monkeypatch):
    ensure_pinned = MagicMock()
    monkeypatch.setattr(scraper, "ensure_pinned_browser", ensure_pinned)
    fake_camoufox, fake_browser, fake_page = _mock_camoufox_stack()

    with patch.object(scraper, "Camoufox", return_value=fake_camoufox) as camoufox_cls:
        session = BrowserSession(headless=True)

    ensure_pinned.assert_called_once()
    camoufox_cls.assert_called_once_with(headless=True, humanize=True)
    assert session.page is fake_page


def test_evaluate_delegates_to_the_page(monkeypatch):
    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    fake_camoufox, fake_browser, fake_page = _mock_camoufox_stack()
    fake_page.evaluate.return_value = {"ok": True}

    with patch.object(scraper, "Camoufox", return_value=fake_camoufox):
        session = BrowserSession()

    assert session.evaluate("1 + 1") == {"ok": True}
    fake_page.evaluate.assert_called_once_with("1 + 1")


def test_close_exits_the_camoufox_context(monkeypatch):
    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    fake_camoufox, fake_browser, fake_page = _mock_camoufox_stack()

    with patch.object(scraper, "Camoufox", return_value=fake_camoufox):
        session = BrowserSession()
        session.close()

    fake_camoufox.__exit__.assert_called_once_with(None, None, None)


def test_context_manager_closes_on_exit(monkeypatch):
    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    fake_camoufox, fake_browser, fake_page = _mock_camoufox_stack()

    with patch.object(scraper, "Camoufox", return_value=fake_camoufox):
        with BrowserSession() as session:
            assert session.page is fake_page

    fake_camoufox.__exit__.assert_called_once()


def test_goto_navigates_and_waits_past_interstitial_title(monkeypatch):
    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    fake_camoufox, fake_browser, fake_page = _mock_camoufox_stack()
    # First title check still says "Just a moment...", second has moved on.
    fake_page.title.side_effect = ["Just a moment...", "Real Page Title"]

    with patch.object(scraper, "Camoufox", return_value=fake_camoufox):
        session = BrowserSession()
        session.goto("https://www.ricardo.ch/de/s/laptop", settle_ms=0)

    fake_page.goto.assert_called_once_with("https://www.ricardo.ch/de/s/laptop", timeout=60000)
    assert fake_page.title.call_count == 2


def test_goto_retries_on_interrupted_navigation_error(monkeypatch):
    from playwright.sync_api import Error as PlaywrightError

    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    fake_camoufox, fake_browser, fake_page = _mock_camoufox_stack()
    fake_page.goto.side_effect = [PlaywrightError("interrupted by another navigation to X"), None]
    fake_page.title.return_value = "Real Page Title"

    with patch.object(scraper, "Camoufox", return_value=fake_camoufox):
        session = BrowserSession()
        session.goto("https://www.ricardo.ch/de/s/laptop", settle_ms=0)

    assert fake_page.goto.call_count == 2


def test_goto_reraises_other_playwright_errors(monkeypatch):
    import pytest
    from playwright.sync_api import Error as PlaywrightError

    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    fake_camoufox, fake_browser, fake_page = _mock_camoufox_stack()
    fake_page.goto.side_effect = PlaywrightError("Target page, context or browser has been closed")

    with patch.object(scraper, "Camoufox", return_value=fake_camoufox):
        session = BrowserSession()
        with pytest.raises(PlaywrightError):
            session.goto("https://nonexistent.example", settle_ms=0)

    fake_page.goto.assert_called_once()  # not a network error: no retry


_DNS_ERROR = (
    "Page.goto: NS_ERROR_UNKNOWN_HOST\nCall log:\n"
    '  - navigating to "https://www.ricardo.ch/de/a/x-1/", waiting until "load"'
)


def _session_with_goto(monkeypatch, side_effect):
    monkeypatch.setattr(scraper, "ensure_pinned_browser", MagicMock())
    fake_camoufox, _fake_browser, fake_page = _mock_camoufox_stack()
    fake_page.goto.side_effect = side_effect
    fake_page.title.return_value = "Real Page Title"
    with patch.object(scraper, "Camoufox", return_value=fake_camoufox):
        return BrowserSession(), fake_page


def test_goto_retries_a_dns_failure_then_succeeds(monkeypatch, caplog):
    from playwright.sync_api import Error as PlaywrightError

    session, page = _session_with_goto(monkeypatch, [PlaywrightError(_DNS_ERROR), PlaywrightError(_DNS_ERROR), None])

    session.goto("https://www.ricardo.ch/de/a/x-1/", settle_ms=0, network_retry_ms=1234)

    assert page.goto.call_count == 3
    # Waited the retry delay before each of the two retries.
    assert [c.args for c in page.wait_for_timeout.call_args_list].count((1234,)) == 2
    assert "network error loading https://www.ricardo.ch/de/a/x-1/ (Page.goto: NS_ERROR_UNKNOWN_HOST)" in caplog.text
    assert "retry 2/3" in caplog.text
    assert "Call log" not in caplog.text


def test_goto_gives_up_after_three_network_retries(monkeypatch):
    import pytest
    from playwright.sync_api import Error as PlaywrightError

    session, page = _session_with_goto(monkeypatch, PlaywrightError(_DNS_ERROR))

    with pytest.raises(PlaywrightError, match="NS_ERROR_UNKNOWN_HOST"):
        session.goto("https://www.ricardo.ch/de/a/x-1/", settle_ms=0, network_retry_ms=0)

    assert page.goto.call_count == 4  # the first try + 3 retries


def test_goto_retries_a_navigation_timeout(monkeypatch):
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    session, page = _session_with_goto(monkeypatch, [PlaywrightTimeoutError("Timeout 60000ms exceeded."), None])

    session.goto("https://www.ricardo.ch/de/a/x-1/", settle_ms=0, network_retry_ms=0)

    assert page.goto.call_count == 2


def test_goto_network_retries_are_configurable(monkeypatch):
    import pytest
    from playwright.sync_api import Error as PlaywrightError

    session, page = _session_with_goto(monkeypatch, PlaywrightError("Page.goto: NS_ERROR_NET_RESET"))

    with pytest.raises(PlaywrightError):
        session.goto("https://www.ricardo.ch/de/a/x-1/", settle_ms=0, network_retries=0)

    page.goto.assert_called_once()


def test_short_error_keeps_only_the_first_line():
    assert scraper._short_error(Exception(_DNS_ERROR)) == "Page.goto: NS_ERROR_UNKNOWN_HOST"
    assert scraper._short_error(ValueError("")) == "ValueError"


def test_goto_hands_back_the_page_after_all_attempts_stay_on_the_interstitial(monkeypatch):
    session, page = _session_with_goto(monkeypatch, None)
    page.title.return_value = "Just a moment..."

    session.goto("https://www.ricardo.ch/de/s/laptop", attempts=2, settle_ms=0)  # returns, doesn't raise

    assert page.goto.call_count == 2
    assert page.title.call_count == 20  # 10 title polls per attempt
