"""The database outlives the transcripts it was built from."""

from __future__ import annotations

import json

import pytest

from tokentrace import attribution, checks, cli, paths, store
from tokentrace import sync as syncing
from tokentrace.adapters import claude_code
from tokentrace.schema import Event

from conftest import SESSION, _assistant, _usage, _user_text


def test_default_database_is_the_same_from_any_directory(own_home, tmp_path, monkeypatch, projects_root, capsys):
    monkeypatch.chdir(tmp_path)
    assert paths.db_path() == own_home / "usage.db"
    assert cli.main(["--root", str(projects_root), "sync"]) == 0
    assert "1 sessions since 2026-10-15" in capsys.readouterr().out
    assert (own_home / "usage.db").exists() and not (tmp_path / "reports").exists()


def test_session_survives_its_transcript(session_path, projects_root, tmp_path):
    conn = store.open_db(tmp_path / "a.db")
    syncing.sync(conn, projects_root)
    before = store.call_count(conn, SESSION)
    session_path.unlink()
    assert syncing.sync(conn, projects_root).stored == 0
    assert store.call_count(conn, SESSION) == before > 0


def test_shorter_file_keeps_the_stored_calls(session_path, projects_root, tmp_path):
    conn = store.open_db(tmp_path / "a.db")
    syncing.sync(conn, projects_root)
    before = store.call_count(conn, SESSION)
    session_path.write_text("\n".join(session_path.read_text().splitlines()[:5]) + "\n")
    conn.execute("UPDATE sessions SET ingested_at = 0")
    res = syncing.sync(conn, projects_root)
    assert (res.stored, res.merged) == (1, 1) and store.call_count(conn, SESSION) == before


def test_resumed_session_merges_both_halves(session_path, projects_root, tmp_path):
    """The old transcript was cleaned up, then the session was resumed into a new file."""
    conn = store.open_db(tmp_path / "a.db")
    syncing.sync(conn, projects_root)
    before = store.load_events(conn, SESSION)
    old_turns = max(e.turn for e in before if e.agent_id is None)
    session_path.write_text("\n".join(json.dumps(x) for x in [
        _user_text("2026-12-01T09:00:00.000Z", "back again", "n1"),
        _assistant("2026-12-01T09:00:05.000Z", "msg_new", [{"type": "text", "text": "hi"}], _usage(1, 0, 9, 1), "n2"),
    ]) + "\n")
    for _ in range(2):          # a second sync must not shift the turns again
        conn.execute("UPDATE sessions SET ingested_at = 0")
        syncing.sync(conn, projects_root)
        after = store.load_events(conn, SESSION)
        new = next(e for e in after if e.id == "call:msg_new")
        assert new.turn == old_turns + 1
        assert len(syncing._calls(after)) == len(syncing._calls(before)) + 1
        assert not [f for f in checks.run_all(after, attribution.build(after)) if f.severity == "error"]


def test_import_merges_and_leaves_the_source_alone(session_path, tmp_path):
    old, new = tmp_path / "old.db", tmp_path / "deep" / "new.db"
    events = claude_code.parse_session(session_path)
    store.ingest(store.open_db(old), events, title="fixture session")
    raw = old.read_bytes()
    conn = store.open_db(new)
    assert syncing.import_db(conn, old) == (1, 0)
    assert syncing.import_db(conn, old) == (0, 1)
    assert store.daily_totals(conn) == store.daily_totals(store.open_db(old))
    assert old.read_bytes() == raw
    with pytest.raises(FileNotFoundError):
        syncing.import_db(conn, tmp_path / "missing.db")


def test_import_fills_cache_lifetime_on_old_rows():
    def call(agent, payload):
        return Event(id=f"c{agent}{len(payload)}", session_id="s", source="claude_code", kind="api_call",
                     ts="2026-08-01T00:00:00Z", agent_id=agent, cache_write_tokens=100, payload=payload)
    main, sub, known = call(None, {}), call("a", {}), call(None, {"cache_write_1h_tokens": 40})
    assert syncing.fill_cache_lifetime([main, sub, known]) == 2
    assert main.payload == {"cache_write_1h_tokens": 100, "cache_ttl_assumed": True}
    assert sub.payload["cache_write_1h_tokens"] == 0
    assert known.payload == {"cache_write_1h_tokens": 40}


def test_listing_notices_subagent_writes(session_path, projects_root):
    import os
    sub = next((session_path.parent / SESSION / "subagents").glob("agent-*.jsonl"))
    later = session_path.stat().st_mtime + 500
    os.utime(sub, (later, later))
    row = claude_code.list_sessions(projects_root, titles=False)[0]
    assert row["modified"] == pytest.approx(later) and row["title"] is None
