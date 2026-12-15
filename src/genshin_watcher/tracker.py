"""Compares what was found with the database: what is new, what changed.

Notifications are driven by the database, not by the run: an event stays
"pending" until its email was accepted, so a failed delivery is retried by the
next run and a delivered one is never repeated.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta

from .models import Candidate, TicketStatus
from .relevance import normalize
from .verification import canonical

PENDING, SENT, EXPIRED = "pending", "sent", "expired"

# Changes worth an email. Everything else is stored silently.
_TICKET_FIELDS = ("ticket_status", "prices", "fees", "ticket_url", "presale_date", "sale_date")
_EVENT_FIELDS = ("venue", "start_times", "event_status", "end_date")
MATERIAL = (*_EVENT_FIELDS, *_TICKET_FIELDS)
# These may be corrected by a different, equally strong source.
_LIVE = ("ticket_status", "presale_date", "sale_date", "event_status")

_ANNOUNCEMENT_MERGE = timedelta(days=7)
_FOLLOW_UP_WINDOW = timedelta(days=180)


def iso(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def _same(field: str, a: object, b: object) -> bool:
    if field.endswith("_url") and isinstance(a, str) and isinstance(b, str):
        return canonical(a) == canonical(b)
    if isinstance(a, str) and isinstance(b, str):
        return normalize(a) == normalize(b)
    if field == "prices" and isinstance(a, list) and isinstance(b, list):
        def key(rows: list) -> set:
            return {(p["min"], p["max"], p["currency"]) for p in rows}
        return key(a) == key(b)
    return a == b


def _span(info: dict) -> tuple[date, date]:
    start = date.fromisoformat(info["date"])
    return start, date.fromisoformat(info["end_date"]) if info.get("end_date") else start


def _same_place(a: dict, b: dict) -> bool:
    if a.get("city") and b.get("city"):
        return normalize(a["city"]) == normalize(b["city"])
    if a.get("venue") and b.get("venue"):
        x, y = normalize(a["venue"]), normalize(b["venue"])
        return x in y or y in x
    return False


def match_performance(events: dict[str, dict], info: dict) -> list[str]:
    """IDs of stored performances that overlap this one in place and time."""
    start, end = _span(info)
    matches = []
    for event_id, event in events.items():
        if event["kind"] != "performance" or not _same_place(event["info"], info):
            continue
        other_start, other_end = _span(event["info"])
        if start <= other_end and other_start <= end:
            matches.append(event_id)
    return matches


def _new_id(kind: str, *parts: str | None) -> str:
    seed = "|".join(normalize(p or "") for p in parts)
    return f"{kind[:4]}-{hashlib.sha256(seed.encode()).hexdigest()[:16]}"


def _evidence(candidate: Candidate) -> list[dict]:
    return [{"tier": e.tier, "reason": e.reason, "url": e.url} for e in candidate.evidence]


def _add_sources(event: dict, candidate: Candidate) -> None:
    url = canonical(candidate.source_url)
    if url not in event["source_urls"]:
        event["source_urls"].append(url)
    known = {(e["reason"], e["url"]) for e in event["evidence"]}
    event["evidence"].extend(e for e in _evidence(candidate) if (e["reason"], e["url"]) not in known)


def _create(events: dict, candidate: Candidate, event_id: str, now: datetime) -> str:
    source = canonical(candidate.source_url)
    events[event_id] = {
        "kind": candidate.kind,
        "name": candidate.name,
        "verification_status": "VERIFIED",
        "info": dict(candidate.info),
        "origins": {
            k: {"url": source, "tier": int(candidate.tier)} for k, v in candidate.info.items() if v not in (None, [])
        },
        "evidence": _evidence(candidate),
        "source_urls": [source],
        "first_discovered_at": iso(now),
        "last_checked_at": iso(now),
        "last_notified_at": None,
        "notification_status": PENDING,
        "pending_changes": {},
    }
    return event_id


def record_performance(events: dict, candidate: Candidate, now: datetime) -> None:
    """Add a performance or update the stored one."""
    matches = match_performance(events, candidate.info)
    if not matches:
        info = candidate.info
        event_id = _new_id("performance", info["date"], info["city"] or info["venue"])
        while event_id in events:  # same seed, but judged to be a different place
            event_id += "x"
        _create(events, candidate, event_id, now)
        return
    for event_id in matches:
        _update(events[event_id], candidate, now, only_match=len(matches) == 1)


def _night_times(info: dict, night: dict) -> list[str]:
    """Start times of a multi-night event, with "YYYY-MM-DD HH:MM" entries per night."""
    known = [t for t in info.get("start_times") or [] if len(t) > 5 and not t.startswith(night["date"])]
    return sorted(known + [f"{night['date']} {t}" for t in night["start_times"]])


def _update(event: dict, candidate: Candidate, now: datetime, *, only_match: bool) -> None:
    event["last_checked_at"] = iso(now)
    _add_sources(event, candidate)
    info, origins = event["info"], event["origins"]
    source, tier = canonical(candidate.source_url), int(candidate.tier)
    same_nights = _span(info) == _span(candidate.info)
    one_night = not candidate.info["end_date"]
    for field, value in candidate.info.items():
        old = info.get(field)
        if value in (None, []) or field == "date":
            continue
        if field == "end_date" and not (
            only_match and info["date"] == candidate.info["date"] and origins.get("date", {}).get("url") == source
        ):
            continue  # another source groups the nights differently
        if field == "start_times" and not same_nights:
            if not one_night or any(len(t) == 5 for t in old or []):
                continue
            value = _night_times(info, candidate.info)
            if old and value != old and origins["start_times"]["url"] == source and len(value) > len(old):
                info[field] = value  # the next night of the same listing
                continue
        origin = origins.get(field)
        if _same(field, old, value):
            if origin and tier < origin["tier"]:
                origins[field] = {"url": source, "tier": tier}
            continue
        if old in (None, []) or origin and origin["url"] == source:
            material = field in MATERIAL
        elif origin is None or tier < origin["tier"]:
            material = field in _LIVE
        else:
            continue  # a weaker or equal source does not overrule the known one
        if field == "ticket_status" and TicketStatus.UNVERIFIED in (value, old):
            # "unknown" is no news, but leaving it for a known state is.
            material = material and value in (TicketStatus.AVAILABLE, TicketStatus.SOLD_OUT)
            if value == TicketStatus.UNVERIFIED and old == TicketStatus.SOLD_OUT:
                continue
        info[field] = value
        origins[field] = {"url": source, "tier": tier}
        if material and event["notification_status"] == SENT:
            _note_change(event, field, old, value)


def _note_change(event: dict, field: str, old: object, new: object) -> None:
    changes = event["pending_changes"]
    original = changes[field]["old"] if field in changes else old
    if _same(field, original, new):
        changes.pop(field, None)
    else:
        changes[field] = {"old": original, "new": new}


def record_announcement(events: dict, candidate: Candidate, now: datetime) -> str:
    """Add an official announcement unless it repeats a known one.

    Returns "new", "merged" (same news in another feed) or "follow-up".
    """
    published = date.fromisoformat(candidate.info["announcement_date"])
    recent = []
    for event in events.values():
        if event["kind"] != "announcement":
            continue
        if canonical(candidate.source_url) in event["source_urls"]:
            event["last_checked_at"] = iso(now)
            return "merged"
        distance = abs(published - date.fromisoformat(event["info"]["announcement_date"]))
        if distance <= _FOLLOW_UP_WINDOW:
            recent.append((distance, event))
    recent.sort(key=lambda pair: pair[0])
    host = candidate.source_url.split("/")[2]
    for distance, event in recent:
        same_title = normalize(event["name"]) == normalize(candidate.name)
        other_feed = all(url.split("/")[2] != host for url in event["source_urls"])
        if distance <= _ANNOUNCEMENT_MERGE and (same_title or other_feed):
            _add_sources(event, candidate)
            event["last_checked_at"] = iso(now)
            return "merged"
    if candidate.followup and recent:
        return "follow-up"
    _create(events, candidate, _new_id("announcement", canonical(candidate.source_url)), now)
    return "new"


# ------------------------------------------------------------ notifications


def is_over(event: dict, today: date) -> bool:
    return event["kind"] == "performance" and _span(event["info"])[1] < today


def pending_new(events: dict, today: date) -> list[str]:
    """New events waiting for an email. Ones that ended meanwhile are dropped."""
    result = []
    for event_id, event in events.items():
        if event["notification_status"] != PENDING:
            continue
        if is_over(event, today):
            event["notification_status"] = EXPIRED
        else:
            result.append(event_id)
    return sorted(result, key=lambda i: (events[i]["kind"], events[i]["info"].get("date") or "", i))


def pending_updates(events: dict, today: date) -> list[str]:
    result = []
    for event_id, event in events.items():
        if not event["pending_changes"] or event["notification_status"] != SENT:
            continue
        if is_over(event, today):
            event["pending_changes"] = {}
        else:
            result.append(event_id)
    return sorted(result, key=lambda i: (events[i]["info"].get("date") or "", i))


def mark_sent(events: dict, ids: list[str], now: datetime) -> None:
    for event_id in ids:
        events[event_id].update(notification_status=SENT, last_notified_at=iso(now), pending_changes={})


def prune(state: dict, today: date) -> None:
    """Keep the database small; nothing upcoming or recent is removed."""
    def older(stamp: str | None, days: int) -> bool:
        return bool(stamp) and date.fromisoformat(stamp[:10]) < today - timedelta(days=days)

    for event_id, event in list(state["events"].items()):
        last = _span(event["info"])[1].isoformat() if event["kind"] == "performance" else event["first_discovered_at"]
        if older(last, 400):
            del state["events"][event_id]
    for section, field, days in (("posts", "published", 400), ("leads", "last_seen", 180), ("watch", "added", 300)):
        for key, row in list(state[section].items()):
            if older(row.get(field), days):
                del state[section][key]
