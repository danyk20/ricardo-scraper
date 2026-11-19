import pytest

from ricardo_scraper import BASE_URL, scrape


def _url(query, page, locale="de"):
    return f"{BASE_URL}/{locale}/s/{query}?page={page}"


def test_scrape_rejects_price_from_greater_than_price_to(fake_session_factory):
    session = fake_session_factory()
    with pytest.raises(ValueError, match="price_from"):
        scrape("laptop", price_from=200, price_to=100, session=session)
    assert session.goto_log == []  # validated before any navigation


def test_scrape_rejects_category_without_detail(fake_session_factory):
    session = fake_session_factory()
    with pytest.raises(ValueError, match="detail=True"):
        scrape("laptop", category="39272", detail=False, session=session)
    assert session.goto_log == []


def test_scrape_full_happy_path_with_price_filter_and_detail(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    cheap = summary_item_factory(listing_id="1", title="Cheap laptop", price=50.0, slug="cheap-laptop")
    mid = summary_item_factory(listing_id="2", title="Mid laptop", price=150.0, slug="mid-laptop")
    expensive = summary_item_factory(listing_id="3", title="Pricey laptop", price=999.0, slug="pricey-laptop")

    detail_url_mid = f"{BASE_URL}/de/a/mid-laptop-2/"
    detail_url_cheap = f"{BASE_URL}/de/a/cheap-laptop-1/"

    session = fake_session_factory(
        search_responses={
            _url("laptop", 1): [cheap, mid, expensive],
            _url("laptop", 2): [],
        },
        detail_responses={
            detail_url_cheap: product_jsonld_factory(listing_id="1", title="Cheap laptop", price=50.0),
            detail_url_mid: product_jsonld_factory(listing_id="2", title="Mid laptop", price=150.0),
        },
    )

    result = scrape("laptop", price_from=40, price_to=500, verbose=False, session=session)

    assert result.query == "laptop"
    assert result.total_elements == 3  # pre-filter search count
    assert [item["id"] for item in result.listings] == ["1", "2"]
    # rows sorted by price ascending
    assert [row["id"] for row in result.rows] == ["1", "2"]
    assert session.closed is False  # caller-provided session is not closed by scrape()


def test_scrape_no_detail_returns_summary_shape_only(fake_session_factory, summary_item_factory, no_sleep):
    session = fake_session_factory(search_responses={_url("laptop", 1): [summary_item_factory(listing_id="1")]})

    result = scrape("laptop", detail=False, verbose=False, session=session)

    assert result.total_elements == 1
    assert result.listings[0]["id"] == "1"
    assert "image" in result.listings[0]
    assert "description" not in result.listings[0]
    # Only search-page navigations happened (page 1 with a result, page 2
    # confirming there's nothing more) -- no detail-page URL was ever visited.
    assert session.goto_log == [_url("laptop", 1), _url("laptop", 2)]


def test_scrape_category_filter_applied_after_detail(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    a = summary_item_factory(listing_id="1", slug="a")
    b = summary_item_factory(listing_id="2", slug="b")
    url_a = f"{BASE_URL}/de/a/a-1/"
    url_b = f"{BASE_URL}/de/a/b-2/"

    session = fake_session_factory(
        search_responses={_url("laptop", 1): [a, b]},
        detail_responses={
            url_a: product_jsonld_factory(listing_id="1", categories=["notebooks-39272", "de"]),
            url_b: product_jsonld_factory(listing_id="2", categories=["phones-12345", "de"]),
        },
    )

    result = scrape("laptop", category="39272", verbose=False, session=session)

    assert [item["id"] for item in result.listings] == ["1"]


def test_scrape_category_filter_keeps_listings_deeper_than_their_breadcrumbs(
    monkeypatch, fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    monkeypatch.setattr(
        "ricardo_scraper._CATEGORY_PARENTS",
        {1: ("root-1", None), 2: ("mid-2", 1), 3: ("lower-3", 2), 4: ("leaf-4", 3), 9: ("other-9", None)},
    )
    deep = summary_item_factory(listing_id="1", slug="a")
    elsewhere = summary_item_factory(listing_id="2", slug="b")
    session = fake_session_factory(
        search_responses={_url("laptop", 1): [deep, elsewhere]},
        detail_responses={
            # Breadcrumbs stop 3 levels up, as on ricardo.ch -- the root "1" is missing.
            f"{BASE_URL}/de/a/a-1/": product_jsonld_factory(
                listing_id="1", categories=["leaf-4", "lower-3", "mid-2", "de"]
            ),
            f"{BASE_URL}/de/a/b-2/": product_jsonld_factory(listing_id="2", categories=["other-9", "de"]),
        },
    )

    result = scrape("laptop", category="1", verbose=False, session=session)

    assert [item["id"] for item in result.listings] == ["1"]
    # Matching uses the rebuilt ancestry, but the output keeps ricardo.ch's own breadcrumbs.
    assert result.listings[0]["categories"] == ["leaf-4", "lower-3", "mid-2", "de"]


def test_scrape_verbose_logs_progress_through_every_stage(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep
):
    item = summary_item_factory(listing_id="1", price=50.0, slug="a")
    detail_url = f"{BASE_URL}/de/a/a-1/"
    session = fake_session_factory(
        search_responses={_url("laptop", 1): [item]},
        detail_responses={detail_url: product_jsonld_factory(listing_id="1", categories=["notebooks-39272"])},
    )

    result = scrape("laptop", price_from=1, category="39272", verbose=True, session=session)

    assert result.total_elements == 1


def test_scrape_owns_and_closes_a_session_it_creates(monkeypatch, fake_session_factory, summary_item_factory, no_sleep):
    fake = fake_session_factory(search_responses={_url("laptop", 1): [summary_item_factory(listing_id="1")]})
    monkeypatch.setattr("ricardo_scraper.BrowserSession", lambda headless=True: fake)

    scrape("laptop", detail=False, verbose=False)

    assert fake.closed is True


def test_scrape_reports_listings_that_failed_to_load_in_the_json(
    fake_session_factory, summary_item_factory, product_jsonld_factory, no_sleep, tmp_path, caplog
):
    import json

    from playwright.sync_api import Error as PlaywrightError

    good = summary_item_factory(listing_id="1", slug="a")
    broken = summary_item_factory(listing_id="2", slug="b")
    other_category = summary_item_factory(listing_id="3", slug="c")
    session = fake_session_factory(
        search_responses={_url("laptop", 1): [good, broken, other_category]},
        detail_responses={
            f"{BASE_URL}/de/a/a-1/": product_jsonld_factory(listing_id="1", categories=["notebooks-39272", "de"]),
            f"{BASE_URL}/de/a/c-3/": product_jsonld_factory(listing_id="3", categories=["phones-12345", "de"]),
        },
        goto_errors={f"{BASE_URL}/de/a/b-2/": PlaywrightError("Page.goto: NS_ERROR_UNKNOWN_HOST")},
    )

    result = scrape("laptop", category="39272", verbose=False, session=session)

    # The failed listing has no categories to filter on, so it's kept (with its error), not silently dropped.
    assert [item["id"] for item in result.listings] == ["1", "2"]
    assert result.listings[1]["error"] == "Page.goto: NS_ERROR_UNKNOWN_HOST"
    assert result.listings[1]["url"] == f"{BASE_URL}/de/a/b-2/"
    assert "1/3 listings could not be loaded" in caplog.text

    result.to_json(str(tmp_path / "out.json"))
    saved = json.loads((tmp_path / "out.json").read_text())
    assert [item.get("error") for item in saved] == [None, "Page.goto: NS_ERROR_UNKNOWN_HOST"]
    assert {row["id"]: row.get("error") for row in result.rows}["2"] == "Page.goto: NS_ERROR_UNKNOWN_HOST"
