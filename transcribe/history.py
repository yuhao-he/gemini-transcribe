"""Transcript history, appended to `history.jsonl`.

PLAN.md §5. One JSON object per line so an append is one `write` and a
truncated last line costs one record instead of the file. Loosely follows
`reference/jot/JotCore/Sources/HistoryStore/HistoryStore.swift`, minus the
audio-file bookkeeping and retention policy Jot needs and this app does not.

Pure Python: no AppKit, no network.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("transcribe.history")

ChangeListener = Callable[[], None]


@dataclass(frozen=True)
class Record:
    """One finished dictation."""

    id: str
    ts: str  # ISO 8601, UTC
    text: str
    duration_s: float

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ts": self.ts, "text": self.text, "duration_s": self.duration_s}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Record | None":
        """Parse one line's object, or None if it is not a usable record."""
        try:
            text = data["text"]
            if not isinstance(text, str):
                return None
            return cls(
                id=str(data.get("id") or uuid.uuid4()),
                ts=str(data.get("ts") or ""),
                text=text,
                duration_s=float(data.get("duration_s", 0.0)),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def datetime(self) -> datetime | None:
        """`ts` as an aware datetime, or None if it was unparseable."""
        try:
            parsed = datetime.fromisoformat(self.ts)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class HistoryStore:
    """Append-only transcript log with an in-memory mirror.

    Records are held newest-first in memory and appended oldest-last on disk.
    Loading is lazy: the first `all()`/`last()`/`append()` reads the file.

    Threading: every public method takes the store's lock, so `append` may be
    called from any thread. Change listeners are invoked synchronously **on
    the calling thread** — the settings window hops to main itself.
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._records: list[Record] | None = None  # newest first
        self._listeners: list[ChangeListener] = []

    # -- listeners --------------------------------------------------------

    def add_change_listener(self, listener: ChangeListener) -> None:
        """Register a callback fired after any mutation. Called off-main."""
        with self._lock:
            self._listeners.append(listener)

    def remove_change_listener(self, listener: ChangeListener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    #: Aliases: the settings window observes the store under these names.
    add_listener = add_change_listener
    remove_listener = remove_change_listener

    def _notify(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:  # pragma: no cover - a bad observer must not lose a transcript
                log.exception("history change listener failed")

    # -- reads ------------------------------------------------------------

    def all(self) -> list[Record]:
        """Every record, newest first. A copy, so callers may hold it."""
        with self._lock:
            return list(self._loaded())

    def last(self) -> Record | None:
        with self._lock:
            records = self._loaded()
            return records[0] if records else None

    def get(self, record_id: str) -> Record | None:
        with self._lock:
            for record in self._loaded():
                if record.id == record_id:
                    return record
        return None

    # -- writes -----------------------------------------------------------

    def append(self, text: str, duration_s: float) -> Record:
        """Add one transcript and flush it to disk. Returns the new record."""
        record = Record(
            id=str(uuid.uuid4()),
            ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            text=text,
            duration_s=float(duration_s),
        )
        with self._lock:
            records = self._loaded()
            records.insert(0, record)
            self._append_line(record)
        self._notify()
        return record

    def delete(self, record_id: str) -> bool:
        """Drop one record and rewrite the file. False if the id was unknown."""
        with self._lock:
            records = self._loaded()
            remaining = [r for r in records if r.id != record_id]
            if len(remaining) == len(records):
                return False
            self._records = remaining
            self._rewrite()
        self._notify()
        return True

    def clear(self) -> None:
        with self._lock:
            self._records = []
            self._rewrite()
        self._notify()

    # -- disk -------------------------------------------------------------

    def _loaded(self) -> list[Record]:
        """The in-memory mirror, reading the file on first use. Lock held."""
        if self._records is None:
            self._records = self._read_file()
        return self._records

    def _read_file(self) -> list[Record]:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            log.warning("could not read %s: %s", self._path, exc)
            return []
        records: list[Record] = []
        for line_no, line in enumerate(raw.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                log.warning("skipping malformed history line %d", line_no)
                continue
            if not isinstance(data, dict):
                continue
            record = Record.from_dict(data)
            if record is not None:
                records.append(record)
        records.reverse()  # file is oldest-first, memory is newest-first
        return records

    def _append_line(self, record: Record) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
        except OSError as exc:
            log.error("could not append to %s: %s", self._path, exc)

    def _rewrite(self) -> None:
        """Rewrite the whole file from memory, atomically. Lock held."""
        records = self._records or []
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as handle:
                for record in reversed(records):  # back to oldest-first
                    handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
            tmp.replace(self._path)
        except OSError as exc:
            log.error("could not rewrite %s: %s", self._path, exc)
            tmp.unlink(missing_ok=True)
