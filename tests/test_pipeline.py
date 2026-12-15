"""Whole runs against saved copies of the real 2024 tour pages."""

import json
from datetime import date

import pytest

from conftest import EVENT_PAGE, fixture, strings
from genshin_watcher.http import FetchError
from genshin_watcher.notify import DeliveryError, render_text, subject_for
from genshin_watcher.storage import StorageError, Store

STRINGS = "https://webstatic.hoyoverse.com/admin/mi18n/hk4e_global/m20240611hy392em0ow/m20240611hy392em0ow-en-us.json"


def shows(events):
    return {(e["info"]["city"], e["info"]["date"]): e for e in events if e["kind"] == "performance"}


def key_of(value):
    return next(k for k, v in strings().items() if v == value)


def test_announcement_day_sends_one_complete_email(run, outbox):
    report = run()
    assert report.errors == [] and len(outbox.sent) == 1
    events, update = outbox.sent[0]
    assert update is False
    assert [e["name"] for e in events if e["kind"] == "announcement"] == ["GENSHIN CONCERT TOUR Details Announced"]
    found = shows(events)
    assert {city for city, _ in found} == {
        "Yokohama", "Osaka", "Singapore", "Kuala Lumpur", "London", "Bangkok", "Seoul", "Jakarta", "Berlin", "Paris", "New York",
    }
    assert subject_for(events, update=False).startswith(
        "[NEW OFFICIAL GENSHIN CONCERT] GENSHIN CONCERT TOUR Details Announced — ")


def test_details_are_combined_from_official_partner_and_ticket_pages(run, outbox):
    run()
    found = shows(outbox.sent[0][0])
    berlin = found["Berlin", "2024-12-02"]
    assert berlin["info"]["venue"] == "Uber Arena"  # HoYoverse page
    assert berlin["info"]["prices"] == [{"category": "Product range", "min": 71.0, "max": 157.25, "currency": "EUR"}]
    assert berlin["info"]["ticket_url"].startswith("https://www.eventim.de/")
    seoul = found["Seoul", "2024-11-23"]
    assert seoul["info"]["prices"][0] == {"category": None, "min": 121000.0, "max": None, "currency": "KRW"}
    assert seoul["info"]["ticket_status"] == "available"


def test_every_event_carries_first_party_evidence(run, outbox):
    run()
    for event in outbox.sent[0][0]:
        assert event["verification_status"] == "VERIFIED"
        assert any(e["tier"] == 1 and "hoyo" in e["url"] for e in event["evidence"]), event["name"]


def test_range_and_single_nights_are_one_event(run, outbox):
    """HoYoverse lists "September 28 – 29"; the Japanese site lists each night."""
    run()
    found = shows(outbox.sent[0][0])
    assert [k for k in found if k[0] == "Osaka"] == [("Osaka", "2024-09-28")]
    # Each night keeps its own time.
    assert found["Osaka", "2024-09-28"]["info"]["start_times"] == ["2024-09-28 19:00", "2024-09-29 14:30"]
    assert "28 September 19:00, 29 September 14:30" in render_text(outbox.sent[0][0], date(2024, 7, 14), update=False)


def test_second_run_is_silent(run, outbox):
    run()
    for day in ("2024-07-15", "2024-07-16", "2024-08-01"):
        assert run(day).errors == []
    assert len(outbox.sent) == 1


def test_new_city_is_a_new_event_and_nothing_else_is_repeated(run, outbox, web):
    run()
    web.add(STRINGS, strings(**{key_of("Jakarta International Expo"): "Jakarta International Expo\nSydney\n"
                                "August 1, 2025\nSydney Opera House"}))
    run("2024-08-20")  # the post is out of the lookback window: the page is re-read because it is watched
    assert len(outbox.sent) == 2
    events, update = outbox.sent[1]
    assert not update and [(e["info"]["city"], e["info"]["venue"]) for e in events] == [("Sydney", "Sydney Opera House")]
    assert subject_for(events, update=False) == \
        "[NEW OFFICIAL GENSHIN CONCERT] 2024 GENSHIN CONCERT TOUR — Sydney, Australia"


def test_sold_out_sends_one_update(run, outbox, web):
    run()
    page = fixture("ticket_shop_seoul.html").replace("schema.org/InStock", "schema.org/SoldOut")
    web.add("https://www.ticketlink.co.kr/product/50870", page)
    run("2024-07-15")
    run("2024-07-16")
    assert len(outbox.sent) == 2
    events, update = outbox.sent[1]
    assert update and events[0]["info"]["city"] == "Seoul"
    assert events[0]["pending_changes"] == {"ticket_status": {"old": "available", "new": "sold_out"}}


def test_venue_change_sends_update(run, outbox, web):
    run()
    web.add(STRINGS, strings(**{key_of("The Star Theatre"): "Esplanade Concert Hall"}))
    run("2024-07-15")
    events, update = outbox.sent[1]
    assert update and events[0]["pending_changes"]["venue"] == {"old": "The Star Theatre", "new": "Esplanade Concert Hall"}


def test_temporary_loss_of_a_page_is_not_a_change(run, outbox, web):
    run()
    saved = web.pages.pop("https://www.ticketlink.co.kr/product/50870")
    run("2024-07-15")
    web.pages["https://www.ticketlink.co.kr/product/50870"] = saved
    run("2024-07-16")
    assert len(outbox.sent) == 1


def test_failed_email_is_retried_and_not_lost(run, outbox):
    outbox.error = DeliveryError("server down")
    report = run()
    assert "will retry" in report.errors[0] and outbox.sent == []
    outbox.error = None
    run("2024-07-15")
    run("2024-07-16")
    assert len(outbox.sent) == 1 and len(outbox.sent[0][0]) == 13  # 1 post, 12 shows


def test_dry_run_leaves_no_trace(run, outbox):
    report = run(dry_run=True)
    assert report.new and report.emails_sent == 0 and not run.path.exists()
    run()
    assert len(outbox.sent) == 2  # preview callback, then the real one


def test_one_broken_source_does_not_stop_the_others(run, outbox, web, registry):
    web.pages.pop("https://genshin-symphony.com/")
    web.pages.pop(registry.feeds[1]["url"].replace("{lang}", "zh-cn"))
    report = run()
    assert len(report.sources_failed) == 2 and report.errors == [] and len(outbox.sent) == 1


def test_total_feed_outage_is_an_error(run, web):
    for url in [u for u in web.pages if "getContentList" in u or "getNewsList" in u]:
        web.pages.pop(url)
    assert any("Every official news feed failed" in e for e in run().errors)


def test_changed_feed_format_is_reported_and_escalates(run, web, registry):
    url = registry.feeds[1]["url"].replace("{lang}", "zh-cn")
    web.add(url, {"data": {"items": []}})
    assert run("2024-07-14").errors == [] and run("2024-07-15").errors == []
    assert any("3 runs in a row" in e for e in run("2024-07-16").errors)


def test_partner_without_licence_notice_loses_trust(run, outbox, web):
    for feed in [u for u in web.pages if "getNewsList" in u]:
        web.add(feed, {"data": {"list": [{"post": {"post_id": "5", "subject": "Patch notes", "content": "",
                                                   "created_at": 1720861210}}]}})
    hijacked = fixture("partner_europe.html").replace("licensed by miHoYo", "hosted by CheapTix")
    web.add("https://www.genshinconcert.live/", hijacked)
    report = run()
    assert "GENSHIN CONCERT TOUR (Europe)" in report.sources_failed
    assert all(e["info"]["country"] == "Japan" for events, _ in outbox.sent for e in events)


# ---- search ----------------------------------------------------------------


def hit(url, title, text=""):
    return {"url": url, "title": title, "content": text}


def quiet(web):
    for feed in [u for u in web.pages if "getNewsList" in u]:
        web.add(feed, {"data": {"list": [{"post": {"post_id": "5", "subject": "Patch notes", "content": "",
                                                   "created_at": 1720861210}}]}})


def test_unofficial_concerts_never_cause_an_email(run, outbox, web):
    """Real listings from December 2026, including one that names HoYoverse as performer."""
    quiet(web)
    web.add("https://klconcert.com/concert/genshin-impact-symphonic-band-concert", fixture("unofficial_band_listing.html"))
    web.add("https://torontopops.com/concerts/", fixture("unofficial_orchestra_listing.html"))
    web.search_results = {"results": [
        hit("https://klconcert.com/concert/genshin-impact-symphonic-band-concert",
            "Genshin Impact (HoYoverse) Concert 2027 Malaysia — Tickets"),
        hit("https://torontopops.com/concerts/", "Concerts & Tickets", "Genshin Impact: Live Symphony concert, Massey Hall"),
        hit("https://example.org/fan", "Genshin Impact concert by a fan-made orchestra"),
        hit("https://www.hoyolab.com/article/999", "Official Genshin Concert tour 2027!!"),
    ]}
    report = run("2026-12-15", search_key="k")
    assert outbox.sent == [] and report.new == []
    assert {r["url"]: r["verdict"] for r in report.leads} == {
        "https://klconcert.com/concert/genshin-impact-symphonic-band-concert": "UNVERIFIED",
        "https://torontopops.com/concerts/": "UNVERIFIED",
        "https://example.org/fan": "REJECTED",
    }
    assert run("2026-12-16", search_key="k").leads == []  # reported once


def test_article_leads_to_unknown_official_page(run, outbox, web):
    """Trust comes from the HoYoverse page the article links to, not from the article."""
    quiet(web)
    web.pages.pop("https://www.genshinconcert.live/")
    web.add("https://news.example.com/a", f'<a href="{EVENT_PAGE}">site</a> Genshin concert in Atlantis, May 5, 2025')
    web.search_results = {"results": [hit("https://news.example.com/a", "Genshin Concert tour announced")]}
    run(search_key="k")
    found = shows(outbox.sent[0][0])
    assert ("New York", "2025-01-25") in found
    assert all("news.example.com" not in json.dumps(e) for e in found.values())


@pytest.mark.parametrize(("title", "alerts"), [("GENSHIN CONCERT 2023", 0), ("GENSHIN CONCERT", 0), ("GENSHIN CONCERT 2027", 1)])
def test_undated_official_page_needs_a_current_year(run, outbox, web, title, alerts):
    """HoYoverse keeps old concert pages online; they must not look new."""
    quiet(web)
    web.add("https://genshin.hoyoverse.com/concert", f"<title>{title}</title><body>{title}</body>")
    web.search_results = {"results": [hit("https://genshin.hoyoverse.com/concert", title)]}
    run("2026-12-15", search_key="k")
    run("2026-12-16", search_key="k")
    assert len(outbox.sent) == alerts


def test_partner_section_for_a_new_tour_is_followed(run, outbox, web):
    quiet(web)
    web.add("https://genshin-symphony.com/", '<title>原神 Symphony</title>Copyright miHoYo <a href="/gc2027/">2027</a>')
    web.add("https://genshin-symphony.com/gc2027/", fixture("partner_japan_2024.html").replace("2024年", "2027年"))
    run("2026-12-15")
    assert {c for c, _ in shows(outbox.sent[0][0])} == {"Yokohama", "Osaka"}


def test_search_failure_is_reported_but_harmless(run, outbox, web):
    web.search_results = FetchError("HTTP 432 from https://api.tavily.com/search")
    report = run(search_key="k")
    assert len(web.queries) == 1  # quota used up: stop asking
    assert "Web search (Tavily)" in report.sources_failed and len(outbox.sent) == 1


def test_malformed_search_response(run, outbox, web):
    web.search_results = {"unexpected": True}
    assert "Web search (Tavily)" in run(search_key="k").sources_failed
    assert len(outbox.sent) == 1


# ---- state -----------------------------------------------------------------


def test_damaged_database_recovers_from_backup(run, outbox):
    run()
    run.path.write_text("{ broken")
    run("2024-07-15")
    assert len(outbox.sent) == 1


def test_damaged_database_and_backup_stop_the_run(run, outbox):
    run()
    run.path.write_text("{ broken")
    run.path.with_suffix(".backup.json").write_text("")
    with pytest.raises(StorageError):
        run("2024-07-15")
    assert len(outbox.sent) == 1


def test_parallel_run_is_refused(run):
    with Store(run.path).lock(), pytest.raises(StorageError, match="Another run"):
        run()


def test_database_has_the_required_fields_and_no_addresses(run):
    run()
    text = run.path.read_text()
    state = json.loads(text)
    assert "@" not in text
    for event in state["events"].values():
        for key in ("name", "info", "source_urls", "evidence", "first_discovered_at", "last_checked_at",
                    "last_notified_at", "notification_status"):
            assert event[key]
