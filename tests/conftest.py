from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from genshin_watcher.config import load_cities, load_registry
from genshin_watcher.extraction import Gazetteer
from genshin_watcher.http import FetchError, Response, StoppedRedirect
from genshin_watcher.pipeline import Monitor
from genshin_watcher.storage import Store

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def registry():
    return load_registry(ROOT / "config" / "sources.toml")


@pytest.fixture(scope="session")
def gazetteer():
    return Gazetteer(load_cities(ROOT / "config" / "cities.toml"))


class FakeWeb:
    """Stands in for HttpClient: no test touches the network."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[str, str]] = {}
        self.redirects: dict[str, str] = {}
        self.search_results: object = {"results": []}
        self.requested: list[str] = []
        self.queries: list[dict] = []

    def add(self, url: str, body: object, kind: str = "text/html") -> None:
        if not isinstance(body, str):
            body, kind = json.dumps(body), "application/json"
        self.pages[url] = (body, kind)

    def get(self, url, *, headers=None, stop_if=None):
        self.requested.append(url)
        while url in self.redirects:
            url = self.redirects[url]
            if stop_if and stop_if(url):
                raise StoppedRedirect(url)
        if url not in self.pages:
            raise FetchError(f"HTTP 404 from {url}")
        body, kind = self.pages[url]
        return Response(url, 200, kind, body.encode(), "utf-8")

    def post_json(self, url, payload, headers):
        self.queries.append(payload)
        if isinstance(self.search_results, Exception):
            raise self.search_results
        return self.search_results


EVENT_PAGE = "https://act.hoyoverse.com/puzzle/hk4e/pz_BBKuNRQ_kM/index.html"
QUIET = {"data": {"list": [{"iInfoId": 1, "sTitle": "Version 4.8 Update Details", "sIntro": "", "sContent": "",
                            "dtStartTime": "2024-07-10 12:00:00"}]}}


def strings(**changes: str) -> dict:
    data = json.loads(fixture("event_page_2024_strings.json"))
    data.update(changes)
    return data


@pytest.fixture
def web(registry):
    """The official sources as they were right after the 2024 tour was announced."""
    fake = FakeWeb()
    for feed in registry.feeds:
        for lang in feed["languages"]:
            url = feed["url"].replace("{lang}", lang)
            if feed["kind"] == "website":
                fake.add(url, QUIET)
            else:
                fake.add(url, json.loads(fixture("hoyolab_feed_2024-07.json")))
    fake.add("https://bbs-api-os.hoyolab.com/community/post/wapi/getPostFull?post_id=31001372",
             json.loads(fixture("hoyolab_post_31001372.json")))
    fake.redirects["https://hoyo.link/eM8jFQAL"] = EVENT_PAGE + "?utm_source=hoyolab&utm_medium=post"
    fake.add(EVENT_PAGE, fixture("event_page_2024.html"))
    fake.add(EVENT_PAGE + "?utm_source=hoyolab&utm_medium=post", fixture("event_page_2024.html"))
    fake.add("https://act.hoyoverse.com/puzzle/hk4e/pz_BBKuNRQ_kM/config.8d7f3937.js",
             fixture("event_page_2024_config.js"), "application/javascript")
    base = "https://webstatic.hoyoverse.com/admin/mi18n/hk4e_global/m20240611hy392em0ow/m20240611hy392em0ow"
    fake.add(f"{base}-en-us.json", strings())
    fake.add("https://www.genshinconcert.live/", fixture("partner_europe.html"))
    fake.add("https://genshin-symphony.com/", fixture("partner_japan_2024.html"))
    fake.add("https://genshin-symphony.com/gc2024/", fixture("partner_japan_2024.html"))
    fake.add("https://www.genshinconcert.com/", fixture("partner_americas.html"))
    fake.redirects["https://to.livet.one/GSCONCERT2024"] = "https://www.ticketlink.co.kr/product/50870"
    fake.add("https://www.ticketlink.co.kr/product/50870", fixture("ticket_shop_seoul.html"))
    return fake


class Outbox:
    def __init__(self) -> None:
        self.sent: list[tuple[list[dict], bool]] = []
        self.error: Exception | None = None

    def __call__(self, events, update):
        if self.error:
            raise self.error
        self.sent.append((json.loads(json.dumps(events)), update))


@pytest.fixture
def outbox():
    return Outbox()


@pytest.fixture
def run(web, outbox, registry, gazetteer, tmp_path):
    def _run(day: str = "2024-07-14", **options):
        return Monitor(
            registry=registry, gazetteer=gazetteer, client=web, store=Store(tmp_path / "seen_events.json"),
            now=datetime.fromisoformat(f"{day}T19:00:00").replace(tzinfo=UTC), deliver=outbox, **options,
        ).run()
    _run.path = tmp_path / "seen_events.json"
    return _run
