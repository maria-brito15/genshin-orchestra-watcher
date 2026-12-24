"""Command line: run, dry run, test email, configuration check."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, browser
from .config import ConfigError, email_settings, load_cities, load_dotenv, load_registry
from .extraction import Gazetteer
from .http import HttpClient
from .notify import (
    DeliveryError,
    build_leads_message,
    build_message,
    render_html,
    render_leads_html,
    render_leads_text,
    render_text,
    sample_events,
    send,
)
from .pipeline import Monitor, Report
from .storage import StorageError, Store

log = logging.getLogger("genshin_watcher")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="genshin_watcher", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="project folder (default: current folder)")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="check all sources and send alerts")
    run.add_argument("--dry-run", action="store_true", help="send nothing and leave the database untouched")
    commands.add_parser("test-email", help="send a sample alert; does not touch the database")
    commands.add_parser("check-config", help="validate the configuration files and email settings")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    root = args.root.resolve()
    load_dotenv(root / ".env")
    try:
        if args.command == "test-email":
            return _test_email()
        if args.command == "check-config":
            return _check_config(root)
        return _run(root, dry_run=args.dry_run)
    except (ConfigError, StorageError, DeliveryError) as exc:
        log.error("%s", exc)
        _annotate("error", str(exc))
        return 1


def _run(root: Path, *, dry_run: bool) -> int:
    now = datetime.now(UTC)

    def preview(name: str, rich: str, text: str) -> None:
        folder = root / "out"
        folder.mkdir(exist_ok=True)
        (folder / f"{name}.html").write_text(rich, encoding="utf-8")
        (folder / f"{name}.txt").write_text(text, encoding="utf-8")
        log.info("Dry run: email preview written to %s.html", folder / name)

    def deliver(events: list[dict], update: bool) -> None:
        if dry_run:
            preview("preview-update" if update else "preview-new",
                    render_html(events, now.date(), update=update), render_text(events, now.date(), update=update))
            return
        settings = email_settings()
        send(settings, build_message(settings, events, now.date(), update=update))

    def deliver_leads(leads: list[dict]) -> None:
        if dry_run:
            preview("preview-unverified", render_leads_html(leads), render_leads_text(leads))
            return
        settings = email_settings()
        send(settings, build_leads_message(settings, leads))

    client = HttpClient()
    monitor = Monitor(
        registry=load_registry(root / "config" / "sources.toml"),
        gazetteer=Gazetteer(load_cities(root / "config" / "cities.toml")),
        client=client,
        store=Store(root / "data" / "seen_events.json"),
        now=now,
        deliver=deliver,
        deliver_leads=deliver_leads,
        render=lambda url: browser.render(client, url),
        search_key=os.environ.get("TAVILY_API_KEY", "").strip(),
        dry_run=dry_run,
    )
    report = monitor.run()
    if not dry_run:
        try:
            email_settings()
        except ConfigError as exc:
            report.errors.append(f"{exc}. Alerts cannot be delivered until this is fixed")
    _publish(report)
    return 1 if report.errors else 0


def _test_email() -> int:
    settings = email_settings()
    today = datetime.now(UTC).date()
    send(settings, build_message(settings, sample_events(today), today, test=True))
    log.info("Test email accepted by the mail server for %d recipient(s)", len(settings.recipients))
    return 0


def _check_config(root: Path) -> int:
    registry = load_registry(root / "config" / "sources.toml")
    cities = load_cities(root / "config" / "cities.toml")
    Store(root / "data" / "seen_events.json").load()
    log.info("Registry OK: %d feeds, %d partner sites, %d cities",
             len(registry.feeds), len(registry.partners), len(cities))
    log.info("Web search: %s", "configured" if os.environ.get("TAVILY_API_KEY") else "not configured (optional)")
    try:
        email_settings()
        log.info("Email settings: complete")
    except ConfigError as exc:
        log.info("Email settings: %s", exc)
    return 0


# ----------------------------------------------------------------- summary


def _md(text: object) -> str:
    """Page titles are untrusted: keep them from adding markup to the summary."""
    flat = " ".join(str(text).split())
    for char in "\\`*_[]<>|#@!":
        flat = flat.replace(char, f"\\{char}" if char not in "<>@" else {"<": "&lt;", ">": "&gt;", "@": "&#64;"}[char])
    return flat


def summary(report: Report) -> str:
    total = len(report.sources_ok) + len(report.sources_failed)
    lines = [
        f"## Genshin Orchestra Watcher{' (dry run)' if report.dry_run else ''}", "",
        f"- Run started: {report.started}",
        f"- Sources checked: {len(report.sources_ok)} of {total} OK",
        f"- New official events: {len(report.new)}",
        f"- Updated events: {len(report.updated)}",
        f"- Upcoming performances tracked: {report.tracked_upcoming}",
        f"- Emails sent: {report.emails_sent}",
    ]

    def section(title: str, rows: list[str]) -> None:
        if rows:
            lines.extend(["", f"### {title}", "", *(f"- {r}" for r in rows)])

    def event_line(event: dict) -> str:
        info = event["info"]
        place = ", ".join(p for p in (info.get("city"), info.get("country")) if p)
        return " · ".join(_md(p) for p in (event["name"], place, info.get("date") or "dates not read") if p)

    section("Errors", [_md(e) for e in report.errors])
    section("New official events", [event_line(e) for e in report.new])
    section("Updated events", [event_line(e) for e in report.updated])
    section("Official posts mentioning a concert",
            [f"{p.published} · {p.category} · {_md(p.title)}" for p in report.posts])
    section("New unconfirmed finds",
            [f"**{r['verdict']}** {_md(r['title'])} — {_md(r['url'])} — {_md(r['reason'])}" for r in report.leads])
    section("Failed sources", [f"{_md(n)}: {_md(e)}" for n, e in report.sources_failed.items()])
    section("Notes", [_md(n) for n in report.notes])
    return "\n".join(lines) + "\n"


def _publish(report: Report) -> None:
    text = summary(report)
    for line in text.splitlines():
        if line.strip():
            log.info("%s", line)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)
    for error in report.errors:
        _annotate("error", error)
    for name, error in report.sources_failed.items():
        _annotate("warning", f"{name}: {error}")


def _annotate(level: str, message: str) -> None:
    """GitHub workflow annotation, escaped as the runner requires."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        safe = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::{level}::{safe}", flush=True)
