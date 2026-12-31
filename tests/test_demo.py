"""The demo must look like real transcripts and must never touch real ones."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from tokentrace import attribution, checks, cli, context, demo
from tokentrace.adapters import claude_code

END = datetime(2026, 12, 30, 15, tzinfo=timezone.utc)


def test_same_seed_same_files(tmp_path):
    for name in ("a", "b"):
        demo.write(tmp_path / name, end=END)
    a, b = ({p.relative_to(tmp_path / n): p.read_text() for p in (tmp_path / n).rglob("*.jsonl")} for n in ("a", "b"))
    assert a == b and len(a) > demo.SESSIONS


def test_sessions_are_consistent(tmp_path):
    demo.write(tmp_path, end=END)
    rows = claude_code.list_sessions(tmp_path)
    assert len(rows) == demo.SESSIONS
    for r in rows:
        events = claude_code.parse_session(r["path"])
        attr = attribution.build(events)
        assert not [f for f in checks.run_all(events, attr) if f.severity == "error"]
        assert context.build(events).itemized > 0.9
        assert max(e.ts for e in events) < "2026-12-31"


def test_demo_builds_and_can_run_again(tmp_path, capsys):
    out = tmp_path / "demo"
    for _ in range(2):
        assert cli.main(["demo", "--out", str(out)]) == 0
    assert f"{demo.SESSIONS} invented sessions" in capsys.readouterr().out
    assert (out / "dashboard" / "index.html").exists()


@pytest.mark.parametrize("name", ["projects/-p/real.jsonl", "usage.db"])
def test_refuses_a_folder_it_did_not_make(name, tmp_path, capsys):
    real = tmp_path / name
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text("real history")
    assert cli.main(["demo", "--out", str(tmp_path)]) == 2
    assert real.read_text() == "real history" and "not empty" in capsys.readouterr().err
