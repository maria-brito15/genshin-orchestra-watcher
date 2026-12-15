"""Plain data types shared by the pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class Tier(IntEnum):
    """How a page earned trust. Lower is stronger."""

    FIRST_PARTY = 1
    PARTNER = 2
    LINKED = 3
    UNTRUSTED = 9


class TicketStatus:
    NOT_ANNOUNCED = "not_announced"
    NOT_YET = "not_yet_available"
    AVAILABLE = "available"
    UNAVAILABLE = "currently_unavailable"
    SOLD_OUT = "sold_out"
    UNVERIFIED = "unverified"

    LABELS = {
        NOT_ANNOUNCED: "Not announced",
        NOT_YET: "Not yet on sale",
        AVAILABLE: "On sale",
        UNAVAILABLE: "Currently unavailable",
        SOLD_OUT: "Sold out",
        UNVERIFIED: "Could not be verified",
    }


@dataclass(frozen=True)
class Evidence:
    """One link in the chain that proves an event is official."""

    tier: int
    reason: str
    url: str


@dataclass(frozen=True)
class Link:
    url: str
    text: str = ""
    offset: int = -1  # position in Document.text, -1 when unknown


@dataclass
class Document:
    """A fetched page reduced to what the extractor needs."""

    url: str
    title: str
    text: str
    links: list[Link] = field(default_factory=list)
    jsonld: list[dict] = field(default_factory=list)


@dataclass
class Trust:
    tier: Tier
    evidence: list[Evidence] = field(default_factory=list)
    organizer: str | None = None
    name: str | None = None
    direct: bool = False  # tier 3 only: linked by HoYoverse itself, not by a partner
    announced: str | None = None  # date of the official post that led here
    post_url: str | None = None


@dataclass
class Post:
    """An item from an official news feed."""

    key: str
    feed: str
    lang: str
    title: str
    intro: str
    url: str
    published: str  # ISO date
    body: Document | None = None
    detail_url: str | None = None
    category: str = ""  # see relevance.classify_official_post


# Keys of the `info` dict stored for every event. A missing value is None and
# is shown as "Not announced" or "Could not be verified", never guessed.
INFO_FIELDS = (
    "date", "end_date", "start_times", "timezone", "city", "region", "country", "country_code",
    "venue", "address", "organizer", "performers", "ticket_status", "prices", "fees", "ticket_url",
    "ticket_provider", "presale_date", "sale_date", "sale_note", "event_status", "announcement_url",
    "announcement_date", "organizer_url", "venue_url", "mode",
)


@dataclass
class Candidate:
    """An event found during this run, before it is compared with the database."""

    kind: str  # "performance" or "announcement"
    name: str
    tier: int
    source_url: str
    info: dict
    evidence: list[Evidence] = field(default_factory=list)
    followup: bool = False
