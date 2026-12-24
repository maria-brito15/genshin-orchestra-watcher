"""Web search through Tavily. Results are only *leads*: they are never trusted."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..http import FetchError, HttpClient, is_web_url

log = logging.getLogger(__name__)

API_URL = "https://api.tavily.com/search"


@dataclass(frozen=True)
class SearchResult:
    url: str
    title: str
    snippet: str


def search(
    client: HttpClient, api_key: str, query: str, settings: dict, include_domains: list[str] | None = None,
    recent: bool = False,
) -> list[SearchResult]:
    payload: dict = {
        "query": query,
        "search_depth": "basic",  # 1 credit
        "max_results": int(settings.get("max_results", 10)),
    }
    if include_domains:
        payload["include_domains"] = include_domains
    if (recent or not include_domains) and settings.get("time_range"):
        payload["time_range"] = settings["time_range"]
    data = client.post_json(API_URL, payload, {"Authorization": f"Bearer {api_key}"})
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise FetchError("Unexpected response from the search API")
    results = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("url"), str) and is_web_url(row["url"]):
            title = " ".join(str(row.get("title") or "").split())[:200]
            results.append(SearchResult(row["url"], title, str(row.get("content") or "")[:3000]))
    return results
