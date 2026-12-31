"""The price table: current models, long-prompt tiers, and prices borrowed from an older model."""

from __future__ import annotations

import pytest

from tokentrace import attribution, checks, pricing, store
from tokentrace.schema import Event


@pytest.mark.parametrize("model,inp,read,out", [
    ("claude-fable-5-2", 8.0, 0.20, 40.0),
    ("claude-opus-5-6", 4.0, 0.20, 20.0),
    ("claude-sonnet-5-6", 2.0, 0.10, 10.0),
    ("claude-sonnet-5-5", 2.0, 0.10, 10.0),
])
def test_current_models_use_their_own_row(model, inp, read, out):
    p = pricing.lookup(model)
    assert (p.input, p.cache_read, p.output) == (inp, read, out)
    assert p.cache_write == inp * 1.25 and p.cache_write_1h == inp * 2


def test_haiku_costs_more_above_100k_prompt_tokens():
    short = pricing.cost_usd("claude-haiku-5-5", 0, 100_000, 0, 1_000)
    long = pricing.cost_usd("claude-haiku-5-5", 1, 100_000, 0, 1_000)
    assert short == pytest.approx((100_000 * 0.01 + 1_000 * 0.50) / 1e6)
    assert long == pytest.approx((0.50 + 100_000 * 0.05 + 1_000 * 2.50) / 1e6)


def test_daily_totals_price_each_call_by_its_own_length(tmp_path):
    calls = [Event(id=f"c{i}", session_id="s", source="test", kind="api_call", ts="2026-12-30T12:00:00Z",
                   model="claude-haiku-5-5", cache_read_tokens=60_000) for i in range(2)]
    conn = store.open_db(tmp_path / "t.db")
    store.ingest(conn, calls)
    # 120k tokens in total, but neither prompt passes 100k
    assert store.daily_totals(conn)[0]["cost_usd"] == pytest.approx(2 * 60_000 * 0.01 / 1e6)


def _one_call(model: str) -> list[Event]:
    return [Event(id="c", session_id="s", source="test", kind="api_call", ts="2026-12-30T12:00:00Z", model=model,
                  output_tokens=1_000_000, payload={"has_usage": True})]


def test_borrowed_price_is_reported_not_silent():
    assert pricing.borrowed_from("claude-opus-5-6") is None
    assert pricing.borrowed_from("claude-opus-5-6[1m]") is None
    assert pricing.borrowed_from("claude-haiku-4-5-20251001") is None
    assert pricing.borrowed_from("claude-opus-5-9") == "claude-opus-5"
    events = _one_call("claude-opus-5-9")
    found = [f for f in checks.run_all(events, attribution.build(events)) if f.code == "borrowed_model_price"]
    assert len(found) == 1 and found[0].data["models"] == {"claude-opus-5-9": "claude-opus-5"}
    assert found[0].data["cost_usd"] == pytest.approx(25.0)
    events = _one_call("claude-opus-5-6")
    assert not [f for f in checks.run_all(events, attribution.build(events)) if f.code == "borrowed_model_price"]
