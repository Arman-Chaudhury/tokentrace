"""Before and after: the split, the interval, and the verdicts."""

from __future__ import annotations

import json
from datetime import date

import pytest

from tokentrace import cli, compare, pricing
from tokentrace.compare import Day
from tokentrace.schema import Event

SPLIT = date(2026, 11, 15)


def days(before: list[float], after: list[float], cost: float = 10.0) -> list[Day]:
    """One session per number; each number is the dollars it wasted."""
    out = [Day(f"b{i}", date(2026, 11, 1 + i), cost=cost, idle=w, calls=1) for i, w in enumerate(before)]
    return out + [Day(f"a{i}", date(2026, 11, 15 + i), cost=cost, idle=w, calls=1) for i, w in enumerate(after)]


def test_clear_drop_is_called_one():
    c = compare.split(days([5, 4, 6, 5, 4, 6], [1, 1, 2, 1, 1, 2]), SPLIT)
    assert c.before.per_100("waste") == pytest.approx(50)
    assert c.change == pytest.approx(8 / 30 - 1) and c.high < 0
    assert c.verdict.startswith("less waste")


def test_one_bad_session_is_not_a_trend():
    c = compare.split(days([2, 0, 1, 0, 1, 9], [1, 1, 1, 0, 1, 1]), SPLIT)
    assert c.low < 0 < c.high and c.verdict.startswith("no clear change")
    alone = compare.split(days([0, 0, 0, 0, 0, 9], [1, 1, 1, 0, 1, 1]), SPLIT)
    assert alone.low is None and "one or two sessions" in alone.verdict


def test_same_data_gives_the_same_interval():
    rows = days([5, 1, 6, 5, 0, 6], [1, 3, 2, 1, 5, 2])
    a, b = compare.split(rows, SPLIT), compare.split(rows, SPLIT)
    assert (a.low, a.high) == (b.low, b.high)


def test_says_when_there_is_too_little_to_judge():
    c = compare.split(days([5, 5], [1, 1]), SPLIT)
    assert c.change == pytest.approx(-0.8) and c.low is None and "too few sessions" in c.verdict
    assert "not comparable" in compare.split(days([5, 5], []), SPLIT).verdict
    assert "not comparable" in compare.split([], SPLIT).verdict
    assert "Verdict" in compare.text(compare.split([], SPLIT))


def test_date_limits():
    c = compare.split(days([5, 5, 5], [1, 1, 1]), SPLIT, first=date(2026, 11, 2), last=date(2026, 11, 16))
    assert c.before.sessions == 2 and c.after.sessions == 2


def test_measure_splits_a_session_by_day_and_finds_the_late_return():
    def call(day, hour, n, read, write):
        return Event(id=f"c{n}", session_id="s", source="test", kind="api_call", ts=f"2026-11-{day}T{hour}:00:00.000Z",
                     turn=n, model="claude-opus-5-6", cache_read_tokens=read, cache_write_tokens=write,
                     output_tokens=10, payload={"cache_write_1h_tokens": write})
    events = [call("10", "17", 1, 0, 100_000), call("12", "17", 2, 0, 101_000)]
    rows = compare.measure(events)
    assert len(rows) == 2 and rows[0].idle == 0 and rows[1].returns == 1
    p = pricing.lookup("claude-opus-5-6")
    assert rows[1].idle == pytest.approx(101_000 * (p.cache_write_1h - p.cache_read) / 1e6, rel=0.02)
    assert sum(d.cost for d in rows) == pytest.approx(sum(pricing.event_cost(e) for e in events))


def test_weeks_start_on_monday_and_skip_empty_ones():
    rows = [Day("a", date(2026, 11, 8), cost=1), Day("a", date(2026, 11, 9), cost=1), Day("b", date(2026, 11, 25), cost=1),
            Day("c", date(2026, 11, 17), cost=0)]
    assert [w for w, _ in compare.weekly(rows)] == [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 23)]


def test_cli(projects_root, capsys):
    assert cli.main(["--root", str(projects_root), "compare", "2026-01-01", "--json"]) == 0
    assert set(json.loads(capsys.readouterr().out)) >= {"before", "after", "change", "verdict"}
    with pytest.raises(SystemExit):
        cli.main(["compare", "soon"])
