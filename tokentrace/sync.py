"""Copy Claude Code transcripts into the SQLite store before they are deleted.

Claude Code removes local transcripts after 30 days by default
(``cleanupPeriodDays``), so the store is the only long-term record.  Two rules
follow from that:

* a session already in the store is never dropped because its file is gone
* a stored session is never replaced by a shorter version of itself
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import attribution, pricing, store
from .adapters import claude_code


@dataclass
class Result:
    stored: int = 0        # new or changed sessions written
    unchanged: int = 0
    kept: int = 0          # stored copy had more API calls than the file, so it stayed


def sync(conn: sqlite3.Connection, root: Path | str | None = None) -> Result:
    """Ingest new or changed Claude Code sessions."""
    known = {s["session_id"]: s for s in store.sessions(conn)}
    res = Result()
    for r in claude_code.list_sessions(root or claude_code.DEFAULT_ROOT, titles=False):
        if r["bytes"] == 0:
            continue
        k = known.get(r["session_id"])
        # Re-ingest when the file changed or when it was stored under an older
        # price table (older rows may lack fields the current pricing reads).
        if k and k["ingested_at"] >= r["modified"] and k["pricing_version"] == pricing.PRICING_VERSION:
            res.unchanged += 1
            continue
        events = claude_code.parse_session(r["path"])
        if not events:
            continue
        if k and _calls(events) < store.call_count(conn, r["session_id"]):
            res.kept += 1
            continue
        store.ingest(conn, events, path=r["path"], title=attribution.build(events).title)
        res.stored += 1
    return res


def _calls(events) -> int:
    return sum(1 for e in events if e.kind == "api_call")


def import_db(conn: sqlite3.Connection, other: Path | str) -> tuple[int, int]:
    """Copy sessions from another tokentrace database.  Returns (copied, skipped).

    The other file is opened read-only.  A session is skipped when this store
    already holds at least as many of its API calls.
    """
    path = Path(other).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"no database at {path}")
    src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    copied = skipped = 0
    try:
        for s in store.sessions(src):
            if store.call_count(src, s["session_id"]) <= store.call_count(conn, s["session_id"]):
                skipped += 1
                continue
            store.copy_session(src, conn, s)
            copied += 1
    finally:
        src.close()
    return copied, skipped
