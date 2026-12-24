"""Optional headless Chrome for trusted pages that are empty without JavaScript.

The page's scripts are untrusted code, so the browser is boxed in: it has no
network of its own. Every request it makes is answered by HttpClient, which
applies the same address, robots.txt and size checks as for any other page,
and it never receives the credentials found in this process's environment.
"""

from __future__ import annotations

import logging
import os
import time
from urllib.parse import urlsplit

from .http import FetchError, HttpClient, safe_url

log = logging.getLogger(__name__)

MAX_REQUESTS = 60
PAGE_BUDGET = 60  # seconds
_NEEDED = {"document", "script", "xhr", "fetch"}
# Headers a page's own script may set to query its data API, such as the public
# key of a Supabase site. The browser starts empty, so none of them can be ours.
_API_HEADERS = ("accept", "accept-profile", "apikey", "authorization")
# All traffic goes through HttpClient; anything that slips past finds no host.
_ARGS = ["--host-resolver-rules=MAP * ~NOTFOUND", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]


class BrowserUnavailable(Exception):
    """No usable browser on this machine."""


def render(client: HttpClient, url: str) -> str:
    """HTML of a page after its scripts have run."""
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise BrowserUnavailable("Playwright is not installed") from None

    deadline = time.monotonic() + PAGE_BUDGET
    count = 0

    def answer(route) -> None:  # noqa: ANN001 - Playwright type, imported lazily
        nonlocal count
        request = route.request
        count += 1
        if (
            request.method != "GET" or request.resource_type not in _NEEDED
            or count > MAX_REQUESTS or time.monotonic() > deadline
        ):
            route.abort()
            return
        try:
            sent = {}
            if request.resource_type in ("xhr", "fetch"):
                sent = {k: v for k, v in request.headers.items() if k in _API_HEADERS}
            response = client.get(request.url, headers=sent or None)
        except (FetchError, OSError) as exc:
            log.info("Browser request failed: %s (%s)", safe_url(request.url), type(exc).__name__)
            route.abort()
            return
        origin = request.headers.get("origin")
        headers = {"content-type": response.content_type or "application/octet-stream"}
        if origin:
            headers |= {"access-control-allow-origin": origin, "access-control-allow-credentials": "true"}
        route.fulfill(status=response.status, headers=headers, body=response.body)

    try:
        with sync_playwright() as playwright:
            browser = _launch(playwright, Error)
            try:
                context = browser.new_context(service_workers="block", accept_downloads=False, locale="en-US")
                context.route("**/*", answer)
                context.route_web_socket("**/*", lambda socket: socket.close())
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=PAGE_BUDGET * 1000)
                try:
                    page.wait_for_load_state("networkidle", timeout=20_000)
                except Error:
                    log.info("Page never went quiet, reading it as it is: %s", safe_url(url))
                if urlsplit(page.url).hostname != urlsplit(url).hostname:
                    raise FetchError(f"Script moved the page to another site: {safe_url(url)}")
                return page.content()
            finally:
                browser.close()
    except Error as exc:
        raise FetchError(f"Browser could not open {safe_url(url)} ({type(exc).__name__})") from None


def _launch(playwright, error: type[Exception]):  # noqa: ANN001, ANN202
    """Chrome if installed (it is on GitHub's runners), else Playwright's Chromium."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
    for channel in ("chrome", None):
        try:
            return playwright.chromium.launch(channel=channel, args=_ARGS, env=env, chromium_sandbox=True, timeout=30_000)
        except error as exc:
            log.info("Could not start %s (%s)", channel or "Chromium", type(exc).__name__)
    raise BrowserUnavailable("No Chrome or Chromium could be started")
