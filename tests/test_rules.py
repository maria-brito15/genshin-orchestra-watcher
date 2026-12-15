"""Classification, trust, extraction and tracking rules in isolation."""

import json
from datetime import UTC, date, datetime

import pytest

from conftest import ROOT, fixture
from genshin_watcher import tracker
from genshin_watcher.config import ConfigError, email_settings, load_registry
from genshin_watcher.documents import build_event_page, parse_html
from genshin_watcher.extraction import blank_info, extract_performances, find_dates, find_prices, find_times
from genshin_watcher.models import Candidate, Document, Evidence, Tier, Trust
from genshin_watcher.relevance import classify_official_post
from genshin_watcher.verification import Verifier, canonical

# ---- official posts ----------------------------------------------------------


@pytest.mark.parametrize("row", json.loads(fixture("official_titles.json")), ids=lambda r: f"{r['lang']}-{r['id']}")
def test_real_official_titles(row):
    """437 real titles in 10 feeds. The expected values were reviewed by hand."""
    assert classify_official_post(row["title"], "", ("HoYoFair",)) == row["expected"]


@pytest.mark.parametrize(("title", "expected"), [
    ("GENSHIN CONCERT TOUR 2027: New Dates Announced", "announcement"),
    ("原神オーケストラコンサート2027 開催決定！", "announcement"),
    ("원신 콘서트 2027 서울 공연 안내", "announcement"),
    ("原神交响音乐会2027巡演信息公开", "announcement"),
    ("Snezhnaya Live Symphony Performance | Genshin Impact", "unrelated"),
    ('Character Trailer - "Escoffier: A Gastronomic Symphony"', "unrelated"),
    ("HoYoFair Fan Concert 2027 Tickets", "noise"),
    ("Genshin Concert Tickets Raffle", "noise"),
    ("GENSHIN CONCERT 2027 Teaser", "followup"),
])
def test_post_wording(title, expected):
    assert classify_official_post(title, "", ("HoYoFair",)) == expected


# ---- trust -------------------------------------------------------------------


@pytest.fixture
def verifier(registry):
    return Verifier(registry)


def page(url, text="Genshin Concert", title="Genshin Concert Tour"):
    return Document(url, title, text)


@pytest.mark.parametrize("url", [
    "https://hoyoverse.com.evil.example/concert", "https://nothoyoverse.com/concert", "https://evil.example/hoyoverse.com",
    "http://act.hoyoverse.com/x", "https://www.hoyolab.com/article/1", "https://hoyoverse-concert.com/",
])
def test_lookalike_hosts_are_not_trusted(verifier, url):
    text = "Official Genshin Concert, licensed by miHoYo. © HoYoverse"
    assert verifier.assess(page(url, text)).tier == Tier.UNTRUSTED


def test_trust_tiers(verifier):
    first = verifier.assess(page("https://act.hoyoverse.com/x"))
    assert first.tier == Tier.FIRST_PARTY
    linked = verifier.assess(page("https://tickets.example/genshin"), first, "https://act.hoyoverse.com/x")
    assert linked.tier == Tier.LINKED and linked.evidence[0].tier == 1
    # Trust stops here: a page linked by a merely linked page gets none.
    assert verifier.assess(page("https://other.example/"), linked, "https://tickets.example/genshin").tier == Tier.UNTRUSTED


def test_partner_scope_is_respected(registry):
    partner = {**registry.partners[0], "scope": "shared.example/genshin", "requires": ["miHoYo"]}
    v = Verifier(type(registry)(**{**registry.__dict__, "partners": (partner,)}))
    assert v.partner_for("https://shared.example/genshin/2027")
    assert not v.partner_for("https://shared.example/genshin-fan-show")
    assert not v.partner_for("https://shared.example/other")


def test_other_hoyoverse_concerts_and_hoyofair_are_skipped(verifier):
    assert not verifier.is_official_concert_page(page("https://act.hoyoverse.com/s", "Concert", "Honkai: Star Rail Concert"))
    assert not verifier.is_official_concert_page(page("https://act.hoyoverse.com/f", "Genshin concert", "HoYoFair Concert"))


def test_ticket_shop_text_is_not_mined(verifier, gazetteer):
    """Other shows on a ticket page must not become Genshin events."""
    trust = Trust(Tier.LINKED, [Evidence(1, "x", "https://act.hoyoverse.com/x")], direct=True)
    doc = page("https://www.eventim.de/x", "miHoYo\nBerlin\nMarch 3, 2027\nUber Arena\nOther Band")
    assert not verifier.may_read_text(doc, trust)
    assert extract_performances(doc, gazetteer, date(2026, 1, 1), use_text=False) == []


@pytest.mark.parametrize("text", [
    "A tribute to Genshin Impact", "Unofficial Genshin concert", "music inspired by Genshin Impact", "非官方 原神 音乐会",
])
def test_self_declared_unofficial(verifier, text):
    assert verifier.judge_lead(text)[0] == "REJECTED"


def test_unproven_listing_is_unverified(verifier):
    assert verifier.judge_lead("Official Genshin Impact Concert by HoYoverse")[0] == "UNVERIFIED"


def test_canonical_ignores_tracking():
    assert canonical("https://Example.com/a?ima=2154&utm_source=x&id=3#top") == "https://example.com/a?id=3"


# ---- extraction --------------------------------------------------------------


def test_real_2023_page_all_twelve_cities_and_no_sale_dates(gazetteer):
    """The page also lists ticket-sale dates; none of them may become a show."""
    doc = build_event_page("https://act.hoyoverse.com/x", "t", fixture("event_page_2023_config.js"),
                           json.loads(fixture("event_page_2023_strings.json")))
    found = extract_performances(doc, gazetteer, date(2023, 8, 24))
    assert {(i["city"], i["date"], i["end_date"]) for i in found} == {
        ("Singapore", "2023-10-02", "2023-10-03"), ("Kuala Lumpur", "2023-10-07", None),
        ("Guadalajara", "2023-10-13", None), ("Boston", "2023-10-28", None), ("Osaka", "2023-11-04", None),
        ("Seoul", "2023-11-11", "2023-11-12"), ("Los Angeles", "2023-11-19", None), ("Yokohama", "2023-11-25", None),
        ("Chicago", "2024-01-07", None), ("London", "2024-01-11", None), ("New York", "2024-01-13", None),
        ("Düsseldorf", "2024-01-20", None),
    }


def test_layout_with_city_after_date(gazetteer):
    doc = parse_html(fixture("partner_americas.html"), "https://www.genshinconcert.com/")
    found = {i["date"]: i for i in extract_performances(doc, gazetteer, date(2023, 9, 1))}
    assert {d: i["city"] for d, i in found.items()} == {
        "2023-10-13": "Guadalajara", "2023-10-28": "Boston", "2023-11-19": "Los Angeles", "2024-01-07": "Chicago",
        "2024-01-11": "London", "2024-01-13": "New York", "2024-01-20": "Düsseldorf",
    }
    assert found["2023-10-28"]["venue"] == "Symphony Hall" and found["2023-10-28"]["ticket_status"] == "sold_out"


def test_japanese_page(gazetteer):
    doc = parse_html(fixture("partner_japan_2024.html"), "https://genshin-symphony.com/gc2024/")
    found = extract_performances(doc, gazetteer, date(2024, 7, 14))
    assert [(i["city"], i["date"], i["start_times"]) for i in found] == [
        ("Yokohama", "2024-09-05", ["19:00"]), ("Osaka", "2024-09-28", ["19:00"]), ("Osaka", "2024-09-29", ["14:30"]),
    ]
    assert found[0]["prices"][0] == {"category": "S席", "min": 13000.0, "max": None, "currency": "JPY"}


def test_merchandise_notice_is_not_a_show(gazetteer):
    """From a real goods page: the notice date must not become a concert."""
    text = "2024.09.26\n大阪公演 会場物販についてのご案内\n・9/29(日)グランキューブ大阪 大ホール ロビーにて"
    doc = Document("https://genshin-symphony.com/gc2024/goods", "GENSHIN CONCERT", text)
    assert extract_performances(doc, gazetteer, date(2024, 7, 14)) == []


def test_past_shows_are_ignored(gazetteer):
    doc = parse_html(fixture("partner_europe.html"), "https://www.genshinconcert.live/")
    assert extract_performances(doc, gazetteer, date(2026, 12, 15)) == []


def test_missing_ticket_information_stays_empty(gazetteer):
    info = extract_performances(Document("https://x.example/", "Genshin Concert", "Berlin\n3 March 2027\nUber Arena"),
                                gazetteer, date(2026, 12, 1))[0]
    assert (info["city"], info["venue"], info["timezone"]) == ("Berlin", "Uber Arena", "Europe/Berlin")
    for field in ("prices", "ticket_status", "ticket_url", "sale_date", "presale_date", "start_times", "address"):
        assert info[field] is None


def test_sale_and_presale_dates(gazetteer):
    text = ("Paris\n8 décembre 2027\nZénith Paris\nPresale: 1 July 2027\nTicket sales: 5 July 2027 | 12:00 CET\n"
            "Prices: 87,30 € - 131,30 €")
    info, = extract_performances(Document("https://x.example/", "Genshin Concert", text), gazetteer, date(2027, 6, 1))
    assert (info["date"], info["presale_date"], info["sale_date"], info["sale_note"], info["ticket_status"]) == \
        ("2027-12-08", "2027-07-01", "2027-07-05", "12:00 CET", "not_yet_available")
    assert info["start_times"] is None


def test_structured_data_in_utc_becomes_local_time(gazetteer):
    event = {"@type": "MusicEvent", "name": "Genshin Concert Tour", "startDate": "2027-01-10T03:30:00Z",
             "location": {"name": "Peacock Theater", "address": {"addressLocality": "Los Angeles", "streetAddress": "777 Chick"}},
             "offers": [{"price": "60", "priceCurrency": "USD", "availability": "SoldOut"},
                        {"price": "90", "priceCurrency": "USD", "availability": "InStock"}]}
    info, = extract_performances(Document("https://x.example/", "t", "", jsonld=[event]), gazetteer, date(2026, 12, 1))
    assert (info["date"], info["start_times"], info["timezone"]) == ("2027-01-09", ["19:30"], "America/Los_Angeles")
    assert info["ticket_status"] == "available" and info["address"] == "777 Chick, Los Angeles"


@pytest.mark.parametrize(("text", "start", "end"), [
    ("September 28 – 29, 2024", "2024-09-28", "2024-09-29"),
    ("November 11 – November 12, 2023", "2023-11-11", "2023-11-12"),
    ("December 31 – January 1, 2027", "2026-12-31", "2027-01-01"),
    ("2nd\nDEC 2024", "2024-12-02", None),
    ("8 de diciembre de 2024", "2024-12-08", None),
    ("3. März 2027", "2027-03-03", None),
    ("2024年9月5日(木) , 6日(金)", "2024-09-05", "2024-09-06"),
    ("2024년 11월 23일", "2024-11-23", None),
    ("2027.1.9", "2027-01-09", None),
])
def test_date_formats(text, start, end):
    hit, = find_dates(text)
    assert (hit.start.isoformat(), hit.end and hit.end.isoformat()) == (start, end)


@pytest.mark.parametrize("text", ["February 30, 2027", "version 2027.1", "Level 20 2024"])
def test_not_dates(text):
    assert find_dates(text) == []


@pytest.mark.parametrize(("text", "country", "expected"), [
    ("From $90", "CA", (90.0, None, "CAD")), ("¥13,000", "JP", (13000.0, None, "JPY")), ("¥580", "CN", (580.0, None, "CNY")),
    ("86,50-129,75 £", "GB", (86.5, 129.75, "GBP")), ("121,000원", "KR", (121000.0, None, "KRW")),
    ("R$ 1.250,00", "BR", (1250.0, None, "BRL")), ("S$148 - S$268", "SG", (148.0, 268.0, "SGD")),
])
def test_prices_keep_currency(text, country, expected):
    price, = find_prices(text, country)
    assert (price["min"], price["max"], price["currency"]) == expected


def test_ambiguous_dollar_is_dropped():
    assert find_prices("From $90", None) == []


def test_times():
    assert find_times("17:30開場／19:00開演") == ["19:00"]
    assert find_times("7:30 PM") == ["19:30"]
    assert find_times("Business hours: Monday-Friday, 9AM-5PM BST") == []


# ---- tracking ----------------------------------------------------------------

NOW = datetime(2026, 12, 15, 20, tzinfo=UTC)


def show(url="https://a.example/", tier=2, **info):
    return Candidate("performance", "Genshin Concert", tier, url,
                     {**blank_info(), "date": "2027-03-03", "city": "Berlin", "venue": "Uber Arena", **info})


def stored(*candidates):
    events = {}
    for c in candidates:
        tracker.record_performance(events, c, NOW)
    return events


def test_same_show_from_two_sources_is_one_event():
    events = stored(show(), show("https://b.example/", 3, venue="ウーバー・アレーナ", ticket_url="https://t.example/1"))
    event, = events.values()
    assert event["info"]["venue"] == "Uber Arena" and event["info"]["ticket_url"] == "https://t.example/1"
    assert event["source_urls"] == ["https://a.example/", "https://b.example/"]


def test_event_ids_are_stable():
    assert list(stored(show())) == list(stored(show(venue="Somewhere else")))


def test_other_date_or_city_is_another_event():
    assert len(stored(show(), show(date="2027-03-04"), show(city="Paris"))) == 3


def change(events, **info):
    tracker.mark_sent(events, list(events), NOW)
    tracker.record_performance(events, show(**info), NOW)
    return next(iter(events.values()))["pending_changes"]


def test_weaker_source_cannot_overrule():
    assert change(stored(show(ticket_status="sold_out")), url="https://b.example/", tier=3, ticket_status="available") == {}


def test_cosmetic_changes_are_silent():
    events = stored(show(ticket_url="https://t.example/a?ima=1"))
    assert change(events, venue="UBER  ARENA", ticket_url="https://t.example/a?ima=2", address="Platz 1") == {}


def test_change_and_revert_cancels_out():
    events = stored(show(ticket_status="available"))
    assert change(events, ticket_status="sold_out")
    tracker.record_performance(events, show(ticket_status="available"), NOW)
    assert next(iter(events.values()))["pending_changes"] == {}


def test_published_prices_are_an_update():
    price = [{"category": None, "min": 80.0, "max": None, "currency": "EUR"}]
    assert change(stored(show()), prices=price) == {"prices": {"old": None, "new": price}}


def announce(url, title, day, followup=False):
    info = {**blank_info(), "announcement_date": day, "announcement_url": url}
    return Candidate("announcement", title, 1, url, info, followup=followup)


def test_announcement_rules():
    events = {}
    add = lambda *a, **k: tracker.record_announcement(events, announce(*a, **k), NOW)  # noqa: E731
    assert add("https://genshin.hoyoverse.com/1", "Genshin Concert 2027", "2026-12-01") == "new"
    assert add("https://genshin.hoyoverse.com/1", "Genshin Concert 2027", "2026-12-01") == "merged"
    assert add("https://www.hoyolab.com/article/7", "Concert tour details", "2026-12-02") == "merged"
    assert add("https://genshin.hoyoverse.com/2", "Concert teaser", "2026-12-20", followup=True) == "follow-up"
    assert add("https://genshin.hoyoverse.com/3", "Concert tour: second leg", "2026-12-22") == "new"


def test_ended_events_are_not_announced_late():
    events = stored(show())
    assert tracker.pending_new(events, date(2027, 3, 4)) == []


# ---- configuration -----------------------------------------------------------

ENV = {"EMAIL_HOST": "smtp.gmail.com", "EMAIL_USER": "me@example.com", "EMAIL_PASSWORD": "abcd efgh", "EMAIL_TO": "a@x.org, b@x.org"}


def test_email_settings():
    s = email_settings(ENV)
    assert (s.port, s.password, s.sender, s.recipients) == (587, "abcdefgh", "me@example.com", ("a@x.org", "b@x.org"))
    assert "abcd" not in repr(s) and "x.org" not in repr(s)


@pytest.mark.parametrize("change", [{"EMAIL_TO": ""}, {"EMAIL_PORT": "abc"}, {"EMAIL_TO": "nobody"}])
def test_bad_email_settings(change):
    with pytest.raises(ConfigError):
        email_settings({**ENV, **change})


def test_registry_rejects_partner_without_first_party_evidence(tmp_path):
    text = (ROOT / "config" / "sources.toml").read_text().replace(
        'evidence_url = "https://act.hoyoverse.com', 'evidence_url = "https://blog.example', 1)
    (tmp_path / "s.toml").write_text(text)
    with pytest.raises(ConfigError, match="first-party"):
        load_registry(tmp_path / "s.toml")
