"""HTTP behaviour, email rendering, SMTP and the workflow file."""

import io
import re
import smtplib
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import requests

from conftest import ROOT
from genshin_watcher import cli, notify
from genshin_watcher.config import EmailSettings
from genshin_watcher.http import FetchError, HttpClient, RobotsDisallowed, UnsafeURL, check_public
from genshin_watcher.pipeline import Report

TODAY = date(2026, 12, 15)
SETTINGS = EmailSettings("smtp.example.com", 587, "user", "hunter2", "me@example.com", ("you@example.com",))

# ---- HTTP --------------------------------------------------------------------


class Session:
    def __init__(self, *answers, robots=(404, {}, b"")):
        self.headers, self.answers, self.robots, self.calls = {}, list(answers), robots, []

    def request(self, method, url, **kwargs):
        assert kwargs["timeout"] and kwargs["allow_redirects"] is False
        self.calls.append(url)
        answer = self.robots if url.endswith("/robots.txt") else self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        raw = requests.Response()
        raw.status_code, raw.raw = answer[0], io.BytesIO(answer[2])
        raw.headers.update(answer[1])
        return raw


def client(session, sleeps=None, **options):
    return HttpClient(session=session, host_delay=0, sleep=(sleeps if sleeps is not None else []).append,
                      check=lambda url: None, **options)


def test_retries_with_growing_delays():
    sleeps = []
    session = Session((503, {}, b""), requests.ConnectionError(), (200, {}, b"ok"))
    assert client(session, sleeps).get("https://a.example/").text == "ok"
    assert len(sleeps) == 2 and 1 <= sleeps[0] < 2 <= sleeps[1] < 3


def test_gives_up_and_hides_the_query_string():
    with pytest.raises(FetchError) as caught:
        client(Session(*[requests.Timeout("?key=secret")] * 4)).get("https://a.example/x?key=secret")
    assert "secret" not in str(caught.value)


def test_permanent_errors_are_not_retried():
    session = Session((404, {}, b""))
    with pytest.raises(FetchError, match="404"):
        client(session).get("https://a.example/")


def test_retry_after_is_honoured_but_capped():
    sleeps = []
    client(Session((429, {"Retry-After": "7"}, b""), (429, {"Retry-After": "9999"}, b""), (200, {}, b"")), sleeps) \
        .get("https://a.example/")
    assert sleeps == [7.0, 60.0]


def test_robots_txt():
    rules = (200, {"Content-Type": "text/plain"}, b"User-agent: *\nDisallow: /private")
    c = client(Session((200, {}, b"ok"), robots=rules))
    with pytest.raises(RobotsDisallowed):
        c.get("https://a.example/private/x")
    assert c.get("https://a.example/open").text == "ok"


def test_unreachable_robots_means_no_access():
    with pytest.raises(RobotsDisallowed):
        client(Session(robots=(500, {}, b""))).get("https://a.example/")


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://169.254.169.254/latest/meta-data", "http://[::1]/", "file:///etc/passwd",
    "https://user:pw@example.com/", "https://example.com:8080/", "http://localhost/", "javascript:alert(1)",
])
def test_unsafe_urls(url):
    with pytest.raises(UnsafeURL):
        check_public(url)


def test_redirect_targets_are_checked_too():
    def check(url):
        if "10.0.0.1" in url:
            raise UnsafeURL(url)
    c = HttpClient(session=Session((302, {"Location": "http://10.0.0.1/"}, b"")), host_delay=0, check=check)
    with pytest.raises(UnsafeURL):
        c.get("https://a.example/")


# ---- email -------------------------------------------------------------------


def test_email_has_both_parts_and_all_fields():
    message = notify.build_message(SETTINGS, notify.sample_events(TODAY), TODAY)
    plain = message.get_body(("plain",)).get_content()
    rich = message.get_body(("html",)).get_content()
    for needle in ("Example Concert Hall", "Vienna, Austria", "19:30 (Europe/Vienna, local time)", "EUR 59.50",
                   "Not yet on sale", "General sale opens in 3 days", "https://example.com/tickets",
                   "https://example.com/announcement", "Sample evidence line", "Not affiliated with"):
        assert needle in plain and needle in rich
    assert message["Subject"] == "[NEW OFFICIAL GENSHIN CONCERT] Sample Concert (delivery test) — Vienna, Austria"


def test_missing_values_are_stated_not_invented():
    event = notify.sample_events(TODAY)[0]
    event["info"] = {**dict.fromkeys(event["info"]), "date": "2027-03-03", "city": "Berlin", "country": "Germany"}
    text = notify.render_text([event], TODAY, update=False)
    for line in ("Venue: Not announced", "Start time: Not announced", "Ticket status: Not announced", "Prices: Not announced"):
        assert line in text


def test_page_content_cannot_inject_markup_or_headers():
    event = notify.sample_events(TODAY)[0]
    event["name"] = "Evil<script>\r\nBcc: x@example.com"
    event["info"]["ticket_url"] = "javascript:alert(1)"
    message = notify.build_message(SETTINGS, [event], TODAY)
    assert message["Bcc"] is None
    rich = message.get_body(("html",)).get_content()
    assert "<script" not in rich and "javascript:" not in rich


def test_update_email_shows_old_and_new():
    event = notify.sample_events(TODAY)[0]
    event["pending_changes"] = {"ticket_status": {"old": None, "new": "available"}}
    event["info"]["ticket_status"] = "available"
    text = notify.render_text([event], TODAY, update=True)
    assert "Ticket status: Not announced -> On sale" in text and ">>> Tickets are on sale now" in text


class SMTP:
    failures: list = []
    sent: list = []

    def __init__(self, *a, **k): ...
    def starttls(self, context): assert context.check_hostname
    def login(self, user, password): ...
    def close(self): ...
    def quit(self): raise smtplib.SMTPServerDisconnected("bye")

    def send_message(self, message):
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append(message)
        return {}


@pytest.fixture
def smtp(monkeypatch):
    SMTP.failures, SMTP.sent = [], []
    monkeypatch.setattr(smtplib, "SMTP", SMTP)
    return SMTP


def deliver():
    notify.send(SETTINGS, notify.build_message(SETTINGS, notify.sample_events(TODAY), TODAY), sleep=lambda s: None)


def test_failed_goodbye_does_not_send_twice(smtp):
    deliver()
    assert len(smtp.sent) == 1


def test_temporary_smtp_failure_is_retried(smtp):
    smtp.failures = [smtplib.SMTPServerDisconnected("x"), smtplib.SMTPDataError(451, b"later")]
    deliver()
    assert len(smtp.sent) == 1


@pytest.mark.parametrize("failure", [
    smtplib.SMTPAuthenticationError(535, b"hunter2 you@example.com"), smtplib.SMTPDataError(550, b"you@example.com"),
    smtplib.SMTPRecipientsRefused({"you@example.com": (550, b"no")}),
])
def test_permanent_smtp_failure_leaks_nothing(smtp, failure):
    smtp.failures = [failure, failure, failure]
    with pytest.raises(notify.DeliveryError) as caught:
        deliver()
    assert len(smtp.failures) == 2  # tried once
    assert "hunter2" not in str(caught.value) and "example.com" not in str(caught.value)


def test_test_email_command_does_not_touch_the_database(smtp, monkeypatch, tmp_path):
    for key, value in {"EMAIL_HOST": "h.example", "EMAIL_USER": "u@example.com", "EMAIL_PASSWORD": "p",
                       "EMAIL_TO": "t@example.com"}.items():
        monkeypatch.setenv(key, value)
    assert cli.main(["--root", str(tmp_path), "test-email"]) == 0
    assert smtp.sent[0]["Subject"].startswith("[TEST]") and list(tmp_path.iterdir()) == []


def test_summary_escapes_untrusted_titles():
    report = Report("now", False, leads=[{"verdict": "UNVERIFIED", "title": "<img src=x> [a](b)", "url": "https://x.example/", "reason": "r"}])
    assert "<img" not in cli.summary(report) and "[a](b)" not in cli.summary(report)


# ---- schedule ----------------------------------------------------------------


def test_workflow_runs_at_noon_pacific():
    text = (ROOT / ".github" / "workflows" / "monitor.yml").read_text()
    assert re.search(r'- cron: "0 12 \* \* \*"\n\s+timezone: "America/Los_Angeles"', text)
    # Noon in Los Angeles is a different UTC hour in winter and summer.
    zone = ZoneInfo("America/Los_Angeles")
    hours = {datetime(2027, m, 15, 12, tzinfo=zone).astimezone(UTC).hour for m in (1, 7)}
    assert hours == {20, 19}


def test_actions_are_pinned_to_commits():
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        for ref in re.findall(r"uses:\s*(\S+)", path.read_text()):
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", ref), f"{path.name}: {ref}"


def test_highlight_for_sales_window():
    info = {"ticket_status": "not_yet_available", "sale_date": (TODAY + timedelta(days=30)).isoformat()}
    assert notify.highlight(info, TODAY) is None
    assert "tomorrow" in notify.highlight({**info, "sale_date": (TODAY + timedelta(days=1)).isoformat()}, TODAY)
