"""One monitoring run, from reading the sources to sending the emails."""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit

from . import tracker
from .browser import BrowserUnavailable
from .config import ConfigError, Registry
from .documents import fetch_document, parse_html
from .extraction import Gazetteer, blank_info, extract_performances, find_dates
from .http import FetchError, HttpClient, RobotsDisallowed, StoppedRedirect
from .models import Candidate, Document, Evidence, Post, Tier, Trust
from .notify import DeliveryError, has_good_sign
from .relevance import DISCLAIMER, LICENSED, concert_mode, is_genshin_concert
from .sources.official import load_details, read_feed, select_concert_posts
from .sources.search import search
from .storage import Store
from .verification import Verifier, canonical

log = logging.getLogger(__name__)

MAX_PAGES = 60
SOFT_DEADLINE = 12 * 60  # seconds; optional crawling stops after this
FAILURES_BEFORE_ALARM = 3
MAX_RENDERS = 6
THIN_PAGE = 400  # characters; less than this is a shell filled in by scripts
MAX_LEADS_PER_EMAIL = 20
# Discussion sites: endless concert chatter, no announcements.
_CHATTER = ("reddit.", "fandom.com", "wikipedia.org", "hoyolab.com", "youtube.", "tiktok.", "facebook.", "instagram.",
            "x.com", "twitter.com", "quora.", "pinterest.", "spotify.", "bilibili.", "threads.", "soundcloud.")


_HELP_DESK = re.compile(r"//(?:help|support|faq)\.|help-center|/(?:contact|support|help|faq|qa|privacy|terms)", re.I)


@dataclass
class Report:
    """What happened, for the log and the GitHub job summary."""

    started: str
    dry_run: bool
    sources_ok: list[str] = field(default_factory=list)
    sources_failed: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    posts: list[Post] = field(default_factory=list)
    new: list[dict] = field(default_factory=list)
    updated: list[dict] = field(default_factory=list)
    leads: list[dict] = field(default_factory=list)
    emails_sent: int = 0
    tracked_upcoming: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class _Task:
    url: str
    via: Trust | None = None
    via_url: str = ""
    label: str = ""


class Monitor:
    def __init__(
        self,
        *,
        registry: Registry,
        gazetteer: Gazetteer,
        client: HttpClient,
        store: Store,
        now: datetime,
        deliver: Callable[[list[dict], bool], None],
        deliver_leads: Callable[[list[dict]], None] | None = None,
        render: Callable[[str], str] | None = None,
        search_key: str = "",
        dry_run: bool = False,
    ) -> None:
        self.registry, self.gazetteer, self.client, self.store = registry, gazetteer, client, store
        self.now, self.today = now, now.date()
        self.deliver, self.search_key, self.dry_run = deliver, search_key, dry_run
        self.deliver_leads, self.render, self.renders = deliver_leads, render, 0
        self.verifier = Verifier(registry)
        self.report = Report(tracker.iso(now), dry_run)
        self.candidates: list[Candidate] = []
        self.queue: deque[_Task] = deque()
        self.visited: set[str] = set()
        self.started = time.monotonic()
        self.state: dict = {}

    # ------------------------------------------------------------------ run

    def run(self) -> Report:
        with self.store.lock():
            self.state = self.store.load()
            self._read_feeds()
            self._seed_pages()
            self._search()
            self._crawl()
            self._escalate()
            self._record()
            self._notify()
            self._notify_leads()
        return self.report

    # -------------------------------------------------------------- sources

    def _health(self, name: str, error: str | None) -> None:
        row = self.state["sources"].setdefault(name, {"failures": 0, "last_ok": None, "last_error": None})
        if error is None:
            row.update(failures=0, last_ok=tracker.iso(self.now), last_error=None)
            self.report.sources_ok.append(name)
        else:
            row.update(failures=row["failures"] + 1, last_error=error)
            self.report.sources_failed[name] = error
            log.warning("Source failed: %s: %s", name, error)

    def _escalate(self) -> None:
        """Turn a source that keeps failing into an error, which fails the run."""
        for name in self.report.sources_failed:
            failures = self.state["sources"][name]["failures"]
            if failures >= FAILURES_BEFORE_ALARM:
                self.report.errors.append(f"{name} has failed {failures} runs in a row; check config/sources.toml")

    def _read_feeds(self) -> None:
        posts: list[Post] = []
        names = []
        for feed in self.registry.feeds:
            for lang in feed["languages"]:
                name = f"{feed['name']} [{lang}]"
                names.append(name)
                try:
                    batch = read_feed(self.client, feed, lang)
                except FetchError as exc:
                    self._health(name, str(exc))
                    continue
                self._health(name, None)
                posts.extend(batch)
        if names and all(n in self.report.sources_failed for n in names):
            self.report.errors.append("Every official news feed failed; nothing could be monitored")

        selected = select_concert_posts(posts, self.today, self.registry.lookback_days, self.registry.excluded)
        self.report.posts = selected
        for post in selected:
            self.state["posts"][post.key] = {
                "title": post.title, "url": post.url, "published": post.published, "category": post.category,
            }
            if post.category != "noise":
                self._read_post(post)

    def _read_post(self, post: Post) -> None:
        try:
            load_details(self.client, post)
        except FetchError as exc:
            self.report.notes.append(f"Post details unavailable for {post.url}: {exc}")
        doc = post.body or Document(post.url, post.title, post.intro)
        trust = Trust(
            Tier.FIRST_PARTY,
            [Evidence(1, f'Official HoYoverse news post "{post.title}"', post.url)],
            announced=post.published, post_url=post.url,
        )
        info = blank_info()
        info.update(
            announcement_url=post.url, announcement_date=post.published,
            mode=concert_mode(f"{post.title}\n{doc.text}"),
        )
        self.candidates.append(Candidate(
            "announcement", post.title, 1, post.url, info, list(trust.evidence), post.category == "followup"
        ))
        self._collect(doc, trust)
        for link in doc.links:
            if not self.verifier.is_ignored(link.url) and canonical(link.url) != canonical(post.url):
                self.queue.append(_Task(link.url, trust, post.url))

    def _seed_pages(self) -> None:
        for partner in self.registry.partners:
            self.queue.append(_Task(partner["url"], label=partner["name"]))
        for url, row in self.state["watch"].items():
            evidence = [Evidence(e["tier"], e["reason"], e["url"]) for e in row["evidence"]]
            via = Trust(
                Tier(row["via_tier"]), evidence, organizer=row.get("organizer"), name=row.get("via_name"),
                announced=row.get("announced"), post_url=row.get("post_url"),
            ) if evidence else None
            self.queue.append(_Task(url, via, row.get("via_url", "")))

    # --------------------------------------------------------------- search

    def _search(self) -> None:
        if not self.search_key:
            self.report.notes.append(
                "Web search is off (no TAVILY_API_KEY): only official feeds and registered sites were checked"
            )
            return
        settings = self.registry.search
        trusted = [*self.registry.first_party, *(p["scope"].split("/")[0] for p in self.registry.partners)]
        jobs = [(q, trusted, False) for q in settings.get("official_queries", [])]
        networks = sorted({a.split("/")[0] for a in self.registry.social_accounts})
        if networks:
            jobs += [(q, networks, True) for q in settings.get("social_queries", [])]
        jobs += [(q, None, True) for q in settings.get("queries", [])]
        results, failure, failed = {}, None, 0
        for query, domains, recent in jobs:
            try:
                for hit in search(self.client, self.search_key, query, settings, domains, recent):
                    results.setdefault(canonical(hit.url), hit)
            except FetchError as exc:
                failure, failed = str(exc), failed + 1
                if "HTTP 401" in failure or "HTTP 403" in failure or "HTTP 43" in failure:
                    break  # bad key or used-up quota: more calls will not help
        if failure:
            self.report.notes.append(f"Web search: {failed} of {len(jobs)} queries failed ({failure})")
        self._health("Web search (Tavily)", failure if failure and not results else None)

        budget = int(settings.get("max_lead_pages", 10))
        for url, hit in results.items():
            if self.verifier.is_first_party(url):
                # News posts are covered by the feeds; event pages are not.
                if "/news/" not in url:
                    self.queue.append(_Task(url))
                continue
            if self.verifier.partner_for(url):
                self.queue.append(_Task(url))
                continue
            host = urlsplit(url).hostname or ""
            account = self.verifier.official_account(url)
            if not account and any(c in f"{host}." for c in _CHATTER) or not is_genshin_concert(f"{hit.title} {hit.snippet}"):
                continue
            verdict, reason = self.verifier.judge_lead(f"{hit.title}\n{hit.snippet}")
            if account and verdict == "UNVERIFIED":
                reason = f"Posted at {account}, listed as a HoYoverse account; not confirmed on an official page"
            known = self.state["leads"].get(url)
            row = {
                **(known or {"signals": [], "email": "pending" if verdict == "UNVERIFIED" else "never"}),
                "title": hit.title, "verdict": verdict, "reason": reason,
                "first_seen": known["first_seen"] if known else tracker.iso(self.now),
                "last_seen": tracker.iso(self.now),
            }
            self.state["leads"][url] = row
            if known:
                continue
            if account:
                row["signals"].append(f"Address of a HoYoverse account ({account})")
            elif budget > 0:
                budget -= 1
                self._follow_lead(url, row)
            self.report.leads.append({"url": url, **row})

    def _follow_lead(self, url: str, row: dict) -> None:
        """An untrusted article may link to an official event page we do not know.

        That page is then judged on its own address; the article adds no trust.
        """
        try:
            doc = fetch_document(self.client, url)
        except FetchError as exc:
            log.info("Lead not readable: %s", exc)
            return
        for pattern, label in ((LICENSED, "Page claims"), (DISCLAIMER, "Caution, page says")):
            match = pattern.search(doc.text)
            if match:
                row["signals"].append(f'{label} "{" ".join(match.group().split())}"')
        for link in doc.links:
            host = urlsplit(link.url).hostname or ""
            if self.verifier.is_first_party(link.url) and (host.startswith("act.") or "concert" in link.url.lower()):
                self.queue.append(_Task(link.url))

    # ---------------------------------------------------------------- pages

    def _crawl(self) -> None:
        while self.queue:
            task = self.queue.popleft()
            key = canonical(task.url)
            if key in self.visited:
                continue
            if len(self.visited) >= MAX_PAGES or time.monotonic() - self.started > SOFT_DEADLINE:
                self.report.notes.append(f"Page limit reached; {len(self.queue) + 1} links left for the next run")
                return
            self.visited.add(key)
            try:
                self._visit(task)
            except (StoppedRedirect, RobotsDisallowed) as exc:
                log.info("Skipped: %s", exc)
                if task.label:
                    self._health(task.label, str(exc))
            except FetchError as exc:
                if task.label:
                    self._health(task.label, str(exc))
                else:
                    self.report.notes.append(f"Page unavailable: {exc}")

    def _visit(self, task: _Task) -> None:
        doc = fetch_document(
            self.client, task.url, is_first_party=self.verifier.is_first_party, stop_if=self.verifier.is_ignored
        )
        self.visited.add(canonical(doc.url))
        trust = self.verifier.assess(doc, task.via, task.via_url)
        # Only pages with a registered address or an official link pointing to
        # them are worth running scripts for; search finds never are.
        vouched = trust.tier != Tier.UNTRUSTED or self.verifier.partner_for(doc.url) is not None
        if vouched and len(doc.text.strip()) < THIN_PAGE:
            rendered = self._render(doc)
            if rendered:
                doc, trust = rendered, self.verifier.assess(rendered, task.via, task.via_url)
        if task.label:
            if trust.tier == Tier.UNTRUSTED:
                self._health(task.label, "Licence notice missing or site moved; no longer trusted")
                return
            self._health(task.label, None)
        if trust.tier == Tier.UNTRUSTED:
            return
        concert_page = self.verifier.is_official_concert_page(doc)
        found = self._collect(doc, trust) if concert_page else []
        if trust.tier <= Tier.PARTNER:
            self._check_shows(doc, bool(found))
        if not concert_page:
            return

        if trust.tier == Tier.FIRST_PARTY:
            self._watch(doc, task)
            if not found and not task.via:
                self._page_without_shows(doc, trust)
            for link in doc.links:
                skip = self.verifier.is_first_party(link.url) or self.verifier.is_ignored(link.url)
                if not skip and not _HELP_DESK.search(link.url):
                    self.queue.append(_Task(link.url, trust, doc.url))
        elif found and trust.tier == Tier.LINKED:
            self._watch(doc, task)
        elif trust.tier == Tier.PARTNER:
            # Partner sites open a new section per tour, e.g. /gc2024/. Only its
            # front page: news and goods pages carry dates that are not shows.
            for link in doc.links:
                same_site = self.verifier.partner_for(link.url) is self.verifier.partner_for(doc.url)
                path = urlsplit(link.url).path.strip("/")
                if same_site and "/" not in path and self._names_current_year(path):
                    self.queue.append(_Task(link.url))
            for info in found:
                if info["ticket_url"]:
                    self.queue.append(_Task(info["ticket_url"], trust, doc.url))

    def _render(self, doc: Document) -> Document | None:
        """The page as a browser shows it, or None if that is not possible."""
        if self.render is None or self.renders >= MAX_RENDERS or time.monotonic() - self.started > SOFT_DEADLINE:
            return None
        self.renders += 1
        try:
            return parse_html(self.render(doc.url), doc.url)
        except BrowserUnavailable as exc:
            self.render = None
            self.report.notes.append(f"Pages that need JavaScript were not read: {exc}")
        except FetchError as exc:
            self.report.notes.append(f"Page needs JavaScript and could not be read: {exc}")
        return None

    def _check_shows(self, doc: Document, found: bool) -> None:
        """Notice a page that still opens but whose shows can no longer be read."""
        url = canonical(doc.url)
        name = f"Shows on {url}"
        expected = any(
            e["kind"] == "performance" and url in e["source_urls"] and not tracker.is_over(e, self.today)
            for e in self.state["events"].values()
        )
        if expected and not found:
            self._health(name, "Upcoming shows were listed here before, now none can be read (format change?)")
        else:
            self.state["sources"].pop(name, None)

    def _watch(self, doc: Document, task: _Task) -> None:
        """Re-read this page on later runs, with the trust it has now."""
        via = task.via
        self.state["watch"].setdefault(canonical(doc.url), {
            "added": tracker.iso(self.now),
            "via_url": task.via_url,
            "via_tier": int(via.tier) if via else int(Tier.UNTRUSTED),
            "via_name": via.name if via else None,
            "organizer": via.organizer if via else None,
            "announced": via.announced if via else None,
            "post_url": via.post_url if via else None,
            "evidence": [{"tier": e.tier, "reason": e.reason, "url": e.url} for e in via.evidence] if via else [],
        })

    def _page_without_shows(self, doc: Document, trust: Trust) -> None:
        """An official concert page found by search, with no readable shows.

        Old tour pages stay online for years, so an alert needs a sign that the
        page is current: an upcoming date, or this or next year in its title.
        """
        upcoming = any((d.end or d.start) >= self.today for d in find_dates(doc.text))
        if not upcoming and not self._names_current_year(doc.title):
            log.info("Official concert page without upcoming dates: %s", canonical(doc.url))
            return
        info = blank_info()
        info.update(announcement_url=canonical(doc.url), announcement_date=self.today.isoformat(),
                    mode=concert_mode(doc.text))
        self.candidates.append(Candidate(
            "announcement", _event_name(doc), 1, canonical(doc.url), info, list(trust.evidence), followup=True
        ))

    def _names_current_year(self, text: str) -> bool:
        return any(str(year) in text for year in (self.today.year, self.today.year + 1))

    def _collect(self, doc: Document, trust: Trust) -> list[dict]:
        use_text = self.verifier.may_read_text(doc, trust)
        section = self.verifier.own_section(doc, trust)
        if section:
            doc, use_text = section, True
        found = extract_performances(doc, self.gazetteer, self.today, use_text=use_text)
        for info in found:
            info["organizer"] = info["organizer"] or trust.organizer
            info["announcement_date"] = trust.announced
            if trust.post_url or trust.tier == Tier.FIRST_PARTY:
                info["announcement_url"] = trust.post_url or canonical(doc.url)
            self.candidates.append(Candidate(
                "performance", _event_name(doc), int(trust.tier), doc.url, info, list(trust.evidence)
            ))
        return found

    # -------------------------------------------------------------- results

    def _record(self) -> None:
        events = self.state["events"]
        for candidate in (c for c in self.candidates if c.kind == "announcement"):
            outcome = tracker.record_announcement(events, candidate, self.now)
            if outcome == "follow-up":
                self.report.notes.append(f"Follow-up to a known announcement, no alert: {candidate.name}")

        def order(c: Candidate) -> tuple:
            length = (c.info["end_date"] or c.info["date"]) > c.info["date"]
            return (c.tier, not length, c.info["date"])

        for candidate in sorted((c for c in self.candidates if c.kind == "performance"), key=order):
            tracker.record_performance(events, candidate, self.now)
        tracker.prune(self.state, self.today)
        self.state["meta"]["last_run_at"] = tracker.iso(self.now)
        self.report.tracked_upcoming = sum(
            e["kind"] == "performance" and not tracker.is_over(e, self.today) for e in events.values()
        )

    def _notify(self) -> None:
        events = self.state["events"]
        # Save first: if the email step crashes, the discoveries are kept and
        # stay "pending" for the next run.
        self._save()
        for update in (False, True):
            pending = tracker.pending_updates if update else tracker.pending_new
            ids = pending(events, self.today)
            batch = [events[i] for i in ids]
            (self.report.updated if update else self.report.new).extend(batch)
            if not batch:
                continue
            try:
                self.deliver(batch, update)
            except (DeliveryError, ConfigError) as exc:
                self.report.errors.append(f"Email not sent, will retry on the next run: {exc}")
                continue
            if not self.dry_run:
                self.report.emails_sent += 1
                tracker.mark_sent(events, ids, self.now)
                self._save()
        self._save()

    def _notify_leads(self) -> None:
        """Unconfirmed finds: a separate email, at most one a day."""
        if self.deliver_leads is None or not self.registry.unverified_email:
            return
        if self.state["meta"].get("last_leads_email") == self.today.isoformat():
            return
        pending = [
            {"url": u, **r} for u, r in self.state["leads"].items()
            if r.get("email") == "pending" and r["verdict"] == "UNVERIFIED"
        ]
        # Finds with something in their favour first, then the newest.
        pending.sort(key=lambda r: r["first_seen"], reverse=True)
        pending.sort(key=lambda r: not has_good_sign(r))
        batch = pending[:MAX_LEADS_PER_EMAIL]
        if not batch:
            return
        try:
            self.deliver_leads(batch)
        except (DeliveryError, ConfigError) as exc:
            self.report.errors.append(f"Email not sent, will retry on the next run: {exc}")
            return
        if not self.dry_run:
            self.report.emails_sent += 1
            for row in batch:
                self.state["leads"][row["url"]]["email"] = "sent"
            self.state["meta"]["last_leads_email"] = self.today.isoformat()
            self._save()

    def _save(self) -> None:
        if not self.dry_run:
            self.store.save(self.state)


def _event_name(doc: Document) -> str:
    """Event name from structured data if there is exactly one, else from the title."""
    names = {str(n.get("name")) for n in doc.jsonld if is_genshin_concert(str(n.get("name")))}
    name = names.pop() if len(names) == 1 else re.split(r"\s*[|｜]\s*|\s+[–—-]\s+(?:official|tickets?)\b", doc.title,
                                                       maxsplit=1, flags=re.I)[0]
    return " ".join(name.split())[:160] or "Genshin Impact concert"
