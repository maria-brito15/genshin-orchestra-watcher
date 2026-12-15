"""The event database: one JSON file, written atomically, with a backup copy."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
_SECTIONS = ("meta", "events", "posts", "leads", "watch", "sources")


class StorageError(Exception):
    """The database cannot be used safely."""


def empty_state() -> dict:
    return {"schema_version": SCHEMA_VERSION, **{name: {} for name in _SECTIONS}}


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.backup = path.with_suffix(".backup.json")

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Refuse to run twice at once on one machine.

        On GitHub the workflow's `concurrency` group does the same job.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StorageError("Another run is already using the database") from None
            yield

    def load(self) -> dict:
        """Read the database, falling back to the backup.

        A damaged database is never replaced by an empty one: that would send
        every known concert again.
        """
        if not self.path.exists() and not self.backup.exists():
            log.info("No database yet; starting a new one")
            return empty_state()
        problems = []
        for candidate in (self.path, self.backup):
            try:
                state = self._read(candidate)
            except (OSError, ValueError) as exc:
                problems.append(f"{candidate.name}: {exc if isinstance(exc, ValueError) else type(exc).__name__}")
                continue
            if problems:
                log.warning("Recovered the database from %s (%s)", candidate.name, problems[0])
            return state
        raise StorageError(
            "The event database is unreadable (" + "; ".join(problems) + "). Restore a good version, "
            f"for example: git log -- {self.path.name}"
        )

    @staticmethod
    def _read(path: Path) -> dict:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("not a JSON object")
        if state.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version {state.get('schema_version')!r}")
        for name in _SECTIONS:
            if not isinstance(state.setdefault(name, {}), dict):
                raise ValueError(f"section {name!r} is not an object")
        return state

    def save(self, state: dict) -> None:
        text = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        for target in (self.path, self.backup):
            self._write(target, text)

    @staticmethod
    def _write(target: Path, text: str) -> None:
        """Write to a temporary file, flush to disk, then swap it in."""
        handle, name = tempfile.mkstemp(dir=target.parent, prefix=target.name, suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(name, 0o644)
            os.replace(name, target)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
