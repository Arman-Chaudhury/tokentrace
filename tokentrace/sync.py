"""Copy Claude Code transcripts into the SQLite store before they are deleted.

Claude Code removes local transcripts after 30 days by default
(``cleanupPeriodDays``), so the store is the only long-term record.  Two rules
follow from that:

* a session already in the store is never dropped because its file is gone
* calls the store has and the file lacks are merged, not overwritten.  This
  happens for real: resuming a session whose transcript was cleaned up starts
  a new file under the same session id.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import attribution, pricing, store
from .adapters import claude_code
from .schema import Event


@dataclass
class Result:
    stored: int = 0        # new or changed sessions written
    unchanged: int = 0
    merged: int = 0        # of those stored, how many kept calls the file no longer has


def sync(conn: sqlite3.Connection, root: Path | str | None = None) -> Result:
    """Ingest new or changed Claude Code sessions."""
    known = {s["session_id"]: s for s in store.sessions(conn)}
    res = Result()
    for r in claude_code.list_sessions(root or claude_code.DEFAULT_ROOT, titles=False):
        if r["bytes"] == 0:
            continue
        k = known.get(r["session_id"])
        # Read again when the file changed, or when it was stored by an older
        # parser or price table (older rows may lack fields the reports use).
        if (k and k["ingested_at"] >= r["modified"] and k["pricing_version"] == pricing.PRICING_VERSION
                and k["parser_version"] == claude_code.PARSER_VERSION):
            res.unchanged += 1
            continue
        events = claude_code.parse_session(r["path"])
        if not events:
            continue
        if k:
            events, extra = merge(events, store.load_events(conn, r["session_id"]))
            res.merged += bool(extra)
        store.ingest(conn, events, path=r["path"], title=attribution.build(events).title,
                     parser_version=claude_code.PARSER_VERSION)
        res.stored += 1
    return res


def _calls(events: list[Event]) -> set[str]:
    return {e.id for e in events if e.kind == "api_call"}


def merge(events: list[Event], stored: list[Event]) -> tuple[list[Event], int]:
    """Add back stored events that ``events`` no longer has.

    Returns the combined list and the number of API calls added.  Nothing is
    added when ``events`` already has every stored call, which is the normal
    case of a transcript that only grew.
    """
    missing = _calls(stored) - _calls(events)
    if not missing:
        return events, 0
    have = {e.id for e in events}
    old = [e for e in stored if e.id not in have]
    # Main thread only: subagent files can outlive the main one.
    starts = min((e.ts for e in events if e.kind == "api_call" and e.agent_id is None and e.ts), default="")
    ends = max((e.ts for e in old if e.kind == "api_call" and e.agent_id is None and e.ts), default="")
    if ends < starts:
        # The file starts over at turn 1; number its turns after the stored ones.
        shift = max((e.turn for e in old if e.agent_id is None), default=0)
        for e in events:
            if e.agent_id is None:
                e.turn += shift
    combined = old + events
    combined.sort(key=lambda e: (e.ts or "9999", e.kind != "prompt"))
    return combined, len(missing)


def import_db(conn: sqlite3.Connection, other: Path | str) -> tuple[int, int]:
    """Merge sessions from another tokentrace database.  Returns (imported, skipped).

    The other file is opened read-only.  A session is skipped when it has no
    API calls this store lacks.
    """
    path = Path(other).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"no database at {path}")
    src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    done = skipped = 0
    try:
        for s in store.sessions(src):
            theirs = store.load_events(src, s["session_id"])
            ours = store.load_events(conn, s["session_id"])
            if not _calls(theirs) - _calls(ours):
                skipped += 1
                continue
            fill_cache_lifetime(theirs)
            newer, older = (ours, theirs) if _last(ours) > _last(theirs) else (theirs, ours)
            events, _ = merge(newer, older)
            # ingested_at 0: if the transcript still exists, the next sync reads it again.
            store.ingest(conn, events, path=s["path"], title=s["title"], ingested_at=0.0)
            done += 1
    finally:
        src.close()
    return done, skipped


def _last(events: list[Event]) -> str:
    return max((e.ts for e in events if e.ts), default="")


def fill_cache_lifetime(events: list[Event]) -> int:
    """Fill in the 1-hour cache split on rows stored before it was recorded.

    Every Claude Code call that has the field shows the same pattern: the main
    thread writes only 1-hour cache and subagents write only 5-minute cache.
    Rows filled this way are marked ``cache_ttl_assumed``.
    """
    n = 0
    for e in events:
        if e.kind != "api_call" or e.source != claude_code.SOURCE or "cache_write_1h_tokens" in e.payload:
            continue
        e.payload["cache_write_1h_tokens"] = e.cache_write_tokens if e.agent_id is None else 0
        e.payload["cache_ttl_assumed"] = True
        n += 1
    return n
