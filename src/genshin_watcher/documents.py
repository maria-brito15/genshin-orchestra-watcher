"""Turn web pages into `Document` objects (text, links, structured data).

Scripts are never executed here (see browser.py). HoYoverse event pages are empty shells whose text
lives in a public translation file, so for those the file is read directly.
"""

from __future__ import annotations

import html
import json
import logging
import re
from collections.abc import Callable
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from .http import FetchError, HttpClient, Response, is_web_url
from .models import Document, Link

log = logging.getLogger(__name__)

_SKIP = {"script", "style", "noscript", "template", "svg", "head"}
_BLOCK = {
    "p", "div", "li", "ul", "ol", "br", "tr", "td", "th", "table", "section", "article", "header",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt", "dd", "a", "button", "main", "nav",
}
_SCRIPT_HINT = re.compile(r"config|index|main", re.I)
_I18N_KEY = re.compile(r'key\\*"?\s*:\s*\\*"(m20\d{6}[a-z0-9]+)\\*"')
_BIZ = re.compile(r'(?:game_)?biz\\*"?\s*[:=]\s*\\*"?([a-z0-9]+_[a-z]+)')
_COMPONENT = re.compile(r"^(h5-|pc-)?(pz-.{10})-")
_URL = re.compile(r"https?://[^\s\"'<>\\(){}、，。）]+")
_ASSET = re.compile(r"\.(?:png|jpe?g|gif|webp|svg|css|js|ico|mp[34]|woff2?|ttf|json|pdf)(?:$|\?)", re.I)


def _clean(text: str) -> str:
    text = text.replace("\xa0", " ").replace("　", " ")
    return re.sub(r"[ \t]+", " ", text)


def parse_html(markup: str, url: str) -> Document:
    soup = BeautifulSoup(markup, "html.parser")
    title = ""
    if soup.title:
        title = _clean(soup.title.get_text()).strip()
    if not title:
        og = soup.find("meta", property="og:title")
        title = str(og.get("content") or "").strip() if isinstance(og, Tag) else ""

    jsonld: list[dict] = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            _collect_jsonld(json.loads(script.string or ""), jsonld)
        except (ValueError, RecursionError):
            log.info("Ignoring invalid structured data on %s", urlsplit(url).hostname)

    parts: list[str] = []
    links: list[Link] = []
    length = 0

    def emit(text: str) -> None:
        nonlocal length
        parts.append(text)
        length += len(text)

    # Iterative walk: hostile pages can nest deeper than the recursion limit.
    stack: list[tuple[str, object]] = [("enter", soup.body or soup)]
    while stack:
        action, node = stack.pop()
        if action == "break":
            emit("\n")
        elif isinstance(node, NavigableString):
            if not isinstance(node, Comment):
                emit(re.sub(r"\s+", " ", _clean(str(node))))
        elif isinstance(node, Tag) and node.name not in _SKIP:
            if node.name == "a" and node.get("href"):
                target = urldefrag(urljoin(url, str(node["href"]).strip()))[0]
                if is_web_url(target):
                    links.append(Link(target, node.get_text(" ", strip=True)[:200], length))
            if node.name in _BLOCK:
                emit("\n")
                stack.append(("break", None))
            stack.extend(("enter", child) for child in reversed(list(node.children)))
    return Document(url, title, "".join(parts), links, jsonld)


def _collect_jsonld(node: object, out: list[dict], depth: int = 0) -> None:
    """Find schema.org Event objects at any (sane) depth."""
    if depth > 8:
        return
    if isinstance(node, list):
        for item in node[:500]:
            _collect_jsonld(item, out, depth + 1)
    elif isinstance(node, dict):
        kinds = node.get("@type")
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if any(isinstance(k, str) and k.endswith(("Event", "Festival")) for k in kinds):
            out.append(node)
        for value in node.values():
            if isinstance(value, (dict, list)):
                _collect_jsonld(value, out, depth + 1)


def html_to_text(fragment: str) -> str:
    return parse_html(f"<body>{fragment}</body>", "https://invalid.example/").text if "<" in fragment \
        else html.unescape(fragment)


def find_urls(text: str) -> list[str]:
    """Non-asset URLs in free text, in order, without duplicates."""
    found = (u.rstrip(".,;:!?)]>") for u in _URL.findall(html.unescape(text)))
    return list(dict.fromkeys(u for u in found if is_web_url(u) and not _ASSET.search(u)))


def fetch_document(
    client: HttpClient, url: str, *, is_first_party: Callable[[str], bool] = lambda _: False,
    stop_if: Callable[[str], bool] | None = None,
) -> Document:
    response = client.get(url, stop_if=stop_if)
    kind = response.content_type.lower()
    if kind and "html" not in kind and "text/plain" not in kind:
        raise FetchError(f"Unsupported content type {kind.split(';')[0]}")
    doc = parse_html(response.text, response.url)
    if is_first_party(response.url) and len(doc.text.strip()) < 400:
        try:
            enriched = _event_page(client, response, doc)
        except FetchError as exc:
            log.warning("Could not read the text file of an official event page: %s", exc)
            enriched = None
        if enriched:
            return enriched
    return doc


def _event_page(client: HttpClient, response: Response, shell: Document) -> Document | None:
    """Read a HoYoverse event page through its translation file."""
    origin = urlsplit(response.url).hostname or ""
    domain = ".".join(origin.split(".")[-2:])
    soup = BeautifulSoup(response.text, "html.parser")
    scripts = [urljoin(response.url, str(s["src"])) for s in soup.find_all("script", src=True)]
    scripts = [
        s for s in scripts
        if (urlsplit(s).hostname or "").endswith("act." + domain) and _SCRIPT_HINT.search(s.rsplit("/", 1)[-1])
    ]
    for script in scripts[:4]:
        source = client.get(script).text
        key = _I18N_KEY.search(source)
        if not key:
            continue
        biz = _BIZ.search(source)
        default_biz = "hk4e_cn" if domain == "mihoyo.com" else "hk4e_global"
        base = f"https://webstatic.{domain}/admin/mi18n/{biz.group(1) if biz else default_biz}/{key[1]}/{key[1]}"
        for lang in ("en-us", "zh-cn", "ja-jp"):
            try:
                strings = client.get(f"{base}-{lang}.json").json()
            except FetchError as exc:
                log.info("No %s text for official event page: %s", lang, exc)
                continue
            if isinstance(strings, dict):
                return build_event_page(response.url, shell.title, source, strings)
    return None


def build_event_page(url: str, title: str, layout: str, strings: dict) -> Document:
    """Order translation strings the way the page shows them.

    The layout script lists components top to bottom and each string is keyed
    by its component, so sorting by first appearance restores reading order.
    """
    placed: list[tuple[int, int, str]] = []
    links: list[Link] = []
    for index, (key, value) in enumerate(strings.items()):
        if not isinstance(value, str) or not value.strip():
            continue
        urls = find_urls(value)
        if urls:
            links.extend(Link(u) for u in urls)
        if value.lstrip().startswith(("http", "{")) or key.startswith("h5-"):
            continue
        match = _COMPONENT.match(key)
        position = layout.find(match.group(2) if match else key)
        placed.append((position if position >= 0 else len(layout), index, html_to_text(value).strip()))
    placed.sort(key=lambda item: item[:2])
    links.extend(Link(u) for u in find_urls(layout))
    unique = {link.url: link for link in reversed(links)}
    base = strings.get("baseinfo-title")
    name = base if isinstance(base, str) and base.strip() else title
    text = "\n".join(_clean(p[2]) for p in placed)
    return Document(url, _clean(title or name), text, list(reversed(unique.values())), [])
