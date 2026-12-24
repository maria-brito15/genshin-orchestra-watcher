"""Decides whether a page counts as official, and keeps the proof.

Trust never comes from wording, logos or search snippets. It comes only from
*where* something is published:

1. FIRST_PARTY  the page is on a HoYoverse host;
2. PARTNER      the page is on a registered concert site whose authorization
                is documented, and still carries its licence notice;
3. LINKED       a tier 1 or 2 page about the concert links to this very page.

Everything else is UNVERIFIED, or REJECTED when it says itself that it is
fan-made. Neither can trigger an alert.
"""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import Registry
from .extraction import ticket_hosts
from .models import Document, Evidence, Tier, Trust
from .relevance import UNOFFICIAL, excluded_production, is_genshin_concert

# Pages linked from official posts that are never about a specific concert.
_IGNORED_HOSTS = (
    "twitter.com", "x.com", "t.co", "facebook.com", "instagram.com", "tiktok.com", "youtube.com", "youtu.be",
    "twitch.tv", "reddit.com", "discord.gg", "discord.com", "weibo.com", "weibo.cn", "bilibili.com", "b23.tv",
    "line.me", "vk.com", "t.me", "telegram.org", "naver.com", "kakao.com", "qq.com", "taptap.cn", "taptap.io",
    "hoyolab.com", "miyoushe.com", "apple.com", "google.com", "goo.gl", "microsoft.com", "playstation.com",
    "epicgames.com", "samsung.com", "adjust.com", "spotify.com", "w3.org", "cookiebot.com", "tmall.com",
    "wikipedia.org", "fandom.com", "game8.co", "mailchi.mp", "list-manage.com", "onetrust.com", "gstatic.com",
)


def host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def canonical(url: str) -> str:
    """URL without fragment and tracking noise, for comparison and storage."""
    parts = urlsplit(url)
    noise = ("utm_", "hyl_", "bbs_")
    skip = {"ima", "fbclid", "gclid", "lang", "game_biz", "ref", "mc_cid", "mc_eid"}
    query = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() not in skip and not k.lower().startswith(noise)]
    host = (parts.hostname or "").lower()
    return urlunsplit((parts.scheme, host, parts.path or "/", urlencode(query), ""))


def in_scope(url: str, scope: str) -> bool:
    """Whether a URL is under "example.com/path"."""
    parts = urlsplit(url)
    domain, _, prefix = scope.partition("/")
    path, base = parts.path or "/", "/" + prefix.strip("/")
    same_host = (parts.hostname or "").lower().removeprefix("www.") == domain.lower().removeprefix("www.")
    return same_host and (base == "/" or path == base or path.startswith(base + "/"))


class Verifier:
    def __init__(self, registry: Registry) -> None:
        self.registry = registry

    # -- URL level ------------------------------------------------------

    def is_first_party(self, url: str) -> bool:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        return parts.scheme == "https" and any(host_matches(host, d) for d in self.registry.first_party)

    def is_shortener(self, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return any(host_matches(host, d) for d in self.registry.shorteners)

    def is_ignored(self, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return any(host_matches(host, d) for d in _IGNORED_HOSTS)

    def partner_for(self, url: str) -> dict | None:
        return next((p for p in self.registry.partners if in_scope(url, p["scope"])), None)

    def official_account(self, url: str) -> str | None:
        """The registered HoYoverse account a social media post belongs to."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().removeprefix("www.").removeprefix("mobile.").replace("twitter.com", "x.com")
        address = f"{host}{parts.path}".lower()
        return next((a for a in self.registry.social_accounts if address.startswith(a + "/")), None)

    # -- page level -----------------------------------------------------

    def assess(self, doc: Document, via: Trust | None = None, via_url: str = "") -> Trust:
        """Trust of a fetched page. `via` is the trust of the page linking to it."""
        if self.is_first_party(doc.url):
            own = Evidence(1, "Published on HoYoverse's own website", canonical(doc.url))
            if via is not None and via.tier == Tier.FIRST_PARTY:
                chain = [*via.evidence, own] if own not in via.evidence else list(via.evidence)
                return Trust(Tier.FIRST_PARTY, chain, announced=via.announced, post_url=via.post_url)
            return Trust(Tier.FIRST_PARTY, [own])

        partner = self.partner_for(doc.url)
        if partner:
            haystack = " ".join(doc.text.split()).casefold()
            notice = next((r for r in partner["requires"] if r.casefold() in haystack), None)
            if notice:
                return Trust(
                    Tier.PARTNER,
                    [
                        Evidence(1, partner["evidence"], partner["evidence_url"]),
                        Evidence(2, f'Registered official concert site; page carries "{notice}"', canonical(doc.url)),
                    ],
                    organizer=partner["organizer"],
                    name=partner["name"],
                )

        if via is not None and via.tier <= Tier.PARTNER:
            origin = "an official HoYoverse page" if via.tier == Tier.FIRST_PARTY else f"{via.name or 'a partner site'}"
            return Trust(
                Tier.LINKED,
                [*via.evidence, Evidence(3, f"Linked directly from {origin}", canonical(via_url or doc.url))],
                organizer=via.organizer,
                direct=via.tier == Tier.FIRST_PARTY,
                announced=via.announced,
                post_url=via.post_url,
            )
        return Trust(Tier.UNTRUSTED)

    def is_official_concert_page(self, doc: Document) -> bool:
        """A trusted page that is about a Genshin concert (HoYoverse also runs others)."""
        head = f"{doc.title}\n{doc.text[:20000]}"
        return is_genshin_concert(head) and not excluded_production(doc.title, self.registry.excluded)

    def may_read_text(self, doc: Document, trust: Trust) -> bool:
        """Whether free text (not only structured data) may create events.

        Ticket shops show other events next to the concert, so for linked
        pages it takes a dedicated concert page with a copyright notice.
        """
        if trust.tier <= Tier.PARTNER:
            return True
        host = (urlsplit(doc.url).hostname or "").lower()
        if any(t.rstrip(".") in host for t in ticket_hosts()):
            return False
        notice = any(word in doc.text.casefold() for word in ("mihoyo", "hoyoverse", "cognosphere"))
        return trust.direct and notice and is_genshin_concert(doc.title)

    def own_section(self, doc: Document, trust: Trust) -> Document | None:
        """The part of a registered organizer page that is about this concert.

        None unless HoYoverse links to the page directly and the text that
        separates the concert from other artists' shows is still there.
        """
        if trust.tier != Tier.LINKED or not trust.direct:
            return None
        page = next((p for p in self.registry.linked_pages if in_scope(doc.url, p["scope"])), None)
        end = doc.text.casefold().find(page["until"].casefold()) if page else -1
        if end < 0 or not is_genshin_concert(doc.title):
            return None
        return replace(doc, text=doc.text[:end], links=[ln for ln in doc.links if ln.offset < end])

    def judge_lead(self, text: str) -> tuple[str, str]:
        """Verdict for something found on an untrusted page."""
        name = excluded_production(text, self.registry.excluded)
        if name:
            return "REJECTED", f"{name} is on the exclusion list (fan-work production)"
        marker = UNOFFICIAL.search(text)
        if marker:
            return "REJECTED", f'Describes itself as not official ("{marker.group().strip()}")'
        return "UNVERIFIED", "No official HoYoverse page or registered partner links to it"
