"""Versioned price table.

Prices are USD per million tokens, Anthropic first-party API list prices, from
https://platform.claude.com/docs/en/about-claude/pricing (read 2026-12-30).
``PRICING_VERSION`` is stored alongside every computed cost so old reports can
be recomputed when the table changes.  Cache-write and cache-read rates that
Anthropic has not published per model use the standard multipliers
(write = 1.25x input, read = 0.10x input); those rows are marked ``assumed``.

Cache writes come in two TTLs with different prices: 5-minute writes cost
1.25x input and 1-hour writes cost 2x input.  Claude Code writes almost all of
its cache with the 1-hour TTL, so the split matters.  Adapters put the 1-hour
share of an event's ``cache_write_tokens`` in ``payload["cache_write_1h_tokens"]``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

PRICING_VERSION = "2026-12-30"


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float
    cache_write: float                 # 5-minute TTL write
    cache_write_1h: float = 0.0        # 1-hour TTL write
    assumed_cache: bool = False
    long_over: int | None = None       # prompts above this many tokens use ``long`` instead
    long: "Price | None" = None


def _std(inp: float, out: float, cache_read: float | None = None) -> Price:
    return Price(
        input=inp,
        output=out,
        cache_read=cache_read if cache_read is not None else round(inp * 0.10, 4),
        cache_write=round(inp * 1.25, 4),
        cache_write_1h=round(inp * 2.0, 4),
        assumed_cache=cache_read is None,
    )


# Keys are model-id prefixes.  Lookup strips "[1m]" and trailing date suffixes
# and then tries progressively shorter dash-separated prefixes.
PRICES: dict[str, Price] = {
    "claude-fable-5-2": _std(8.00, 40.00, cache_read=0.20),
    "claude-mythos-5-2": _std(8.00, 40.00, cache_read=0.20),
    "claude-fable-5-1": _std(10.00, 50.00, cache_read=0.25),
    "claude-mythos-5-1": _std(10.00, 50.00, cache_read=0.25),
    "claude-fable-5": _std(10.00, 50.00),
    "claude-opus-5-6": _std(4.00, 20.00, cache_read=0.20),
    "claude-opus-5-5": _std(4.00, 20.00, cache_read=0.20),
    "claude-opus-5": _std(5.00, 25.00),
    "claude-opus-4-8": _std(5.00, 25.00),
    "claude-opus-4-7": _std(5.00, 25.00),
    "claude-opus-4-6": _std(5.00, 25.00),
    "claude-opus-4-5": _std(5.00, 25.00),
    "claude-sonnet-5-6": _std(2.00, 10.00, cache_read=0.10),
    "claude-sonnet-5-5": _std(2.00, 10.00, cache_read=0.10),
    "claude-sonnet-5": _std(2.00, 10.00),
    "claude-sonnet-4-6": _std(3.00, 15.00),
    "claude-sonnet-4-5": _std(3.00, 15.00),
    # The only current model priced by prompt length: 5x above 100k tokens.
    "claude-haiku-5-5": replace(_std(0.10, 0.50, cache_read=0.01), long_over=100_000,
                                long=_std(0.50, 2.50, cache_read=0.05)),
    "claude-haiku-4-5": _std(1.00, 5.00),
}

FREE_MODELS = {"<synthetic>", "", None}


def normalize_model(model: str | None) -> str:
    if not model:
        return ""
    m = model.strip()
    if m.endswith("[1m]"):
        m = m[:-4]
    parts = m.split("-")
    # drop a trailing 8-digit date snapshot like 20251001
    if parts and len(parts[-1]) == 8 and parts[-1].isdigit():
        parts = parts[:-1]
    return "-".join(parts)


def priced_as(model: str | None) -> str | None:
    """The table row used for ``model``: its own id, or the closest shorter prefix."""
    parts = normalize_model(model).split("-")
    while parts:
        cand = "-".join(parts)
        if cand in PRICES:
            return cand
        parts.pop()
    return None


def borrowed_from(model: str | None) -> str | None:
    """The older model whose price stands in for ``model``, or None when it has its own row.

    A point release (``claude-opus-5-7``) falls back to the row of its base
    version (``claude-opus-5``), which can be well off.
    """
    if model in FREE_MODELS:
        return None
    row = priced_as(model)
    return row if row is not None and row != normalize_model(model) else None


def lookup(model: str | None) -> Price | None:
    if model in FREE_MODELS:
        return Price(0, 0, 0, 0)
    row = priced_as(model)
    return PRICES[row] if row is not None else None


def cost_usd(model: str | None, input_tokens: int, cache_read: int, cache_write: int, output: int,
             cache_write_1h: int = 0) -> float | None:
    """Return the USD cost, or None when the model is not in the table.

    ``cache_write`` is the total written; ``cache_write_1h`` is the part of it
    written with the 1-hour TTL (priced higher).  Pass one call at a time: a
    model priced by prompt length needs the size of each prompt, not a sum.
    """
    p = lookup(model)
    if p is None:
        return None
    if p.long is not None and input_tokens + cache_read + cache_write > (p.long_over or 0):
        p = p.long
    cache_write_1h = min(max(cache_write_1h, 0), cache_write)
    return (
        input_tokens * p.input
        + cache_read * p.cache_read
        + (cache_write - cache_write_1h) * p.cache_write
        + cache_write_1h * p.cache_write_1h
        + output * p.output
    ) / 1_000_000


def call_rates(e) -> tuple[float, float, float, float] | None:
    """USD per token for one ``api_call``: fresh input, cache read, cache write, output.

    The write rate blends the two cache lifetimes in the proportion the call used.
    """
    p = lookup(e.model)
    if p is None:
        return None
    if p.long is not None and e.context_tokens > (p.long_over or 0):
        p = p.long
    w1h = min(max(int((e.payload or {}).get("cache_write_1h_tokens") or 0), 0), e.cache_write_tokens)
    share = w1h / e.cache_write_tokens if e.cache_write_tokens else 0.0
    write = share * p.cache_write_1h + (1 - share) * p.cache_write
    return p.input / 1e6, p.cache_read / 1e6, write / 1e6, p.output / 1e6


def write_rate(model: str | None, one_hour: bool) -> float | None:
    """USD per million tokens for a cache write at the given TTL."""
    p = lookup(model)
    if p is None:
        return None
    return p.cache_write_1h if one_hour else p.cache_write


def event_cost(e) -> float | None:
    """Cost of one ``api_call`` event, honouring the 1-hour cache-write split."""
    return cost_usd(e.model, e.input_tokens, e.cache_read_tokens, e.cache_write_tokens, e.output_tokens,
                    int((e.payload or {}).get("cache_write_1h_tokens") or 0))
