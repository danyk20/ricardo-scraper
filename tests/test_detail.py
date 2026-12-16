from ricardo_scraper import extract_product_jsonld, visit_all_listings

DETAIL_URL = "https://www.ricardo.ch/de/a/test-laptop-1234567890/"


def test_extract_product_jsonld_found_immediately(fake_session_factory, product_jsonld_factory):
    session = fake_session_factory(detail_responses={DETAIL_URL: product_jsonld_factory()})
    session.goto(DETAIL_URL)

    product = extract_product_jsonld(session)

    assert product["sku"] == "1234567890"
    assert product["name"] == "Test Laptop"


def test_extract_product_jsonld_retries_then_succeeds(fake_session_factory, product_jsonld_factory):
    """Simulates the real-world race: the very first read of the script tag
    on a fresh navigation can come back empty even though the page has
    genuinely finished navigating -- extract_product_jsonld() should retry
    rather than give up on the first empty read."""
    calls = {"n": 0}

    session = fake_session_factory(detail_responses={DETAIL_URL: product_jsonld_factory()})
    session.goto(DETAIL_URL)

    original_evaluate = session.evaluate

    def flaky_evaluate(js):
        calls["n"] += 1
        if calls["n"] < 3:
            return None
        return original_evaluate(js)

    session.evaluate = flaky_evaluate

    product = extract_product_jsonld(session, attempts=5, retry_wait_ms=0)

    assert product["sku"] == "1234567890"
    assert calls["n"] == 3


def test_extract_product_jsonld_gives_up_after_all_attempts(fake_session_factory):
    session = fake_session_factory(detail_responses={DETAIL_URL: None})
    session.goto(DETAIL_URL)

    product = extract_product_jsonld(session, attempts=2, retry_wait_ms=0)

    assert product is None


def test_extract_product_jsonld_no_product_node(fake_session_factory):
    import json

    session = fake_session_factory(
        detail_responses={DETAIL_URL: json.dumps({"@graph": [{"@type": "WebPage", "name": "no product here"}]})}
    )
    session.goto(DETAIL_URL)

    product = extract_product_jsonld(session, attempts=1)

    assert product is None


def test_visit_all_listings_replaces_summary_with_full_record(
    fake_session_factory, summary_item_factory, product_jsonld_factory, next_data_factory, no_sleep
):
    summary = summary_item_factory(listing_id="1234567890")
    summary["url"] = DETAIL_URL  # search_listings() normally makes this absolute before this point
    session = fake_session_factory(
        detail_responses={DETAIL_URL: product_jsonld_factory()},
        next_data_responses={DETAIL_URL: next_data_factory(location_city="Biberist", location_zip="4562")},
    )

    visited = visit_all_listings(session, [summary], verbose=False)

    assert len(visited) == 1
    item = visited[0]
    assert item["id"] == "1234567890"
    assert item["description"] == "A fine laptop."
    assert item["categories"] == ["notebooks-39272", "computer-netzwerk-39091", "de"]
    assert "image" not in item  # summary-only field, replaced by the richer "images" list
    assert item["location_city"] == "Biberist"
    assert item["location_zip"] == "4562"
    assert item["seller_rating_score"] == 98.0
    assert len(item["delivery_options"]) == 2
    assert len(item["questions_and_answers"]) == 1
    assert item["color"] == "Weiss"
    assert item["model"] == "Model X"
    assert item["attributes"]["car_brand"] == "Tesla"
    assert item["article_status"] == "active"


def test_visit_all_listings_missing_next_data_still_includes_listing(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    """A listing with a good JSON-LD block but no #__NEXT_DATA__ (or an
    unparseable one) still gets included -- location/rating/delivery/Q&A
    are supplementary, not required for a valid record."""
    summary = summary_item_factory(listing_id="1234567890")
    summary["url"] = DETAIL_URL
    session = fake_session_factory(detail_responses={DETAIL_URL: product_jsonld_factory()})

    visited = visit_all_listings(session, [summary], verbose=False)

    assert len(visited) == 1
    assert visited[0]["location_city"] is None
    assert visited[0]["delivery_options"] == []


def test_visit_all_listings_verbose_logs_progress(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    summary = summary_item_factory(listing_id="1234567890")
    summary["url"] = DETAIL_URL
    session = fake_session_factory(detail_responses={DETAIL_URL: product_jsonld_factory()})

    visited = visit_all_listings(session, [summary], verbose=True)

    assert len(visited) == 1


def test_visit_all_listings_skips_listings_with_no_product_data(fake_session_factory, summary_item_factory, no_sleep):
    good = summary_item_factory(listing_id="1")
    good["url"] = "https://www.ricardo.ch/de/a/good-1/"
    bad = summary_item_factory(listing_id="2")
    bad["url"] = "https://www.ricardo.ch/de/a/bad-2/"

    session = fake_session_factory(detail_responses={good["url"]: _minimal_jsonld("1"), bad["url"]: None})

    visited = visit_all_listings(session, [good, bad], verbose=False)

    assert [item["id"] for item in visited] == ["1"]


def test_visit_all_listings_keeps_a_listing_that_fails_to_load_with_an_error_and_moves_on(
    fake_session_factory, summary_item_factory, no_sleep, caplog
):
    from playwright.sync_api import Error as PlaywrightError

    broken = summary_item_factory(listing_id="1")
    broken["url"] = "https://www.ricardo.ch/de/a/broken-1/"
    good = summary_item_factory(listing_id="2")
    good["url"] = "https://www.ricardo.ch/de/a/good-2/"
    session = fake_session_factory(
        detail_responses={good["url"]: _minimal_jsonld("2")},
        goto_errors={broken["url"]: PlaywrightError("Page.goto: NS_ERROR_UNKNOWN_HOST\nCall log:\n  - navigating")},
    )

    visited = visit_all_listings(session, [broken, good], verbose=False)

    assert [item["id"] for item in visited] == ["1", "2"]
    assert visited[0] == {**broken, "error": "Page.goto: NS_ERROR_UNKNOWN_HOST"}
    assert "error" not in visited[1]
    # The run carried on past the failure, and the failed listing got its one retry at the end.
    assert session.goto_log == [broken["url"], good["url"], broken["url"]]
    assert "could not load https://www.ricardo.ch/de/a/broken-1/" in caplog.text


def _minimal_jsonld(listing_id):
    import json

    return json.dumps({"@graph": [{"@type": "Product", "sku": listing_id, "name": "x", "offers": {}}]})
