"""The status bar line, built from the JSON shape in Claude Code's documentation."""

from __future__ import annotations

import copy
import io
import json

import pytest

from tokentrace import cli, pricing, statusline

NOW = 1_738_425_600.0
DATA = {
    "session_id": "abc", "model": {"id": "claude-opus-5-6", "display_name": "Opus"},
    "cost": {"total_cost_usd": 4.1},
    "context_window": {"total_input_tokens": 92_000, "used_percentage": 9.2},
    "prompt_cache": {"warm": True, "ttl": "1h", "expires_at": NOW + 34 * 60, "misses": 2,
                     "miss_recache_tokens": 310_200, "recache_tokens_if_cold": 92_000,
                     "last_miss_cause": {"causes": ["tools_changed"], "tools_added": 2}},
}


def line(color=False, **changes) -> str:
    d = copy.deepcopy(DATA)
    for key, value in changes.items():
        if value is None:
            d.pop(key)
        else:
            d[key] = d[key] | value
    return statusline.render(d, now=NOW, color=color)


def test_full_line():
    p = pricing.lookup("claude-opus-5-6")
    late = 92_000 * (p.cache_write_1h - p.cache_read) / 1e6
    miss = 310_200 * (p.cache_write_1h - p.cache_read) / 1e6
    assert line() == (f"$4.10 | context 92k (9%) | cache 34m left, late return +${late:.2f} | "
                      f"2 cache misses +${miss:.2f} (tools changed)")


def test_cold_cache_says_what_the_next_message_costs():
    text = line(prompt_cache={"expires_at": NOW - 1, "warm": False})
    assert "cache cold, next message rewrites 92k for +$0.72" in text and "left" not in text


def test_missing_fields_are_left_out():
    assert line(prompt_cache=None) == "$4.10 | context 92k (9%)"
    assert line(prompt_cache={"recache_tokens_if_cold": None, "misses": 0}) == "$4.10 | context 92k (9%)"
    assert statusline.render({}, now=NOW) == ""
    assert "late return" not in line(model={"id": "someone-elses-model"})


@pytest.mark.parametrize("left,colored", [(34 * 60, False), (9 * 60, True)])
def test_warns_before_the_cache_expires(left, colored):
    text = line(color=True, prompt_cache={"expires_at": NOW + left, "misses": 0})
    assert ("\033[33m" in text) is colored


def test_budget_colors():
    kw = {"now": NOW, "session_budget": 5.0}
    assert "\033[33m$4.10 of $5.00" in statusline.render(DATA, **kw)
    assert "\033[31m" in statusline.render(DATA | {"cost": {"total_cost_usd": 6}}, **kw)


@pytest.mark.parametrize("stdin", ["", "not json", "[1]"])
def test_bad_input_never_fails(stdin, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    assert cli.main(["statusline"]) == 0
    assert "no session data" in capsys.readouterr().out


def test_cli_reads_the_budget_config(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[budget]\nsession_usd = 20\n")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(DATA)))
    assert cli.main(["statusline", "--config", str(cfg)]) == 0
    assert capsys.readouterr().out.startswith("$4.10 of $20.00 | ")
    cfg.write_text("not toml [")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(DATA)))
    assert cli.main(["statusline", "--config", str(cfg)]) == 0
