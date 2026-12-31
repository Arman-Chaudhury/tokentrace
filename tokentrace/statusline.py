"""One line for Claude Code's status bar: cost, context, and what waiting will cost.

Claude Code runs the configured command with session data as JSON on stdin and
shows what it prints.  Everything here comes from that JSON plus the price
table; no transcript is read, so it stays fast in long sessions.

    $4.10 of $20.00 | context 92k (9%) | cache 34m left, late return +$0.72 | 2 cache misses +$2.42 (tools changed)

Fields: https://code.claude.com/docs/en/statusline
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from . import pricing

SEP = " | "
MIN_COLD_TOKENS = 20_000     # below this, a cold cache is too cheap to mention
MIN_MISS_USD = 0.05
YELLOW, RED, DIM = "33", "31", "2"


def render(data: dict[str, Any], session_budget: float | None = None, warn_at: float = 0.8,
           lead_s: float = 600.0, now: float | None = None, color: bool = True) -> str:
    now = time.time() if now is None else now
    paint = (lambda s, c: f"\033[{c}m{s}\033[0m") if color else (lambda s, c: s)
    model = _dict(data, "model").get("id")
    parts = [
        _cost(_dict(data, "cost"), session_budget, warn_at, paint),
        _context(_dict(data, "context_window")),
        _cache(_dict(data, "prompt_cache"), model, lead_s, now, paint),
        _misses(_dict(data, "prompt_cache"), model, paint),
    ]
    return SEP.join(p for p in parts if p)


def _cost(cost: dict[str, Any], budget: float | None, warn_at: float, paint) -> str:
    usd = _num(cost.get("total_cost_usd"))
    if usd is None:
        return ""
    if not budget:
        return f"${usd:,.2f}"
    text = f"${usd:,.2f} of ${budget:,.2f}"
    return paint(text, RED) if usd >= budget else paint(text, YELLOW) if usd >= budget * warn_at else text


def _context(cw: dict[str, Any]) -> str:
    tokens = _num(cw.get("total_input_tokens"))
    if not tokens:
        return ""
    pct = _num(cw.get("used_percentage"))
    return f"context {_k(tokens)}" + (f" ({pct:.0f}%)" if pct is not None else "")


def _cache(pc: dict[str, Any], model: str | None, lead_s: float, now: float, paint) -> str:
    tokens = _num(pc.get("recache_tokens_if_cold")) or 0
    if tokens < MIN_COLD_TOKENS:
        return ""
    extra = _extra_usd(tokens, model, pc.get("ttl"))
    expires = _num(pc.get("expires_at"))
    if expires is None:
        return ""
    left = expires - now
    if left <= 0 or pc.get("warm") is False:
        money = f" for +${extra:,.2f}" if extra is not None else ""
        return paint(f"cache cold, next message rewrites {_k(tokens)}{money}", RED)
    money = f", late return +${extra:,.2f}" if extra is not None else ""
    text = f"cache {_left(left)} left{money}"
    ttl = 3600.0 if pc.get("ttl") == "1h" else 300.0
    return paint(text, YELLOW) if left <= min(lead_s, ttl / 2) else text


def _misses(pc: dict[str, Any], model: str | None, paint) -> str:
    n = int(_num(pc.get("misses")) or 0)
    extra = _extra_usd(_num(pc.get("miss_recache_tokens")) or 0, model, pc.get("ttl"))
    if not n or extra is None or extra < MIN_MISS_USD:
        return ""
    causes = _dict(pc, "last_miss_cause").get("causes")
    why = f" ({str(causes[0]).replace('_', ' ')})" if isinstance(causes, list) and causes else ""
    return paint(f"{n} cache miss{'es' if n != 1 else ''} +${extra:,.2f}{why}", DIM)


def _extra_usd(tokens: float, model: str | None, ttl: Any) -> float | None:
    """What writing ``tokens`` to the cache costs beyond reading them from it."""
    p = pricing.lookup(model) if model else None
    if p is None:
        return None
    write = p.cache_write_1h if ttl == "1h" else p.cache_write
    return tokens * (write - p.cache_read) / 1e6


def _dict(d: dict[str, Any], key: str) -> dict[str, Any]:
    v = d.get(key)
    return v if isinstance(v, dict) else {}


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _k(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 999_500 else f"{n / 1000:.0f}k" if n >= 1000 else f"{n:.0f}"


def _left(s: float) -> str:
    return f"{s / 60:.0f}m" if s >= 60 else f"{s:.0f}s"


def main(stdin, stdout, budget=None) -> int:
    """Never fail: an error here would blank the user's status bar."""
    try:
        data = json.load(stdin)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        print("tokentrace: no session data on stdin", file=stdout)
        return 0
    kw = {} if budget is None else {"session_budget": budget.session_usd, "warn_at": budget.warn_at,
                                    "lead_s": budget.expiry_lead_s}
    print(render(data, color=not os.environ.get("NO_COLOR"), **kw), file=stdout)
    return 0
