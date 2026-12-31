"""Context pieces: they must add up to what the API reported and what was paid."""

from __future__ import annotations

import json

import pytest

from tokentrace import cli, context, pricing, store
from tokentrace import sync as syncing
from tokentrace.adapters import claude_code
from tokentrace.schema import Event

from conftest import SESSION, _assistant, _tool_result, _usage, _user_text

OPUS = "claude-opus-5-6"
P = pricing.lookup(OPUS)


def ev(kind: str, n: int, agent=None, **kw) -> Event:
    return Event(id=f"{kind}{n}{agent}", session_id="s", source="test", kind=kind, ts=f"2026-12-30T12:{n:02d}:00Z",
                 agent_id=agent, **kw)


def call(n, read=0, write=0, fresh=0, out=0, agent=None) -> Event:
    return ev("api_call", n, agent, model=OPUS, input_tokens=fresh, cache_read_tokens=read, cache_write_tokens=write,
              output_tokens=out, payload={"cache_write_1h_tokens": write})


def parts(n, *rows, base=False) -> Event:
    return ev("context", n, payload={"parts": [list(r) for r in rows], "base": base})


def row(cost, origin):
    return next(r for r in cost.origins if r.origin == origin)


def test_piece_pays_once_to_enter_and_again_on_every_later_call():
    events = [
        parts(0, ("system prompt", "system prompt", 3000), base=True),
        ev("prompt", 1, payload={"chars": 300, "text": "hi"}),
        call(2, write=1100),                                    # 1000 system + 100 message
        ev("tool_result", 3, parent_id="t", payload={"chars": 6000}),
        call(4, read=1100, write=2000),                         # the result enters
        call(5, read=3100), call(6, read=3100),                 # and is read twice more
    ]
    c = context.build(events)
    tool = row(c, context.TOOL_OUTPUT)
    assert tool.tokens == 2000 and tool.carried_calls == 2
    assert tool.entry_usd == pytest.approx(2000 * P.cache_write_1h / 1e6)
    assert tool.carry_usd == pytest.approx(2 * 2000 * P.cache_read / 1e6)
    assert c.start_tokens == 1000
    assert c.start_usd == pytest.approx(1000 * (P.cache_write_1h + 3 * P.cache_read) / 1e6)
    assert c.gap_usd == pytest.approx(0, abs=1e-12)


def test_growth_nobody_explains_is_not_spread_over_the_pieces():
    c = context.build([ev("prompt", 0, payload={"chars": 300}), call(1, write=50_000)])
    assert row(c, context.MESSAGES).tokens == 125                # 100 estimated, scaled by at most 1.25
    assert row(c, context.NOT_ITEMIZED).tokens == 49_875
    assert c.itemized < 0.01


def test_images_get_the_growth_their_text_does_not_explain():
    c = context.build([ev("prompt", 0, payload={"chars": 300, "media": 1}), call(1, write=5_100)])
    assert row(c, context.MEDIA).tokens == 5_000 and row(c, context.MESSAGES).tokens == 100


def test_compaction_ends_the_conversation_but_not_the_base():
    events = [
        parts(0, ("system prompt", "system prompt", 3000), base=True),
        ev("prompt", 1, payload={"chars": 3000}), call(2, write=2000),
        ev("compaction", 3), ev("prompt", 4, payload={"chars": 600, "compact_summary": True}),
        call(5, read=1000, write=200), call(6, read=1200),
    ]
    c = context.build(events)
    assert row(c, context.MESSAGES).carried_calls == 0
    assert row(c, "system prompt").carried_calls == 2
    assert row(c, context.SUMMARY).tokens == 200
    assert c.gap_usd == pytest.approx(0, abs=1e-12)


def test_changed_tool_list_keeps_what_stayed():
    first = [("system prompt", "system prompt", 3000), ("MCP tool definitions", "github", 3000)]
    events = [parts(0, *first, base=True), call(1, write=2000),
              parts(2, first[0], ("MCP tool definitions", "linear", 6000), base=True), call(3, read=1000, write=2000)]
    c = context.build(events)
    assert row(c, "system prompt").carried_calls == 1
    by = {r.label: r for r in c.items}
    assert by["github"].carried_calls == 0 and by["linear"].tokens == 2000
    assert c.gap_usd == pytest.approx(0, abs=1e-12)


def test_unused_servers_are_named():
    events = [
        parts(0, ("MCP tool definitions", "claude_ai_Notion", 3000), ("MCP tool definitions", "github", 3000), base=True),
        parts(0, ("MCP server instructions", "claude.ai Notion", 300)),
        call(1, write=2100), ev("tool_use", 2, tool_name="mcp__github__list", payload={}),
    ]
    events[1].id = "other"
    assert {r.label for r in context.build(events).unused_mcp} == {"claude_ai_Notion", "claude.ai Notion"}


def test_real_layout_adds_up_with_subagents(session_path):
    c = context.build(claude_code.parse_session(session_path))
    assert c.total_usd > 0 and c.gap_usd == pytest.approx(0, abs=1e-9)
    assert row(c, context.AGENT_PROMPTS).pieces == 2


def write_new_format(path):
    """A transcript as Claude Code 2.1.302 and later write it."""
    ts = "2026-12-30T12:00:{:02d}.000Z".format
    shape = {"system": [{"type": "text", "text": "s" * 900}],
             "tools": [{"name": "Bash", "description": "b" * 500}, {"name": "mcp__gh__a", "description": "x"},
                       {"name": "mcp__gh__b", "description": "y"}]}
    lines = [
        {"type": "attachment", "uuid": "at1", "timestamp": ts(0), "rendered": [{"content": [{"type": "text", "text": "m" * 640}]}],
         "attachment": {"type": "instructions", "files": [{"path": "/p/CLAUDE.md", "type": "Project", "content": "m" * 600}]}},
        {"type": "attachment", "uuid": "at2", "timestamp": ts(0), "rendered": [{"content": "k" * 90}],
         "attachment": {"type": "mcp_instructions_delta", "addedNames": ["gh"], "addedBlocks": ["k" * 80]}},
        {"type": "attachment", "uuid": "at3", "timestamp": ts(0), "attachment": {"type": "prompt_snapshot", "x": "never sent"}},
        _user_text(ts(1), "go", "u1"),
        {"type": "api-request-shape", "timestamp": ts(2), "shape": shape},
        _assistant(ts(3), "m1", [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/p/a.png"}}],
                   _usage(0, 0, 900, 10), "a1", model=OPUS),
        _tool_result(ts(4), "t1", [{"type": "image", "source": {}}], "u2"),
        _assistant(ts(5), "m2", [{"type": "text", "text": "ok"}], _usage(0, 900, 1500, 5), "a2", model=OPUS),
    ]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def test_adapter_records_sizes_but_not_text(tmp_path):
    (tmp_path / "-p").mkdir()
    path = tmp_path / "-p" / f"{SESSION}.jsonl"
    write_new_format(path)
    events = claude_code.parse_session(path)
    got = {(o, l): n for e in events if e.kind == "context" for o, l, n in e.payload["parts"]}
    assert got[("system prompt", "system prompt")] == 900
    assert got[("instruction files", "/p/CLAUDE.md")] == 600
    assert got[("MCP server instructions", "gh")] == 80
    assert ("MCP tool definitions", "gh") in got and ("built-in tool definitions", "Bash") in got
    assert "mmmm" not in json.dumps([e.to_dict() for e in events])
    c = context.build(events)
    assert c.gap_usd == pytest.approx(0, abs=1e-12)
    assert row(c, context.MEDIA).tokens > 1000


def test_sync_reads_files_again_after_a_parser_change(projects_root, tmp_path, monkeypatch):
    conn = store.open_db(tmp_path / "p.db")
    assert syncing.sync(conn, projects_root).stored == 1
    monkeypatch.setattr(claude_code, "PARSER_VERSION", "next")
    assert syncing.sync(conn, projects_root).stored == 1
    assert syncing.sync(conn, projects_root).unchanged == 1


def test_opens_a_store_made_before_parser_versions(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(store.SCHEMA.replace(",\n    parser_version  TEXT", ""))
    old.execute("INSERT INTO sessions VALUES ('s','claude_code',NULL,NULL,NULL,NULL,0,'x')")
    old.commit()
    assert store.sessions(store.open_db(path))[0]["parser_version"] is None


def test_combine_adds_sessions_and_folds_what_is_not_shared():
    def one(label):
        return context.build([
            parts(0, ("instruction files", "/p/CLAUDE.md", 3000)), ev("prompt", 1, payload={"chars": 300, "text": label}),
            call(2, write=1100), ev("tool_use", 3, tool_name="Bash", payload={"command": label}),
            ev("tool_result", 4, parent_id="tool_use3None", payload={"chars": 3000}), call(5, read=1100, write=1000)])
    a, b = one("first"), one("second")
    c = context.combine([a, b])
    assert c.total_usd == pytest.approx(a.total_usd + b.total_usd) and c.gap_usd == pytest.approx(0, abs=1e-12)
    labels = {(r.origin, r.label): r for r in c.items}
    assert labels[("tool output", "Bash")].pieces == 2
    assert labels[("instruction files", "/p/CLAUDE.md")].tokens == 2 * a.items[[r.label for r in a.items].index("/p/CLAUDE.md")].tokens
    assert labels[(context.MESSAGES, context.MESSAGES)].pieces == 2
    assert c.start_tokens == a.start_tokens


def test_cli_context_one_session_and_all(projects_root, capsys):
    assert cli.main(["--root", str(projects_root), "context"]) == 0
    text = capsys.readouterr().out
    assert "CONTEXT COST" in text and "generating output" in text
    assert cli.main(["--root", str(projects_root), "context", "--all", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total_usd"] == pytest.approx(data["output_usd"] + data["input_usd"], abs=1e-5)
    assert cli.main(["--root", str(projects_root), "context", "--all", "--since", "2999-01-01"]) == 0
    assert "0 sessions" in capsys.readouterr().out
    assert cli.main(["--root", str(projects_root), "report", "latest", "--format", "html"]) == 0
    assert "What filled the context" in capsys.readouterr().out
