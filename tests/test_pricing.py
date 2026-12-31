"""The price table: current models, long-prompt tiers, and prices borrowed from an older model."""

from __future__ import annotations

import pytest

from tokentrace import pricing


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
