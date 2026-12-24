"""Configuration: environment variables plus the two TOML files in config/."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(Exception):
    """A setting is missing or invalid. The message never contains secrets."""


@dataclass(frozen=True)
class EmailSettings:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    sender: str = field(repr=False)
    recipients: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class City:
    name: str
    country: str
    code: str
    timezone: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Registry:
    first_party: tuple[str, ...]
    shorteners: tuple[str, ...]
    feeds: tuple[dict, ...]
    partners: tuple[dict, ...]
    excluded: tuple[str, ...]
    search: dict
    lookback_days: int = 30
    social_accounts: tuple[str, ...] = ()
    unverified_email: bool = True
    linked_pages: tuple[dict, ...] = ()


def load_dotenv(path: Path) -> None:
    """Minimal .env reader for local runs. Real environment variables win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value:
            os.environ.setdefault(key.strip(), value)


def email_settings(env: dict[str, str] | None = None) -> EmailSettings:
    env = dict(os.environ) if env is None else env
    get = lambda k: (env.get(k) or "").strip()  # noqa: E731
    missing = [k for k in ("EMAIL_HOST", "EMAIL_USER", "EMAIL_PASSWORD", "EMAIL_TO") if not get(k)]
    if missing:
        raise ConfigError("Missing email settings: " + ", ".join(missing))
    try:
        port = int(get("EMAIL_PORT") or 587)
    except ValueError:
        raise ConfigError("EMAIL_PORT must be a number") from None
    sender = get("EMAIL_FROM") or get("EMAIL_USER")
    recipients = tuple(a.strip() for a in get("EMAIL_TO").split(",") if a.strip())
    for key, address in [("EMAIL_FROM", sender)] + [("EMAIL_TO", r) for r in recipients]:
        if not re.search(r"[^@\s]+@[^@\s]+\.[^@\s]+", address) or "\n" in address or "\r" in address:
            raise ConfigError(f"{key} does not contain a valid email address")
    # Gmail shows app passwords in groups of four; the spaces are not part of it.
    password = get("EMAIL_PASSWORD")
    if get("EMAIL_HOST").endswith("gmail.com"):
        password = password.replace(" ", "")
    return EmailSettings(get("EMAIL_HOST"), port, get("EMAIL_USER"), password, sender, recipients)


def _read_toml(path: Path) -> dict:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name} is not valid TOML: {exc}") from None


def load_registry(path: Path) -> Registry:
    data = _read_toml(path)
    problems: list[str] = []

    first = data.get("first_party", {})
    hosts = tuple(h.lower() for h in first.get("hosts", []))
    if not hosts:
        problems.append("[first_party] hosts is empty")
    for host in hosts + tuple(first.get("shorteners", [])):
        if "/" in host or ":" in host or "." not in host:
            problems.append(f"first_party host {host!r} must be a bare domain such as example.com")

    for feed in data.get("feeds", []):
        label = feed.get("name", "unnamed feed")
        for key in ("name", "kind", "url", "post_url", "languages"):
            if not feed.get(key):
                problems.append(f"feed {label!r}: missing {key}")
        if feed.get("kind") not in ("website", "hoyolab"):
            problems.append(f"feed {label!r}: kind must be 'website' or 'hoyolab'")
        if not str(feed.get("url", "")).startswith("https://"):
            problems.append(f"feed {label!r}: url must use https")

    for partner in data.get("partners", []):
        label = partner.get("name", "unnamed partner")
        for key in ("name", "organizer", "url", "scope", "requires", "evidence", "evidence_url"):
            if not partner.get(key):
                problems.append(f"partner {label!r}: missing {key}")
        if "/" not in str(partner.get("scope", "")):
            problems.append(f"partner {label!r}: scope must look like 'example.com/' or 'example.com/path'")
        evidence_host = (urlsplit(str(partner.get("evidence_url", ""))).hostname or "").lower()
        if not any(evidence_host == h or evidence_host.endswith("." + h) for h in hosts):
            problems.append(f"partner {label!r}: evidence_url must be on a first-party host")

    for page in data.get("linked_pages", []):
        if "/" not in str(page.get("scope", "")) or not str(page.get("until", "")).strip():
            problems.append("linked_pages: every entry needs scope ('example.com/path') and until")

    accounts = tuple(str(a).lower().rstrip("/") for a in data.get("search", {}).get("social_accounts", []))
    for account in accounts:
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]+/[@\w.-]+", account):
            problems.append(f"social account {account!r} must look like 'x.com/name'")
    unverified_email = data.get("monitoring", {}).get("unverified_email", True)
    if not isinstance(unverified_email, bool):
        problems.append("[monitoring] unverified_email must be true or false")

    if problems:
        raise ConfigError(f"{path.name}: " + "; ".join(problems))
    return Registry(
        first_party=hosts,
        shorteners=tuple(h.lower() for h in first.get("shorteners", [])),
        feeds=tuple(data.get("feeds", [])),
        partners=tuple(data.get("partners", [])),
        excluded=tuple(data.get("exclusions", {}).get("productions", [])),
        search=data.get("search", {}),
        lookback_days=int(data.get("monitoring", {}).get("lookback_days", 30)),
        social_accounts=accounts,
        unverified_email=unverified_email,
        linked_pages=tuple(data.get("linked_pages", [])),
    )


def load_cities(path: Path) -> list[City]:
    cities = []
    for row in _read_toml(path).get("cities", []):
        try:
            ZoneInfo(row["timezone"])
            aliases = tuple(row.get("aliases", []))
            cities.append(City(row["name"], row["country"], row["code"], row["timezone"], aliases))
        except KeyError as exc:
            raise ConfigError(f"{path.name}: city {row.get('name', '?')!r} is missing {exc}") from None
        except ZoneInfoNotFoundError:
            raise ConfigError(f"{path.name}: unknown timezone {row['timezone']!r}") from None
    if not cities:
        raise ConfigError(f"{path.name}: no cities defined")
    return cities
