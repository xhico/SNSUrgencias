"""Which briefing was last sent, and what it said, persisted on the volume.

The slot keeps a restart from resending a briefing, or from missing one.
The fingerprint is what the hourly check compares fresh data against, so
an update goes out only when something differs from the last email sent.
Losing the file costs at most one duplicated briefing; the first check
afterwards records a new baseline without sending anything.

Files from earlier versions may carry a "services" key, used by a since
removed "changes since last briefing" section, and no "fingerprint". The
first is ignored and dropped on the next save; the second means no
baseline yet, which the next check records. Either way the schema version
stays the same.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime

logger = logging.getLogger(f"snsurgencias.{__name__}")

SCHEMA_VERSION = 1


@dataclass
class State:
    # The scheduled slot (aware ISO datetime) the last briefing answered for.
    last_slot: str = ""
    last_sent_at: int = 0
    # What the last email sent (briefing or update) said: briefing.Fingerprint.
    fingerprint: dict[str, dict[str, str]] = field(default_factory=dict)

    def slot_done(self, slot: datetime) -> bool:
        if not self.last_slot:
            return False
        try:
            return datetime.fromisoformat(self.last_slot) >= slot
        except ValueError:
            return False


def load(path: str) -> State:
    if not os.path.exists(path):
        logger.info("No state file at %s — first run", path)
        return State()
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("State file %s is unreadable (%s) — starting fresh", path, exc)
        return State()
    if raw.get("version") != SCHEMA_VERSION:
        logger.warning("State schema %s is not v%d — starting fresh", raw.get("version"), SCHEMA_VERSION)
        return State()
    return State(
        last_slot=str(raw.get("last_slot") or ""),
        last_sent_at=int(raw.get("last_sent_at") or 0),
        fingerprint=_fingerprint(raw.get("fingerprint")),
    )


def _fingerprint(raw) -> dict[str, dict[str, str]]:
    """The stored fingerprint, or empty if absent (older files) or malformed."""
    if not isinstance(raw, dict):
        return {}
    return {
        str(day): {str(k): str(v) for k, v in entries.items()}
        for day, entries in raw.items()
        if isinstance(entries, dict)
    }


def save(path: str, state: State) -> None:
    """Write atomically — a half-written state file is worse than none."""
    payload = {
        "version": SCHEMA_VERSION,
        "updated_at": int(time.time()),
        "last_slot": state.last_slot,
        "last_sent_at": state.last_sent_at,
        "fingerprint": state.fingerprint,
    }
    _atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _atomic_write(path: str, text: str) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=directory, prefix=".tmp-", suffix=".part", delete=False
    )
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except OSError:
        os.unlink(handle.name)
        raise


def write_preview(directory: str, html_body: str, text_body: str) -> None:
    """Keep the last rendered briefing on the volume, for a look without email."""
    _atomic_write(os.path.join(directory, "last_briefing.html"), html_body)
    _atomic_write(os.path.join(directory, "last_briefing.txt"), text_body)


def touch(path: str) -> None:
    """Heartbeat for the Docker healthcheck."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8"):
        pass
    os.utime(path, None)
