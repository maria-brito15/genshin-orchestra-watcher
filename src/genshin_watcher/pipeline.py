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
from .config import ConfigError, Registry
from .documents import fetch_document
from .extraction import Gazetteer, blank_info, extract_performances, find_dates
from .http import FetchError, HttpClient, RobotsDisallowed, StoppedRedirect
from .models import Candidate, Document, Evidence, Post, Tier, Trust
from .notify import DeliveryError
from .relevance import concert_mode, is_genshin_concert
from .sources.official import load_details, read_feed, select_concert_posts
from .sources.search import search
from .storage import Store
from .verification import Verifier, canonical

log = logging.getLogger(__name__)

MAX_PAGES = 60
SOFT_DEADLINE = 12 * 60  # seconds; optional crawling stops after this
FAILURES_BEFORE_ALARM = 3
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
        search_key: str = "",
        dry_run: bool = False,
    ) -> None:
        self.registry, self.gazetteer, self.client, self.store = registry, gazetteer, client, store
        self.now, self.today = now, now.date()
        self.deliver, self.search_key, self.dry_run = deliver, search_key, dry_run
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
            self._record()
            self._notify()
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
        for name in names:
            failures = self.state["sources"][name]["failures"]
            if failures >= FAILURES_BEFORE_ALARM:
                self.report.errors.append(f"{name} has failed {failures} runs in a row; check config/sources.toml")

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
        jobs = [(q, trusted) for q in settings.get("official_queries", [])]
        jobs += [(q, None) for q in settings.get("queries", [])]
        results, failure, failed = {}, None, 0
        for query, domains in jobs:
            try:
                for hit in search(self.client, self.search_key, query, settings, domains):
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
            if any(c in f"{host}." for c in _CHATTER) or not is_genshin_concert(f"{hit.title} {hit.snippet}"):
                continue
            verdict, reason = self.verifier.judge_lead(f"{hit.title}\n{hit.snippet}")
            known = self.state["leads"].get(url)
            row = {
                "title": hit.title, "verdict": verdict, "reason": reason,
                "first_seen": known["first_seen"] if known else tracker.iso(self.now),
                "last_seen": tracker.iso(self.now),
            }
            self.state["leads"][url] = row
            if known:
                continue
            self.report.leads.append({"url": url, **row})
            if budget > 0:
                budget -= 1
                self._follow_lead(url)

    def _follow_lead(self, url: str) -> None:
        """An untrusted article may link to an official event page we do not know.

        That page is then judged on its own address; the article adds no trust.
        """
        try:
            doc = fetch_document(self.client, url)
        except FetchError as exc:
            log.info("Lead not readable: %s", exc)
            return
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
        if task.label:
            if trust.tier == Tier.UNTRUSTED:
                self._health(task.label, "Licence notice missing or site moved; no longer trusted")
                return
            self._health(task.label, None)
        if trust.tier == Tier.UNTRUSTED or not self.verifier.is_official_concert_page(doc):
            return
        found = self._collect(doc, trust)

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

    def _save(self) -> None:
        if not self.dry_run:
            self.store.save(self.state)


def _event_name(doc: Document) -> str:
    """Event name from structured data if there is exactly one, else from the title."""
    names = {str(n.get("name")) for n in doc.jsonld if is_genshin_concert(str(n.get("name")))}
    name = names.pop() if len(names) == 1 else re.split(r"\s*[|｜]\s*|\s+[–—-]\s+(?:official|tickets?)\b", doc.title,
                                                       maxsplit=1, flags=re.I)[0]
    return " ".join(name.split())[:160] or "Genshin Impact concert"
