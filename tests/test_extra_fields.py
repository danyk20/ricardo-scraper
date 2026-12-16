import json

from ricardo_scraper import _extract_extra_fields, _parse_flight_stream, extract_next_data

DETAIL_URL = "https://www.ricardo.ch/de/a/test-laptop-1234567890/"


def test_extract_next_data_found_immediately(fake_session_factory, next_data_factory):
    session = fake_session_factory(next_data_responses={DETAIL_URL: next_data_factory()})
    session.goto(DETAIL_URL)

    data = extract_next_data(session)

    assert data["props"]["pageProps"]["article"]["offer"]["city"] == "Zürich"


def test_extract_next_data_retries_then_succeeds(fake_session_factory, next_data_factory):
    calls = {"n": 0}
    session = fake_session_factory(next_data_responses={DETAIL_URL: next_data_factory()})
    session.goto(DETAIL_URL)
    original_evaluate = session.evaluate

    def flaky_evaluate(js):
        calls["n"] += 1
        if calls["n"] < 2:
            return None
        return original_evaluate(js)

    session.evaluate = flaky_evaluate

    data = extract_next_data(session, attempts=5, retry_wait_ms=0)

    assert data is not None
    assert calls["n"] == 2


def test_extract_next_data_missing_returns_none(fake_session_factory):
    session = fake_session_factory(next_data_responses={DETAIL_URL: None})
    session.goto(DETAIL_URL)

    assert extract_next_data(session, attempts=1) is None


def test_extract_next_data_malformed_json_returns_none(fake_session_factory):
    session = fake_session_factory(next_data_responses={DETAIL_URL: "{not valid json"})
    session.goto(DETAIL_URL)

    assert extract_next_data(session, attempts=1) is None


def test_extract_extra_fields_none_input_returns_defaults():
    extra = _extract_extra_fields(None)

    assert extra == {
        "location_city": None,
        "location_zip": None,
        "seller_rating_score": None,
        "seller_ratings_count": None,
        "delivery_options": [],
        "questions_and_answers": [],
        "attributes": {},
    }


def test_extract_extra_fields_full_shape(next_data_factory):
    next_data = json.loads(
        next_data_factory(
            location_city="Biberist",
            location_zip="4562",
            seller_score=0.9894,
            seller_ratings_count=481,
            delivery_options=(("parcel_b_10kg", 1200, False), ("get_by_buyer", 0, False)),
            questions_and_answers=(("Kann ich abholen?", "Ja, klar.", "2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z"),),
        )
    )

    extra = _extract_extra_fields(next_data)

    assert extra["location_city"] == "Biberist"
    assert extra["location_zip"] == "4562"
    assert extra["seller_rating_score"] == 98.94
    assert extra["seller_ratings_count"] == 481
    assert extra["delivery_options"] == [
        {"id": "parcel_b_10kg", "price": 12.0, "cumulative": False},
        {"id": "get_by_buyer", "price": 0.0, "cumulative": False},
    ]
    assert extra["questions_and_answers"] == [
        {
            "question": "Kann ich abholen?",
            "question_date": "2026-06-01T00:00:00Z",
            "answer": "Ja, klar.",
            "answer_date": "2026-06-02T00:00:00Z",
        }
    ]
    assert extra["attributes"] == {
        "auto_first_registration_year": "2018",
        "auto_mileage": "93'500 km",
        "auto_gear_type": "Automat",
        "color": "Weiss",
        "car_brand": "Tesla",
        "car_model": "Model X",
    }
    assert extra["article_status"] == "active"
    assert extra["article_conditionKey"] == "used"
    assert extra["article_categoryId"] == 39272
    assert "article_feedbackState" not in extra
    assert "feedbackState" not in extra


def test_extract_extra_fields_attributes_multi_value_joined(next_data_factory):
    next_data = json.loads(
        next_data_factory(attributes=(("vehicle_classification", "Fahrzeug-Klassierung", ("Standard", "Premium")),))
    )

    extra = _extract_extra_fields(next_data)

    assert extra["attributes"] == {"vehicle_classification": "Standard; Premium"}


def test_extract_extra_fields_missing_attributes_degrades_gracefully():
    next_data = {"props": {"pageProps": {"article": {"offer": {"city": "Bern"}}}}}

    extra = _extract_extra_fields(next_data)

    assert extra["attributes"] == {}


def test_extract_extra_fields_attributes_are_category_agnostic(next_data_factory):
    """attributes/article_* aren't hardcoded to car listings -- any
    category's own attribute keys (phone specs here, a bike's frame size
    elsewhere, etc.) flow through generically."""
    next_data = json.loads(
        next_data_factory(
            attributes=(
                ("phone_storage", "Speicher", ("256 GB",)),
                ("phone_os", "Betriebssystem", ("iOS",)),
                ("phone_screen_size", "Bildschirmgrösse", ('6.1"',)),
            ),
            status="active",
            condition_key="new",
            category_id=12345,
        )
    )

    extra = _extract_extra_fields(next_data)

    assert extra["attributes"] == {
        "phone_storage": "256 GB",
        "phone_os": "iOS",
        "phone_screen_size": '6.1"',
    }
    assert extra["article_categoryId"] == 12345
    assert extra["article_conditionKey"] == "new"


def test_extract_extra_fields_no_seller_rating_yet(next_data_factory):
    """A seller with zero ratings has score=None (not 0) on real pages."""
    next_data = json.loads(next_data_factory(seller_score=None, seller_ratings_count=0))

    extra = _extract_extra_fields(next_data)

    assert extra["seller_rating_score"] is None
    assert extra["seller_ratings_count"] == 0


def test_extract_extra_fields_no_questions_yet(next_data_factory):
    next_data = json.loads(next_data_factory(questions_and_answers=()))

    extra = _extract_extra_fields(next_data)

    assert extra["questions_and_answers"] == []


def test_extract_extra_fields_unanswered_question(next_data_factory):
    next_data = json.loads(
        next_data_factory(questions_and_answers=(("Still available?", None, "2026-06-01T00:00:00Z", None),))
    )

    extra = _extract_extra_fields(next_data)

    assert extra["questions_and_answers"] == [
        {"question": "Still available?", "question_date": "2026-06-01T00:00:00Z", "answer": None, "answer_date": None}
    ]


def test_extract_extra_fields_missing_article_key_degrades_gracefully():
    extra = _extract_extra_fields({"props": {"pageProps": {}}})

    assert extra["location_city"] is None
    assert extra["delivery_options"] == []


def test_extract_extra_fields_missing_dehydrated_state_degrades_gracefully():
    next_data = {"props": {"pageProps": {"article": {"offer": {"city": "Bern"}}}}}

    extra = _extract_extra_fields(next_data)

    assert extra["location_city"] == "Bern"
    assert extra["questions_and_answers"] == []


def _flight_stream(props, text_rows=()):
    """A flight stream in the shape seen live: text rows (id:T<hex byte length>,text)
    with no separator after them, then a component row holding the props."""
    rows = "".join(f"{row_id}:T{len(text.encode()):x},{text}" for row_id, text in text_rows)
    component = json.dumps(["$", "$L36", None, props], ensure_ascii=False, separators=(",", ":"))
    return f'1:"$Sreact.fragment"\n{rows}a:{component}\n'


def test_extract_next_data_reads_the_flight_stream(fake_session_factory, next_data_factory):
    page_props = json.loads(next_data_factory(location_city="Zürich"))["props"]["pageProps"]
    session = fake_session_factory(next_data_responses={DETAIL_URL: _flight_stream(page_props)})
    session.goto(DETAIL_URL)

    data = extract_next_data(session, attempts=1)

    assert data == {"props": {"pageProps": page_props}}
    extra = _extract_extra_fields(data)
    assert extra["location_city"] == "Zürich"
    assert extra["questions_and_answers"][0]["question"] == "Does it still work?"


def test_flight_references_are_resolved(fake_session_factory):
    text = "<p>Schönes Velo – 5€</p>"
    article = {
        "offer": {"city": "Bern", "note": "$undefined"},
        "deliveryOptions": [{"id": "parcel"}],
        "html": "$37",
        "money": "$$5",
        "date": "$D2026-12-01T00:00:00.000Z",
        "delivery": "$a:3:props:article:deliveryOptions:0",
        "bad_path": "$a:3:props:article:deliveryOptions:9",
        "missing_row": "$99",
        "other": "$Lsomething",
    }
    stream = _flight_stream({"article": article}, text_rows=[("37", text)])
    session = fake_session_factory(next_data_responses={DETAIL_URL: stream})
    session.goto(DETAIL_URL)

    resolved = extract_next_data(session, attempts=1)["props"]["pageProps"]["article"]

    assert resolved == {
        "offer": {"city": "Bern", "note": None},
        "deliveryOptions": [{"id": "parcel"}],
        "html": text,
        "money": "$5",
        "date": "2026-12-01T00:00:00.000Z",
        "delivery": {"id": "parcel"},
        "bad_path": "$a:3:props:article:deliveryOptions:9",
        "missing_row": "$99",
        "other": "$Lsomething",
    }


def test_truncated_flight_stream_returns_none(fake_session_factory):
    session = fake_session_factory(next_data_responses={DETAIL_URL: '1:"x"\na:["$",{"article":{"offer":'})
    session.goto(DETAIL_URL)
    assert extract_next_data(session, attempts=1) is None


def test_flight_text_row_declared_longer_than_the_stream_does_not_raise():
    assert _parse_flight_stream('37:Tfff,short{"article":{"html":"$37"}}')["props"]["pageProps"]["article"]["html"]
