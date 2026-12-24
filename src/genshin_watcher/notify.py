"""Builds and sends the emails."""

from __future__ import annotations

import contextlib
import html
import logging
import smtplib
import ssl
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import urlsplit

from .config import EmailSettings
from .http import is_web_url
from .models import TicketStatus

log = logging.getLogger(__name__)

NOT_ANNOUNCED = "Not announced"
_FIELD_NAMES = {
    "venue": "Venue", "start_times": "Start time", "event_status": "Event status", "end_date": "Last date",
    "ticket_status": "Ticket status", "prices": "Ticket prices", "fees": "Booking fees", "ticket_url": "Ticket link",
    "presale_date": "Presale", "sale_date": "General sale",
}
_STATUS_NAMES = {"cancelled": "CANCELLED", "postponed": "POSTPONED", "rescheduled": "RESCHEDULED"}


class DeliveryError(Exception):
    """The email was not accepted. The message contains no addresses or secrets."""


# -------------------------------------------------------------- formatting


def format_date(value: str | None) -> str | None:
    if not value:
        return None
    day = date.fromisoformat(value)
    return f"{day:%A}, {day.day} {day:%B %Y}"


def format_dates(info: dict) -> str:
    if not info.get("date"):
        return NOT_ANNOUNCED
    first = format_date(info["date"]) or ""
    return f"{first} to {format_date(info['end_date'])}" if info.get("end_date") else first


def format_money(amount: float, currency: str) -> str:
    return f"{currency} {amount:,.0f}" if amount == int(amount) else f"{currency} {amount:,.2f}"


def format_prices(prices: list[dict] | None) -> str:
    if not prices:
        return NOT_ANNOUNCED
    parts = []
    for p in prices:
        text = format_money(p["min"], p["currency"])
        if p.get("max") and p["max"] != p["min"]:
            text += f" to {format_money(p['max'], p['currency'])}"
        parts.append(f"{p['category']}: {text}" if p.get("category") else text)
    return "; ".join(parts)


def _format_time(value: str) -> str:
    """"19:30", or "28 September 19:30" for one night of several."""
    if len(value) <= 5:
        return value
    day = date.fromisoformat(value[:10])
    return f"{day.day} {day:%B} {value[11:]}"


def format_value(field: str, value: object) -> str:
    if value in (None, []):
        return NOT_ANNOUNCED
    if field == "start_times":
        return ", ".join(_format_time(str(t)) for t in value)  # type: ignore[attr-defined]
    if field == "prices":
        return format_prices(value)  # type: ignore[arg-type]
    if field == "ticket_status":
        return TicketStatus.LABELS.get(str(value), str(value))
    if field == "event_status":
        return _STATUS_NAMES.get(str(value), str(value))
    if field.endswith("_date"):
        return format_date(str(value)) or NOT_ANNOUNCED
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def highlight(info: dict, today: date) -> str | None:
    """The line worth acting on now, if any."""
    if info.get("event_status") in _STATUS_NAMES:
        return f"This event is marked {_STATUS_NAMES[info['event_status']]}"
    if info.get("ticket_status") == TicketStatus.AVAILABLE:
        return "Tickets are on sale now"
    if info.get("ticket_status") in (TicketStatus.SOLD_OUT, TicketStatus.UNAVAILABLE):
        return None
    for field, label in (("presale_date", "Presale"), ("sale_date", "General sale")):
        if info.get(field):
            wait = (date.fromisoformat(info[field]) - today).days
            if 0 <= wait <= 14:
                when = "today" if wait == 0 else "tomorrow" if wait == 1 else f"in {wait} days"
                return f"{label} opens {when} ({format_date(info[field])})"
    return None


def _place(info: dict) -> str:
    parts = [info.get("city"), info.get("region"), info.get("country")]
    return ", ".join(dict.fromkeys(p for p in parts if p)) or NOT_ANNOUNCED


def _short_place(info: dict) -> str:
    parts = [info.get("city"), info.get("country")]
    return ", ".join(dict.fromkeys(p for p in parts if p)) or info.get("venue") or ""


def _rows(event: dict, shows_listed: bool = False) -> list[tuple[str, str]]:
    info = event["info"]
    if event["kind"] == "announcement":
        details = (
            "Listed below" if shows_listed
            else "See the official announcement. No dates could be read automatically yet."
        )
        rows = [
            ("Announced", format_date(info.get("announcement_date")) or NOT_ANNOUNCED),
            ("Dates and venues", details),
        ]
        if info.get("mode") == "online":
            rows.insert(1, ("Format", "Online broadcast"))
        return rows
    times = format_value("start_times", info.get("start_times"))
    zone = f" ({info['timezone']}, local time)" if info.get("timezone") and info.get("start_times") else ""
    status = TicketStatus.LABELS[info.get("ticket_status") or TicketStatus.NOT_ANNOUNCED]
    if not info.get("ticket_status") and (info.get("ticket_url") or info.get("prices")):
        status = TicketStatus.LABELS[TicketStatus.UNVERIFIED]
    sale = format_date(info.get("sale_date")) or NOT_ANNOUNCED
    if info.get("sale_date") and info.get("sale_note"):
        sale += f", {info['sale_note']}"
    rows = [
        ("Place", _place(info)),
        ("Venue", info.get("venue") or NOT_ANNOUNCED),
        ("Address", info.get("address") or "Not available from the official sources"),
        ("Date", format_dates(info)),
        ("Start time", times + zone),
        ("Ticket status", status),
        ("Prices", format_prices(info.get("prices"))),
        ("Presale", format_date(info.get("presale_date")) or NOT_ANNOUNCED),
        ("General sale", sale),
    ]
    for label, field in (("Booking fees", "fees"), ("Ticket seller", "ticket_provider"), ("Performers", "performers"),
                         ("Organizer", "organizer")):
        if info.get(field):
            rows.append((label, info[field]))
    return rows


def _heading(event: dict) -> str:
    city = event["info"].get("city")
    return f"{city}: {event['name']}" if event["kind"] == "performance" and city else event["name"]


def _checked(event: dict) -> str:
    moment = datetime.fromisoformat(event["last_checked_at"])
    return f"{moment.day} {moment:%B %Y, %H:%M} UTC"


def _links(event: dict) -> list[tuple[str, str]]:
    info, links = event["info"], []
    if info.get("ticket_url") and info.get("ticket_status") not in (TicketStatus.SOLD_OUT,):
        links.append(("Official tickets", info["ticket_url"]))
    if info.get("announcement_url"):
        links.append(("Official announcement", info["announcement_url"]))
    elif event["source_urls"]:
        links.append(("Official page", event["source_urls"][0]))
    for label, field in (("Venue website", "venue_url"), ("Organizer website", "organizer_url")):
        if info.get(field):
            links.append((label, info[field]))
    return [(label, url) for label, url in links if is_web_url(url)]


def subject_for(events: list[dict], *, update: bool) -> str:
    tag = "[UPDATE: OFFICIAL GENSHIN CONCERT]" if update else "[NEW OFFICIAL GENSHIN CONCERT]"
    shows = [e for e in events if e["kind"] == "performance"]
    name = next((e["name"] for e in events if e["kind"] == "announcement"), events[0]["name"])
    if len(shows) == 1:
        place = _short_place(shows[0]["info"])
        rest = f"{shows[0]['name']} — {place}" if place else shows[0]["name"]
    elif shows:
        cities = list(dict.fromkeys(e["info"].get("city") or e["info"].get("venue") for e in shows))
        shown = ", ".join(c for c in cities[:3] if c)
        rest = f"{name} — {shown}" + (f" and {len(cities) - 3} more" if len(cities) > 3 else "")
    else:
        rest = name
    return " ".join(f"{tag} {rest}".split())[:200]


# --------------------------------------------------------------- rendering


def render_text(events: list[dict], today: date, *, update: bool, test: bool = False) -> str:
    out = []
    if test:
        out += ["*** TEST EMAIL: the concert below is invented to check delivery. ***", ""]
    out.append("UPDATE TO AN OFFICIAL GENSHIN IMPACT CONCERT" if update else "NEW OFFICIAL GENSHIN IMPACT CONCERT")
    shows_listed = any(e["kind"] == "performance" for e in events)
    for event in events:
        out += ["", "=" * 60, _heading(event), "Status: VERIFIED OFFICIAL"]
        note = highlight(event["info"], today)
        if note:
            out.append(f">>> {note}")
        if update:
            out.append("What changed:")
            out += [
                f"  - {_FIELD_NAMES.get(f, f)}: {format_value(f, c['old'])} -> {format_value(f, c['new'])}"
                for f, c in event["pending_changes"].items()
            ]
        out += [f"{label}: {value}" for label, value in _rows(event, shows_listed)]
        out += [f"{label}: {url}" for label, url in _links(event)]
        out.append("Why this is considered official:")
        out += [f"  - {e['reason']}: {e['url']}" for e in event["evidence"]]
        out.append(f"Last verified: {_checked(event)}")
    out += ["", "-" * 60, _FOOTER]
    return "\n".join(out)


_FOOTER = (
    "Sent by Genshin Orchestra Watcher, an independent personal monitor that checks once a day. "
    "Not affiliated with or endorsed by HoYoverse. Confirm details on the official page before buying."
)
_FONT = "font-family:Georgia,'Times New Roman',serif"
_SANS = "font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _card(event: dict, today: date, update: bool, shows_listed: bool) -> str:
    note = highlight(event["info"], today)
    parts = [
        '<tr><td style="padding:28px 32px 8px">',
        f'<p style="margin:0 0 6px;{_SANS};font-size:13px;color:#2f6b4f;font-weight:600">&#10003; Verified official</p>',
        f'<h2 style="margin:0;{_FONT};font-size:24px;line-height:1.3;color:#1d2540;font-weight:normal">'
        f"{_e(_heading(event))}</h2>",
    ]
    if note:
        parts.append(
            f'<p style="margin:16px 0 0;padding:12px 16px;background:#f7ecd0;color:#5a4210;border-radius:6px;{_SANS};'
            f'font-size:15px;font-weight:600">{_e(note)}</p>'
        )
    if update:
        items = "".join(
            f'<li style="margin:4px 0"><strong>{_e(_FIELD_NAMES.get(f, f))}:</strong> '
            f'<span style="color:#6a7186;text-decoration:line-through">{_e(format_value(f, c["old"]))}</span> '
            f"&rarr; {_e(format_value(f, c['new']))}</li>"
            for f, c in event["pending_changes"].items()
        )
        parts.append(
            f'<div style="margin:16px 0 0;{_SANS};font-size:15px;color:#1d2540"><strong>What changed</strong>'
            f'<ul style="margin:6px 0 0;padding-left:20px">{items}</ul></div>'
        )
    rows = "".join(
        f'<tr><td style="padding:8px 16px 8px 0;{_SANS};font-size:14px;color:#5d647a;vertical-align:top;'
        f'width:118px">{_e(label)}</td><td style="padding:8px 0;{_SANS};font-size:15px;color:#1d2540;'
        f'vertical-align:top">{_e(value)}</td></tr>'
        for label, value in _rows(event, shows_listed)
    )
    parts.append(f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                 f'style="margin:16px 0 0;border-collapse:collapse">{rows}</table>')
    buttons = []
    for index, (label, url) in enumerate(_links(event)):
        style = ("background:#1d2540;color:#ffffff" if index == 0 else "background:#ffffff;color:#1d2540")
        buttons.append(
            f'<a href="{_e(url)}" style="display:inline-block;margin:0 8px 8px 0;padding:11px 18px;border-radius:6px;'
            f'border:1px solid #1d2540;{style};{_SANS};font-size:14px;font-weight:600;text-decoration:none">'
            f"{_e(label)}</a>"
        )
    parts.append(f'<div style="margin:18px 0 8px">{"".join(buttons)}</div>')
    proof = "".join(
        f'<li style="margin:4px 0">{_e(e["reason"])} '
        + (f'(<a href="{_e(e["url"])}" style="color:#3d4f8a">{_e(urlsplit(e["url"]).hostname or "source")}</a>)'
           if is_web_url(e["url"]) else "")
        + "</li>"
        for e in event["evidence"]
    )
    parts.append(
        f'<div style="{_SANS};font-size:13px;color:#5d647a;line-height:1.5">Why this is considered official'
        f'<ul style="margin:4px 0 8px;padding-left:18px">{proof}</ul>Last verified {_e(_checked(event))}</div>'
        '</td></tr><tr><td style="padding:12px 32px"><div style="border-top:1px solid #e3ddcc"></div></td></tr>'
    )
    return "".join(parts)


def render_html(events: list[dict], today: date, *, update: bool, test: bool = False) -> str:
    heading = "An official concert was updated" if update else "A new official concert was announced"
    banner = (
        f'<tr><td style="padding:12px 32px;background:#8a2c2c;color:#ffffff;{_SANS};font-size:14px">'
        "Test email. The concert below is invented to check delivery.</td></tr>" if test else ""
    )
    shows_listed = any(e["kind"] == "performance" for e in events)
    cards = "".join(_card(e, today, update, shows_listed) for e in events)
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{_e(heading)}</title></head>"
        '<body style="margin:0;padding:0;background:#ece8dd">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#ece8dd">'
        '<tr><td align="center" style="padding:24px 12px">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:600px;background:#fffdf7;border-radius:8px;overflow:hidden">'
        f'<tr><td style="padding:30px 32px;background:#1d2540;color:#f4e6c1;{_FONT};font-size:26px;line-height:1.3">'
        f"{heading}</td></tr>{banner}{cards}"
        f'<tr><td style="padding:8px 32px 28px;{_SANS};font-size:12px;line-height:1.5;color:#5d647a">{_FOOTER}</td>'
        "</tr></table></td></tr></table></body></html>"
    )


# ------------------------------------------------------- unconfirmed finds

_LEADS_WARNING = (
    "None of these is confirmed. They came from a web search and may be fan concerts, old news or scams. "
    "Look for the concert on HoYoverse's own channels before buying anything."
)


def has_good_sign(lead: dict) -> bool:
    return any(not s.startswith("Caution") for s in lead.get("signals", []))


def _lead_lines(lead: dict) -> list[str]:
    return [f"Site: {urlsplit(lead['url']).hostname}", *lead.get("signals", []), f"Why unverified: {lead['reason']}"]


def render_leads_text(leads: list[dict]) -> str:
    out = ["POSSIBLE GENSHIN IMPACT CONCERTS, NOT VERIFIED", "", _LEADS_WARNING]
    for lead in leads:
        out += ["", "=" * 60, lead["title"] or "Untitled page", *_lead_lines(lead), f"Link: {lead['url']}"]
    return "\n".join([*out, "", "-" * 60, _FOOTER])


def render_leads_html(leads: list[dict]) -> str:
    cards = "".join(
        f'<tr><td style="padding:20px 32px 4px;{_SANS};font-size:14px;line-height:1.5;color:#5d647a">'
        f'<strong style="font-size:17px;color:#1d2540">{_e(lead["title"] or "Untitled page")}</strong><br>'
        + "<br>".join(_e(line) for line in _lead_lines(lead))
        + (f'<br><a href="{_e(lead["url"])}" style="color:#3d4f8a">Open the page</a>' if is_web_url(lead["url"]) else "")
        + "</td></tr>"
        for lead in leads
    )
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Unverified finds</title></head>'
        '<body style="margin:0;padding:24px 12px;background:#ece8dd">'
        '<table role="presentation" align="center" width="600" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:600px;background:#fffdf7">'
        f'<tr><td style="padding:24px 32px;background:#6b4a12;color:#ffffff;{_FONT};font-size:24px">'
        "Possible concerts, not verified</td></tr>"
        f'<tr><td style="padding:16px 32px;background:#f7ecd0;color:#5a4210;{_SANS};font-size:14px;line-height:1.5">'
        f"{_LEADS_WARNING}</td></tr>{cards}"
        f'<tr><td style="padding:24px 32px;{_SANS};font-size:12px;line-height:1.5;color:#5d647a">{_FOOTER}</td></tr>'
        "</table></body></html>"
    )


def build_leads_message(settings: EmailSettings, leads: list[dict]) -> EmailMessage:
    count = f"{len(leads)} possible Genshin concert{'s' if len(leads) != 1 else ''}"
    return _message(settings, f"[UNVERIFIED] {count} found", render_leads_text(leads), render_leads_html(leads))


# ---------------------------------------------------------------- delivery


def _message(settings: EmailSettings, subject: str, text: str, rich: str) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.sender
    message["To"] = ", ".join(settings.recipients)
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain="genshin-orchestra-watcher.invalid")
    message.set_content(text)
    message.add_alternative(rich, subtype="html")
    return message


def build_message(
    settings: EmailSettings, events: list[dict], today: date, *, update: bool = False, test: bool = False
) -> EmailMessage:
    subject = subject_for(events, update=update)
    return _message(
        settings, f"[TEST] {subject}" if test else subject,
        render_text(events, today, update=update, test=test), render_html(events, today, update=update, test=test),
    )


def send(
    settings: EmailSettings, message: EmailMessage, *, attempts: int = 3, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Deliver over TLS. Temporary failures are retried, rejections are not."""
    context = ssl.create_default_context()
    error = ""
    for attempt in range(attempts):
        try:
            if settings.port == 465:
                server: smtplib.SMTP = smtplib.SMTP_SSL(settings.host, settings.port, timeout=30, context=context)
            else:
                server = smtplib.SMTP(settings.host, settings.port, timeout=30)
            try:
                if settings.port != 465:
                    server.starttls(context=context)
                server.login(settings.user, settings.password)
                refused = server.send_message(message)
                # Accepted. A failing goodbye must not cause a second copy.
                with contextlib.suppress(smtplib.SMTPException, OSError):
                    server.quit()
            finally:
                server.close()
            if refused:
                log.warning("%d of %d recipients were refused", len(refused), len(settings.recipients))
            return
        except smtplib.SMTPAuthenticationError as exc:
            raise DeliveryError(
                f"The mail server rejected the login (code {exc.smtp_code}). Check EMAIL_USER and EMAIL_PASSWORD"
            ) from None
        except smtplib.SMTPRecipientsRefused:
            raise DeliveryError("The mail server refused every recipient. Check EMAIL_TO") from None
        except smtplib.SMTPNotSupportedError:
            raise DeliveryError("The mail server does not offer TLS on this port. Use port 587 or 465") from None
        except smtplib.SMTPResponseException as exc:
            error = f"{type(exc).__name__} (code {exc.smtp_code})"
            if 500 <= exc.smtp_code < 600:
                raise DeliveryError(f"The mail server rejected the message: {error}") from None
        except (smtplib.SMTPException, OSError) as exc:
            error = type(exc).__name__  # exception text may contain addresses
        if attempt + 1 < attempts:
            log.warning("Email attempt %d failed: %s", attempt + 1, error)
            sleep(5 * 2**attempt)
    raise DeliveryError(f"Email could not be delivered after {attempts} attempts: {error}")


def sample_events(today: date) -> list[dict]:
    """An obviously invented event for the delivery test."""
    show = today + timedelta(days=120)
    stamp = f"{today.isoformat()}T12:00:00+00:00"
    info = {
        "date": show.isoformat(), "end_date": None, "start_times": ["19:30"], "timezone": "Europe/Vienna",
        "city": "Vienna", "region": None, "country": "Austria", "country_code": "AT", "venue": "Example Concert Hall",
        "address": "Example Street 1, 1010 Vienna", "organizer": "Example Organizer", "performers": "Example Orchestra",
        "ticket_status": TicketStatus.NOT_YET,
        "prices": [{"category": "Category A", "min": 89.0, "max": None, "currency": "EUR"},
                   {"category": "Category B", "min": 59.5, "max": None, "currency": "EUR"}],
        "fees": None, "ticket_url": "https://example.com/tickets", "ticket_provider": "Example Tickets",
        "presale_date": None, "sale_date": (today + timedelta(days=3)).isoformat(), "sale_note": "10:00 CET",
        "event_status": None, "announcement_url": "https://example.com/announcement",
        "announcement_date": today.isoformat(), "organizer_url": None, "venue_url": None, "mode": "in_person",
    }
    return [{
        "kind": "performance", "name": "Sample Concert (delivery test)", "info": info,
        "evidence": [{"tier": 1, "reason": "Sample evidence line", "url": "https://example.com/"}],
        "source_urls": ["https://example.com/"], "last_checked_at": stamp, "pending_changes": {},
    }]
