"""Official news feeds: the JSON behind the game's own news pages."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta

from ..documents import find_urls, html_to_text, parse_html
from ..http import FetchError, HttpClient
from ..models import Document, Link, Post
from ..relevance import classify_official_post

log = logging.getLogger(__name__)


def read_feed(client: HttpClient, feed: dict, lang: str) -> list[Post]:
    """All posts on the first page of a feed, newest first.

    Raises FetchError when the feed is unreachable *or* no longer looks like a
    feed, so that a silent format change is reported instead of hidden.
    """
    url = feed["url"].replace("{lang}", lang)
    headers = {"x-rpc-language": lang} if feed["kind"] == "hoyolab" else None
    payload = client.get(url, headers=headers).json()
    try:
        rows = payload["data"]["list"]  # type: ignore[index, call-overload]
    except (KeyError, TypeError, IndexError):
        rows = None
    if not isinstance(rows, list) or not rows:
        raise FetchError(f"Feed returned no posts (format change?): {feed['name']} [{lang}]")
    parse = _website_post if feed["kind"] == "website" else _hoyolab_post
    posts = []
    for row in rows:
        try:
            posts.append(parse(feed, lang, row))
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("Skipping a malformed post in %s [%s]: %s", feed["name"], lang, type(exc).__name__)
    if not posts:
        raise FetchError(f"No readable posts (format change?): {feed['name']} [{lang}]")
    return posts


def _website_post(feed: dict, lang: str, row: dict) -> Post:
    number = int(row["iInfoId"])
    short = {"zh-tw": "zh-tw", "pt-pt": "pt"}.get(lang, lang.split("-")[0])
    url = feed["post_url"].replace("{short}", short).replace("{id}", str(number))
    title = " ".join(str(row["sTitle"]).split())
    body = parse_html(f"<body>{row.get('sContent') or ''}</body>", url)
    body.title = title
    known = {link.url for link in body.links}
    body.links.extend(Link(u) for u in find_urls(body.text) if u not in known)
    # One post has the same number in every language of the site.
    site = "cn" if lang == "zh-cn" else "web"
    return Post(
        key=f"{site}:{number}", feed=site, lang=lang, title=title,
        intro=html_to_text(str(row.get("sIntro") or ""))[:1000], url=url,
        published=datetime.fromisoformat(str(row["dtStartTime"])).date().isoformat(), body=body,
    )


def _hoyolab_post(feed: dict, lang: str, row: dict) -> Post:
    post = row["post"]
    number = int(post["post_id"])
    title = " ".join(str(post["subject"]).split())
    url = feed["post_url"].replace("{id}", str(number))
    content = str(post.get("content") or "")
    body = Document(url, title, content, [Link(u) for u in find_urls(content)])
    return Post(
        key=f"hoyolab:{number}", feed="hoyolab", lang=lang, title=title, intro=content[:1000], url=url,
        published=datetime.fromtimestamp(int(post["created_at"]), UTC).date().isoformat(), body=body,
        detail_url=feed["detail_url"].replace("{id}", str(number)),
    )


def load_details(client: HttpClient, post: Post) -> None:
    """HoYoLAB lists omit links and line breaks; fetch the full post."""
    if not post.detail_url:
        return
    payload = client.get(post.detail_url, headers={"x-rpc-language": post.lang}).json()
    try:
        raw = payload["data"]["post"]["post"]["structured_content"]  # type: ignore[index, call-overload]
        operations = json.loads(raw) if raw else []
    except (KeyError, TypeError, ValueError):
        raise FetchError(f"Unexpected HoYoLAB post format for {post.key}") from None
    text, links = "", []
    for op in operations if isinstance(operations, list) else []:
        insert = op.get("insert") if isinstance(op, dict) else None
        if not isinstance(insert, str):
            continue
        target = (op.get("attributes") or {}).get("link")
        if isinstance(target, str):
            links.append(Link(target, insert.strip(), len(text)))
        text += insert
    if text.strip():
        known = {link.url for link in links}
        links.extend(Link(u) for u in find_urls(text) if u not in known)
        post.body = Document(post.url, post.title, text, links)


def select_concert_posts(
    posts: list[Post], today: date, lookback_days: int, excluded: tuple[str, ...]
) -> list[Post]:
    """Recent posts about concerts, one per post number, with their category.

    The wording rules differ by language, so a post is only treated as a fresh
    announcement when no language version marks it as a follow-up or as noise.
    """
    oldest = (today - timedelta(days=lookback_days)).isoformat()
    groups: dict[str, list[Post]] = {}
    for post in posts:
        if post.published < oldest:
            continue
        post.category = classify_official_post(post.title, post.intro, excluded)
        if post.category != "unrelated":
            groups.setdefault(post.key, []).append(post)
    selected = []
    for versions in groups.values():
        versions.sort(key=lambda p: p.lang != "en-us")
        best = versions[0]
        seen = {p.category for p in versions}
        best.category = next(c for c in ("noise", "followup", "announcement") if c in seen)
        selected.append(best)
    return sorted(selected, key=lambda p: (p.published, p.key))
