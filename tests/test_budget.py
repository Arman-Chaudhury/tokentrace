"""Budget thresholds, day spend across sessions, and cache-expiry alerts."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tokentrace import budget, cli, pricing, watch
from tokentrace.adapters import claude_code
from tokentrace.schema import Event

from conftest import MODEL, SESSION

T0 = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc).timestamp()


def _call(i: int, ts: float, read: int = 0, write: int = 0, w1h: int | None = None, out: int = 100,
          inp: int = 5) -> Event:
    iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    payload = {} if w1h is None else {"cache_write_1h_tokens": w1h}
    return Event(id=f"c{i}", session_id="s", source="test", kind="api_call", ts=iso, model=MODEL,
                 input_tokens=inp, cache_read_tokens=read, cache_write_tokens=write, output_tokens=out,
                 payload=payload)


class NoOthers(budget.DaySpend):
    def others(self, day):
        return 0.0


def _monitor(b: budget.Budget, now: float, others: float = 0.0) -> budget.Monitor:
    clock = {"t": now}
    ds = NoOthers(root=".", exclude="s")
    if others:
        ds.others = lambda day: others          # type: ignore[method-assign]
    m = budget.Monitor(b, ".", "s", clock=lambda: clock["t"], day_spend=ds)
    m._clock_box = clock                        # test handle to move time
    return m


# ---- thresholds -------------------------------------------------------------

def test_session_budget_warns_once_per_threshold():
    events = [_call(0, T0, write=100_000, w1h=100_000)]
    cost = pricing.event_cost(events[0])
    m = _monitor(budget.Budget(session_usd=cost / 0.9), T0 + 10)       # 90% spent
    codes = [(a.code, a.key) for a in m.check(events)]
    assert codes == [("session_budget", "session:0.8")]
    assert m.check(events) == []                                         # no repeat
    events.append(_call(1, T0 + 20, read=100_000, out=50_000))
    alerts = m.check(events)
    assert [a.key for a in alerts] == ["session:1.0"] and "over budget" in alerts[0].message


def test_day_budget_counts_other_sessions_today():
    events = [_call(0, T0, inp=1000, out=0)]
    m = _monitor(budget.Budget(day_usd=10.0), T0 + 10, others=9.5)
    [a] = m.check(events)
    assert a.code == "day_budget" and "today across all sessions" in a.message
    assert m.status(events).day_usd == pytest.approx(9.5 + pricing.event_cost(events[0]))


def test_events_cost_on_uses_the_local_date():
    e = _call(0, T0)
    day = datetime.fromtimestamp(T0).astimezone().date()
    assert budget.events_cost_on([e], day) == pytest.approx(pricing.event_cost(e))
    assert budget.events_cost_on([e], day.replace(year=2020)) == 0.0


def test_day_spend_reads_other_sessions_and_caches(projects_root, session_path, monkeypatch):
    events = claude_code.parse_session(session_path)
    day = budget.local_day(next(e.ts for e in events if e.kind == "api_call"))
    ds = budget.DaySpend(projects_root, exclude="someone-else", clock=lambda: 0.0)
    # the fixture file's mtime is "now"; any day before that counts it
    total = ds.others(day)
    assert total == pytest.approx(budget.events_cost_on(events, day)) and total > 0
    calls = {"n": 0}
    real = claude_code.parse_session
    monkeypatch.setattr(claude_code, "parse_session", lambda p: (calls.__setitem__("n", calls["n"] + 1), real(p))[1])
    assert ds.others(day) == total and calls["n"] == 0                   # within the refresh window
    ds._checked = -1e18
    assert ds.others(day) == total and calls["n"] == 0                   # unchanged mtime: cached
    assert budget.DaySpend(projects_root, exclude=SESSION).others(day) == 0.0


# ---- cache expiry -------------------------------------------------------------

def test_expiring_then_expired_for_a_one_hour_cache():
    events = [_call(0, T0, write=300_000, w1h=300_000)]
    m = _monitor(budget.Budget(), T0 + 30 * 60)
    assert m.check(events) == []                                         # 30 min idle: fine
    m._clock_box["t"] = T0 + 52 * 60
    [a] = m.check(events)
    assert a.code == "cache_expiring" and "/compact now" in a.message and "8 minutes" in a.message
    assert m.check(events) == []
    m._clock_box["t"] = T0 + 61 * 60
    [b] = m.check(events)
    assert b.code == "cache_expired" and "/clear" in b.message
    rate = pricing.lookup(MODEL).cache_write_1h
    assert f"${(300_000 + 5 + 100) * rate / 1e6:,.2f}" in b.message
    # new activity starts a new idle episode
    events.append(_call(1, T0 + 62 * 60, read=300_000, w1h=0))
    m._clock_box["t"] = T0 + 63 * 60
    assert m.check(events) == []


def test_five_minute_cache_uses_a_shorter_lead():
    events = [_call(0, T0, write=50_000, w1h=0)]
    m = _monitor(budget.Budget(), T0 + 160)                              # lead is capped at half the TTL
    [a] = m.check(events)
    assert a.code == "cache_expiring"


def test_small_context_never_alerts():
    events = [_call(0, T0, write=5_000, w1h=5_000)]
    assert _monitor(budget.Budget(), T0 + 2 * 3600).check(events) == []


# ---- config and CLI -----------------------------------------------------------

def test_config_file_and_flag_precedence(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("[budget]\nsession_usd = 20\nday_usd = 60\nwarn_at = 0.5\nexpiry_lead_min = 5\nnotify = true\n")
    b = budget.from_sources(budget.load_config(cfg))
    assert (b.session_usd, b.day_usd, b.warn_at, b.expiry_lead_s, b.notify) == (20, 60, 0.5, 300, True)
    b = budget.from_sources(budget.load_config(cfg), session_usd=5, warn_at=0.9)
    assert (b.session_usd, b.day_usd, b.warn_at) == (5, 60, 0.9)
    assert budget.load_config(tmp_path / "missing.toml") == {}
    with pytest.raises(ValueError):
        budget.from_sources({}, warn_at=1.5)


def test_notify_calls_osascript_on_macos(monkeypatch):
    seen = []
    monkeypatch.setattr(budget.sys, "platform", "darwin")
    monkeypatch.setattr(budget.subprocess, "run", lambda args, **kw: seen.append(args))
    budget.notify(budget.Alert("cache_expired", 'say "hi"', "k"))
    assert seen and seen[0][0] == "osascript" and "Cache expired" in seen[0][2] and '"hi"' not in seen[0][2]


def test_cli_watch_once_prints_budget_line(projects_root, tmp_path, capsys):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[budget]\nsession_usd = 0.001\n")
    assert cli.main(["--root", str(projects_root), "watch", "--once", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "budget: session $" in out and "of $0.00" in out and "$$ session_budget: over budget" in out
    assert cli.main(["--root", str(projects_root), "watch", "--once", "--no-alerts"]) == 0
    assert "budget:" not in capsys.readouterr().out


def test_watch_loop_alerts_while_the_transcript_is_idle(session_path, projects_root, monkeypatch):
    """No file changes at all: the expiry alert must still fire as the clock moves."""
    events = claude_code.parse_session(session_path)
    last = max(e.ts for e in events if e.kind == "api_call" and e.agent_id is None)
    t_last = datetime.fromisoformat(last.replace("Z", "+00:00")).timestamp()
    clock = {"t": t_last + 60}
    ticks = {"n": 0}

    def fake_sleep(_):
        ticks["n"] += 1
        clock["t"] += 3 * 3600
        if ticks["n"] > 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(watch.time, "sleep", fake_sleep)
    monkeypatch.setattr(budget, "MIN_EXPIRY_CONTEXT", 1)                  # fixture context is small
    buf = io.StringIO()
    rc = watch.watch(str(session_path), root=projects_root, interval=0, out=buf,
                     limits=budget.Budget(), clock=lambda: clock["t"])
    text = buf.getvalue()
    assert rc == 0 and "$$ cache_expired" in text and text.count("cache_expired") == 1
