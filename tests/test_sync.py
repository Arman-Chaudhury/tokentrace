"""The database outlives the transcripts it was built from."""

from __future__ import annotations

import pytest

from tokentrace import cli, paths, store
from tokentrace import sync as syncing
from tokentrace.adapters import claude_code

from conftest import SESSION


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


def test_shorter_file_does_not_replace_the_stored_session(session_path, projects_root, tmp_path):
    conn = store.open_db(tmp_path / "a.db")
    syncing.sync(conn, projects_root)
    before = store.call_count(conn, SESSION)
    session_path.write_text("\n".join(session_path.read_text().splitlines()[:5]) + "\n")
    conn.execute("UPDATE sessions SET ingested_at = 0")
    res = syncing.sync(conn, projects_root)
    assert (res.kept, res.stored) == (1, 0) and store.call_count(conn, SESSION) == before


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


def test_listing_notices_subagent_writes(session_path, projects_root):
    import os
    sub = next((session_path.parent / SESSION / "subagents").glob("agent-*.jsonl"))
    later = session_path.stat().st_mtime + 500
    os.utime(sub, (later, later))
    row = claude_code.list_sessions(projects_root, titles=False)[0]
    assert row["modified"] == pytest.approx(later) and row["title"] is None
