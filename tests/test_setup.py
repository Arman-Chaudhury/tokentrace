"""Changing Claude Code's settings without losing anything in them."""

from __future__ import annotations

import json

import pytest

from tokentrace import cli, setup

EXE = "/opt/my tools/tokentrace"


def test_adds_both_and_keeps_other_settings():
    old = {"model": "opus", "hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "say bye"}]}],
                                      "Stop": [{"hooks": []}]}}
    new, _ = setup.plan(old, EXE)
    assert new["model"] == "opus" and new["hooks"]["Stop"] == [{"hooks": []}]
    assert new["statusLine"]["command"] == "'/opt/my tools/tokentrace' statusline"
    commands = [h["command"] for g in new["hooks"]["SessionEnd"] for h in g["hooks"]]
    assert commands == ["say bye", "'/opt/my tools/tokentrace' sync --quiet"]
    assert "statusLine" not in old and len(old["hooks"]["SessionEnd"]) == 1      # input untouched


def test_running_twice_changes_nothing_and_a_moved_install_is_updated():
    once, _ = setup.plan({}, EXE)
    again, notes = setup.plan(once, EXE)
    assert again == once and all("already set" in n for n in notes)
    moved, notes = setup.plan(once, "/new/tokentrace")
    assert len(moved["hooks"]["SessionEnd"]) == 1 and all("updated" in n for n in notes)
    assert "/new/tokentrace" in json.dumps(moved) and "my tools" not in json.dumps(moved)


def test_existing_status_line_is_kept_unless_asked():
    mine = {"statusLine": {"type": "command", "command": "~/.claude/mine.sh"}}
    kept, notes = setup.plan(mine, EXE, hook=False)
    assert kept == mine and "kept yours" in notes[0]
    replaced, _ = setup.plan(mine, EXE, hook=False, replace_statusline=True)
    assert "tokentrace" in replaced["statusLine"]["command"]


def test_cli_previews_then_writes_with_a_backup(tmp_path, capsys):
    path = tmp_path / "settings.json"
    path.write_text('{"model": "opus"}')
    args = ["setup", "--settings", str(path)]
    assert cli.main(args) == 0
    assert path.read_text() == '{"model": "opus"}' and "--write to apply" in capsys.readouterr().out
    assert cli.main([*args, "--write"]) == 0
    assert set(json.loads(path.read_text())) == {"model", "statusLine", "hooks"}
    assert [b.read_text() for b in tmp_path.glob("*.bak")] == ['{"model": "opus"}']
    assert not list(tmp_path.glob("*-tmp"))


@pytest.mark.parametrize("text", ["{broken", "[]", '{"hooks": []}'])
def test_unreadable_settings_are_left_alone(text, tmp_path, capsys):
    path = tmp_path / "settings.json"
    path.write_text(text)
    assert cli.main(["setup", "--settings", str(path), "--write"]) == 2
    assert path.read_text() == text
