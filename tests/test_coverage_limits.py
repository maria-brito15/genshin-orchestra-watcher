"""Unverified email, failure alarms and the browser for JavaScript pages."""

import dataclasses
import json
from datetime import date

import pytest

from conftest import EVENT_PAGE, fixture
from genshin_watcher import browser, notify
from genshin_watcher.config import ConfigError, EmailSettings, load_registry
from genshin_watcher.documents import parse_html
from genshin_watcher.extraction import extract_performances
from genshin_watcher.http import FetchError, Response, UnsafeURL
from genshin_watcher.models import Evidence, Tier, Trust
from genshin_watcher.notify import DeliveryError
from genshin_watcher.pipeline import Monitor
from genshin_watcher.verification import Verifier
from test_pipeline import hit, quiet

FAN = hit("https://example.org/fan", "Genshin Impact concert by a fan-made orchestra")
PLAIN = hit("https://a.example.com/x", "Genshin Impact concert in Lisbon")
CLAIM = hit("https://b.example.com/y", "Genshin Impact concert in Porto")
POST = hit("https://x.com/GenshinImpact/status/1", "GENSHIN CONCERT returns, Genshin Impact")


class Leads:
    def __init__(self):
        self.sent, self.error = [], None

    def __call__(self, leads):
        if self.error:
            raise self.error
        self.sent.append(json.loads(json.dumps(leads)))


@pytest.fixture
def leads():
    return Leads()


@pytest.fixture
def searching(run, web, leads):
    quiet(web)
    web.add(PLAIN["url"], "<body>We are not affiliated with any artist</body>")
    web.add(CLAIM["url"], "<body>Officially licensed by HoYoverse</body>")
    web.search_results = {"results": [FAN, PLAIN, CLAIM, POST]}
    return lambda day="2026-12-15", **kw: run(day, search_key="k", deliver_leads=leads, **kw)


# ---- unverified email --------------------------------------------------------


def test_unverified_finds_are_sent_once_and_apart_from_official_alerts(searching, leads, outbox):
    report = searching()
    assert outbox.sent == [] and report.new == [] and report.emails_sent == 1
    assert {r["url"] for r in leads.sent[0]} == {PLAIN["url"], CLAIM["url"], POST["url"]}  # not the fan concert
    searching("2026-12-16")
    assert len(leads.sent) == 1


def test_good_signs_come_first_but_stay_unverified(searching, leads):
    searching()
    assert leads.sent[0][-1]["url"] == PLAIN["url"]
    assert leads.sent[0][-1]["signals"] == ['Caution, page says "not affiliated"']
    assert {r["verdict"] for r in leads.sent[0]} == {"UNVERIFIED"}


def test_at_most_one_unverified_email_a_day(searching, leads, web):
    searching()
    web.search_results = {"results": [hit("https://c.example.com/", "Genshin Impact concert in Braga")]}
    searching()
    assert len(leads.sent) == 1
    searching("2026-12-16")
    assert [r["url"] for r in leads.sent[1]] == ["https://c.example.com/"]


def test_failed_unverified_email_is_retried(searching, leads):
    leads.error = DeliveryError("server down")
    assert any("will retry" in e for e in searching().errors)
    leads.error = None
    searching()
    assert len(leads.sent[0]) == 3


def test_long_lists_are_split_over_days(searching, leads, web):
    web.search_results = {"results": [hit(f"https://s{i}.example.com/", "Genshin Impact concert") for i in range(25)]}
    searching()
    searching("2026-12-16")
    assert [len(batch) for batch in leads.sent] == [20, 5]


def test_dry_run_previews_without_saving(searching, leads, run):
    searching(dry_run=True)
    assert len(leads.sent) == 1 and not run.path.exists()


def test_unverified_email_can_be_turned_off(searching, leads, registry, monkeypatch):
    off = dataclasses.replace(registry, unverified_email=False)
    original = Monitor.__init__
    monkeypatch.setattr(Monitor, "__init__", lambda self, **kw: original(self, **{**kw, "registry": off}))
    assert searching().leads and leads.sent == []


def test_unverified_message_is_marked_and_escaped():
    settings = EmailSettings("h", 587, "u", "p", "me@example.com", ("you@example.com",))
    lead = {"url": "https://x.example/", "title": "<script>x</script>\r\nBcc: a@example.com", "reason": "r", "signals": []}
    message = notify.build_leads_message(settings, [lead, {**lead, "url": "javascript:alert(1)"}])
    rich = message.get_body(("html",)).get_content()
    assert message["Subject"] == "[UNVERIFIED] 2 possible Genshin concerts found" and message["Bcc"] is None
    assert "<script" not in rich and 'href="javascript' not in rich and "not verified" in rich


@pytest.mark.parametrize(("url", "ok"), [
    ("https://x.com/GenshinImpact/status/1", True), ("https://twitter.com/genshinimpact/status/1", True),
    ("https://x.com/GenshinImpactFan/status/1", False), ("https://x.com/fan/GenshinImpact/1", False),
    ("https://x.com.evil.example/GenshinImpact/status/1", False),
])
def test_official_account_is_matched_by_exact_address(registry, url, ok):
    assert bool(Verifier(registry).official_account(url)) is ok


def test_bad_social_account_is_rejected(tmp_path):
    path = tmp_path / "s.toml"
    path.write_text('[first_party]\nhosts=["hoyoverse.com"]\n[search]\nsocial_accounts=["GenshinImpact"]\n')
    with pytest.raises(ConfigError, match="social account"):
        load_registry(path)


# ---- failure alarms ----------------------------------------------------------


def test_partner_and_search_failures_escalate(run, web):
    web.pages.pop("https://genshin-symphony.com/")
    web.search_results = FetchError("HTTP 432")
    for day in ("2024-07-14", "2024-07-15"):
        assert run(day, search_key="k").errors == []
    errors = run("2024-07-16", search_key="k").errors
    assert len(errors) == 2 and any("Japan" in e for e in errors) and any("Tavily" in e for e in errors)


def test_page_that_loses_its_shows_is_reported_then_recovers(run, web, outbox):
    run()
    page = web.pages["https://www.genshinconcert.live/"]
    web.add("https://www.genshinconcert.live/", "<title>Genshin Concert</title>licensed by miHoYo " + "redesign " * 80)
    name = "Shows on https://www.genshinconcert.live/"
    report = run("2024-07-15")
    assert name in report.sources_failed and report.errors == []
    run("2024-07-16")
    assert any(name in e for e in run("2024-07-17").errors)
    web.pages["https://www.genshinconcert.live/"] = page
    report = run("2024-07-18")
    assert name not in report.sources_failed and report.errors == []
    assert len(outbox.sent) == 1  # nothing was announced again


def test_finished_tour_is_not_a_failure(run, web):
    run()
    web.add("https://www.genshinconcert.live/", "<title>Genshin Concert</title>licensed by miHoYo. Thank you!")
    assert not any(n.startswith("Shows on") for n in run("2025-06-01").sources_failed)


# ---- JavaScript pages --------------------------------------------------------


def test_empty_trusted_page_is_rendered(run, web, outbox):
    quiet(web)
    web.add("https://www.genshinconcert.live/", '<div id="app"></div>')
    seen = []

    def render(url):
        seen.append(url)
        return fixture("partner_europe.html")
    report = run(render=render)
    assert seen == ["https://www.genshinconcert.live/"]
    assert "GENSHIN CONCERT TOUR (Europe)" in report.sources_ok
    assert any(e["info"]["city"] == "Berlin" for e in outbox.sent[0][0])


def test_untrusted_page_is_never_rendered(searching, web):
    web.add(PLAIN["url"], "<div></div>")
    seen = []
    searching(render=lambda url: seen.append(url) or "")
    assert PLAIN["url"] not in seen


def test_missing_browser_is_a_note_not_a_failure(run, web, outbox):
    web.add("https://www.genshinconcert.live/", '<div id="app"></div>')

    def render(url):
        raise browser.BrowserUnavailable("none")
    report = run(render=render)
    assert any("need JavaScript" in n for n in report.notes) and len(outbox.sent) == 1 and report.errors == []


class PageClient:
    """Answers the browser's requests from memory."""

    def __init__(self, pages):
        self.pages, self.requested, self.headers = pages, [], {}

    def get(self, url, *, headers=None):
        self.requested.append(url)
        self.headers[url] = headers or {}
        if url not in self.pages:
            raise UnsafeURL(url)
        kind, body = self.pages[url]
        return Response(url, 200, kind, body.encode())


def test_real_browser_runs_scripts_but_has_no_network(monkeypatch):
    monkeypatch.setenv("EMAIL_PASSWORD", "hunter2")
    client = PageClient({
        "https://shop.example/": ("text/html", "<body><script src='/app.js'></script></body>"),
        "https://api.example/show": ("application/json", '{"city": "Berlin"}'),
        "https://shop.example/app.js": ("text/javascript", """
            fetch('http://169.254.169.254/').catch(() => document.body.append('blocked '));
            fetch('https://shop.example/buy', {method: 'POST'}).catch(() => document.body.append('nopost '));
            fetch('https://api.example/show', {headers: {apikey: 'public', 'x-other': 'no'}}).then(r => r.json()).then(d => document.body.append(d.city));"""),
    })
    try:
        content = browser.render(client, "https://shop.example/")
    except browser.BrowserUnavailable:
        pytest.skip("no browser on this machine")
    assert "Berlin" in content and "blocked" in content and "nopost" in content
    assert "https://shop.example/buy" not in client.requested
    sent = client.headers["https://api.example/show"]
    assert sent["apikey"] == "public" and "x-other" not in sent and "cookie" not in sent
    assert client.headers["https://shop.example/app.js"] == {} and "hunter2" not in str(client.headers)



ORGANIZER = "https://54entco.com/genshinimpact/"


def organizer(**changes):
    page = fixture("organizer_54ent.html").replace("Sep 20, 2024", "Sep 20, 2027")
    for old, new in changes.items():
        page = page.replace(old.replace("_", " "), new)
    return parse_html(page, ORGANIZER)


def cities_read(registry, gazetteer, doc, via=Tier.FIRST_PARTY):
    verifier = Verifier(registry)
    trust = verifier.assess(doc, Trust(via, [Evidence(1, "r", EVENT_PAGE)]) if via else None, EVENT_PAGE)
    section = verifier.own_section(doc, trust)
    return section and [i["city"] for i in extract_performances(section, gazetteer, date(2026, 12, 24))]


def test_organizer_page_gives_its_genshin_shows_only(registry, gazetteer):
    doc = organizer()
    assert "FINAL FANTASY XIV" in doc.text and "May 14, 2027" in doc.text
    assert cities_read(registry, gazetteer, doc) == ["Singapore"]


def test_organizer_page_is_not_read_without_link_or_marker(registry, gazetteer):
    assert cities_read(registry, gazetteer, organizer(), via=None) is None
    assert cities_read(registry, gazetteer, organizer(), via=Tier.PARTNER) is None
    assert cities_read(registry, gazetteer, organizer(More_like_this="Also on tour")) is None


def test_script_page_linked_by_hoyoverse_reaches_the_email(run, web, outbox):
    web.redirects["https://54entertainment.co/genshinimpact/"] = ORGANIZER  # the address HoYoverse published
    web.add(ORGANIZER, '<div id="root"></div>')
    page = fixture("organizer_54ent.html")
    run(render=lambda url: page if url == ORGANIZER else "")
    sources = [e for e in outbox.sent[0][0] if ORGANIZER in e["source_urls"]]
    assert {e["info"]["city"] for e in sources} >= {"Singapore", "Kuala Lumpur", "Jakarta", "New York"}
    assert "FINAL FANTASY" not in json.dumps(outbox.sent)
