"""Polite, defensive HTTP client.

Every request has a timeout, a size limit, retries with exponential backoff,
a per-host delay and a robots.txt check. Redirects are followed by hand so
that each hop is validated: pages we read are untrusted and must not be able
to send the watcher to an internal address.
"""

from __future__ import annotations

import email.utils
import ipaddress
import json
import logging
import random
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests

log = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; GenshinOrchestraWatcher/1.0)"
ROBOTS_AGENT = "GenshinOrchestraWatcher"
TIMEOUT = (10, 30)
MAX_BYTES = 12 * 1024 * 1024
MAX_REDIRECTS = 6
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


class FetchError(Exception):
    """A request failed for good."""


class UnsafeURL(FetchError):
    """The URL points somewhere the watcher must not go."""


class RobotsDisallowed(FetchError):
    """robots.txt does not allow this URL."""


class StoppedRedirect(FetchError):
    """A redirect led to a host the caller is not interested in."""


@dataclass
class Response:
    url: str
    status: int
    content_type: str
    body: bytes
    encoding: str | None = None

    @property
    def text(self) -> str:
        return self.body.decode(self.encoding or "utf-8", errors="replace")

    def json(self) -> object:
        try:
            return json.loads(self.body)
        except ValueError as exc:
            raise FetchError(f"Invalid JSON from {safe_url(self.url)}") from exc


def safe_url(url: str) -> str:
    """URL without query string, for logs."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or '?'}{parts.path}"


def is_web_url(url: str) -> bool:
    """Syntactic check only: an http(s) URL with a real host and no credentials."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    return (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and "." in parts.hostname
        and not parts.username
        and not parts.password
        and port in (None, 80, 443)
    )


def check_public(url: str) -> None:
    """Reject anything that is not a public web address."""
    if not is_web_url(url):
        raise UnsafeURL(f"Refusing URL {safe_url(url)}")
    host = urlsplit(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as exc:
        raise requests.ConnectionError(f"DNS lookup failed for {host}") from exc
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise UnsafeURL(f"Refusing non-public address for {host}")


class HttpClient:
    def __init__(
        self,
        *,
        retries: int = 3,
        host_delay: float = 1.0,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        check: Callable[[str], None] = check_public,
    ) -> None:
        self.retries = retries
        self.host_delay = host_delay
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self._sleep = sleep
        self._check = check
        self._last: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}

    # -- public API -----------------------------------------------------

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        stop_if: Callable[[str], bool] | None = None,
    ) -> Response:
        """GET a URL. `stop_if` can veto a redirect target before it is fetched."""
        for _ in range(MAX_REDIRECTS):
            self._check(url)
            if not self._allowed(url):
                raise RobotsDisallowed(f"robots.txt disallows {safe_url(url)}")
            result = self._with_retries("GET", url, headers=headers)
            if isinstance(result, Response):
                return result
            url = urljoin(url, result)
            if stop_if and stop_if(url):
                raise StoppedRedirect(f"Not following redirect to {urlsplit(url).hostname}")
        raise FetchError("Too many redirects")

    def post_json(self, url: str, payload: dict, headers: dict[str, str]) -> object:
        """POST to a documented API (robots.txt is about crawling, so not checked)."""
        self._check(url)
        result = self._with_retries("POST", url, headers=headers, payload=payload)
        if not isinstance(result, Response):
            raise FetchError(f"Unexpected redirect from {safe_url(url)}")
        return result.json()

    # -- internals ------------------------------------------------------

    def _with_retries(
        self, method: str, url: str, *, headers: dict | None = None, payload: dict | None = None
    ) -> Response | str:
        """Return the response, or the Location of a redirect."""
        error = "no attempt made"
        for attempt in range(self.retries + 1):
            retry_after = None
            try:
                self._throttle(url)
                with self.session.request(
                    method, url, headers=headers, json=payload, timeout=TIMEOUT,
                    allow_redirects=False, stream=True,
                ) as raw:
                    if raw.is_redirect and raw.headers.get("Location"):
                        return raw.headers["Location"]
                    if raw.status_code < 400:
                        return self._read(raw, url)
                    error = f"HTTP {raw.status_code}"
                    if raw.status_code not in RETRY_STATUS:
                        break
                    retry_after = _retry_after(raw.headers.get("Retry-After"))
            except requests.RequestException as exc:
                # Only the class: exception text can contain full URLs.
                error = type(exc).__name__
            if attempt < self.retries:
                delay = retry_after if retry_after is not None else 2**attempt + random.random()  # noqa: S311
                log.info("%s for %s; retrying in %.1fs", error, safe_url(url), delay)
                self._sleep(delay)
        raise FetchError(f"{error} from {safe_url(url)}")

    @staticmethod
    def _read(raw: requests.Response, url: str) -> Response:
        body = bytearray()
        for chunk in raw.iter_content(65536):
            body += chunk
            if len(body) > MAX_BYTES:
                raise FetchError(f"Response too large from {safe_url(url)}")
        content_type = raw.headers.get("Content-Type", "")
        # requests guesses latin-1 for text/* without a charset; prefer UTF-8.
        encoding = raw.encoding if "charset" in content_type.lower() else None
        try:
            "".encode(encoding or "utf-8")
        except LookupError:
            encoding = None
        return Response(url, raw.status_code, content_type, bytes(body), encoding)

    def _throttle(self, url: str) -> None:
        host = urlsplit(url).hostname or ""
        wait = self._last.get(host, float("-inf")) + self.host_delay - time.monotonic()
        if wait > 0:
            self._sleep(wait)
        self._last[host] = time.monotonic()

    def _allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            self._robots[origin] = self._load_robots(origin)
        rules = self._robots[origin]
        return rules is not None and rules.can_fetch(ROBOTS_AGENT, url)

    def _load_robots(self, origin: str) -> RobotFileParser | None:
        """RFC 9309: 4xx means no restrictions, an unreachable file means keep out."""
        rules = RobotFileParser()
        rules.modified()  # an empty, "already read" parser allows everything
        url = origin + "/robots.txt"
        try:
            for _ in range(MAX_REDIRECTS):
                self._check(url)
                result = self._with_retries("GET", url)
                if isinstance(result, Response):
                    if "html" not in result.content_type.lower():
                        rules.parse(result.text.splitlines())
                    return rules
                url = urljoin(url, result)
            return rules
        except UnsafeURL:
            return None
        except FetchError as exc:
            if str(exc).startswith("HTTP 4") and not str(exc).startswith("HTTP 429"):
                return rules
            log.warning("robots.txt unavailable for %s; skipping the host in this run", origin)
            return None


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        seconds = float(value)
    else:
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError):
            return None
    return min(max(seconds, 0.0), 60.0)
