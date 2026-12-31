"""Did a change of habit save money?  Two periods, side by side.

Total spend says little: a busy week costs more than a quiet one.  The measure
here is waste per $100 spent, where waste is what was paid for

* idle returns    rewriting an expired cache instead of reading it
* cache breaks    rewriting a warm cache because the model or the prefix changed
* large output    carrying the part of a tool result above ~1,000 tokens

Each session is split by the local day its calls ran on, so one that spans
both periods counts in both.  Sessions differ a lot from each other, so the
change comes with a 95% interval from resampling whole sessions.  When that
interval includes zero, the difference could be chance.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Iterable

from . import attribution, checks, pricing, savings
from .budget import local_day
from .schema import Event

KINDS = {"idle": "idle returns", "breaks": "cache breaks", "output": "large output"}
RESAMPLES = 2_000
MIN_SESSIONS = 5             # fewer than this per period and no interval is worth showing


@dataclass
class Day:
    """One session's numbers on one local day."""
    session_id: str
    day: date
    cost: float = 0.0
    idle: float = 0.0
    breaks: float = 0.0
    output: float = 0.0
    calls: int = 0
    prompts: int = 0
    returns: int = 0                 # expired-cache rewrites
    compacts: int = 0                # compactions the user asked for
    context: int = 0                 # prompt tokens, summed over calls
    cached: int = 0                  # of those, read from cache
    models: Counter = field(default_factory=Counter)

    @property
    def waste(self) -> float:
        return self.idle + self.breaks + self.output


def measure(events: list[Event]) -> list[Day]:
    """Split one session into days."""
    days: dict[date, Day] = {}

    def at(ts: str | None) -> Day | None:
        d = local_day(ts or "")
        return days.setdefault(d, Day(events[0].session_id, d)) if d else None

    calls = [e for e in events if e.kind == "api_call" and not e.payload.get("synthetic")]
    for e in calls:
        if (d := at(e.ts)) is None:
            continue
        usd = pricing.event_cost(e) or 0.0
        d.cost += usd
        d.calls += 1
        d.context += e.context_tokens
        d.cached += e.cache_read_tokens
        d.models[pricing.normalize_model(e.model)] += usd
    for e in events:
        if e.kind == "prompt" and e.agent_id is None and not e.payload.get("meta_only") \
                and not e.payload.get("compact_summary") and (d := at(e.ts)):
            d.prompts += 1
        elif e.kind == "compaction" and e.payload.get("trigger") == "manual" and (d := at(e.ts)):
            d.compacts += 1
    for f in checks.cache_rewarms(events, checks.Thresholds()):
        if (d := at(f.data["ts"])) is None:
            continue
        extra = f.data.get("extra_cost_usd") or 0.0
        if f.code == "cache_rewarm":
            d.idle += extra
            d.returns += 1
        elif f.data.get("cause") != "compaction":
            d.breaks += extra
    for r in savings.oversized_rows(events, calls):
        if d := at(r["ts"]):
            d.output += r["saved_usd"]
    return [days[k] for k in sorted(days)]


@dataclass
class Period:
    first: date | None
    last: date | None
    days: list[Day]

    def total(self, name: str) -> float:
        return sum(getattr(d, name) for d in self.days)

    @property
    def sessions(self) -> int:
        return len({d.session_id for d in self.days if d.calls})

    def per_100(self, name: str) -> float:
        cost = self.total("cost")
        return 100 * self.total(name) / cost if cost else 0.0

    def by_session(self) -> list[tuple[float, float]]:
        """(waste, cost) for each session."""
        rows: dict[str, list[float]] = {}
        for d in self.days:
            r = rows.setdefault(d.session_id, [0.0, 0.0])
            r[0] += d.waste
            r[1] += d.cost
        return [(w, c) for w, c in rows.values() if c > 0]

    def main_model(self) -> tuple[str, float] | None:
        """The model with the most spend, and its share."""
        spend: Counter = Counter()
        for d in self.days:
            spend.update(d.models)
        total = sum(spend.values())
        if not total:
            return None
        name, usd = spend.most_common(1)[0]
        return name, usd / total

    def to_dict(self) -> dict[str, Any]:
        cost, context, prompts = self.total("cost"), self.total("context"), self.total("prompts")
        model = self.main_model()
        return {
            "first": self.first.isoformat() if self.first else None,
            "last": self.last.isoformat() if self.last else None,
            "sessions": self.sessions, "calls": int(self.total("calls")), "prompts": int(prompts),
            "cost_usd": round(cost, 4), "waste_usd": round(self.total("waste"), 4),
            "waste_per_100": round(self.per_100("waste"), 3),
            **{f"{k}_per_100": round(self.per_100(k), 3) for k in KINDS},
            "idle_returns_per_100_prompts": round(100 * self.total("returns") / prompts, 2) if prompts else 0.0,
            "manual_compactions": int(self.total("compacts")),
            "average_context": round(context / self.total("calls")) if self.total("calls") else 0,
            "cache_hit_rate": round(self.total("cached") / context, 4) if context else 0.0,
            "main_model": model[0] if model else None, "main_model_share": round(model[1], 3) if model else 0.0,
        }


@dataclass
class Comparison:
    before: Period
    after: Period
    change: float | None                       # relative change in waste per dollar, -0.4 = 40% less
    low: float | None = None                   # 95% interval of ``change``
    high: float | None = None

    @property
    def verdict(self) -> str:
        if self.change is None:
            return "not comparable: one of the periods has no spend, or the first one has no waste"
        if self.low is None or self.high is None:
            if min(self.before.sessions, self.after.sessions) >= MIN_SESSIONS:
                return "no clear change: nearly all the waste in the first period comes from one or two sessions"
            return f"too few sessions to judge (need {MIN_SESSIONS} in each period)"
        if self.high < 0:
            return "less waste, and more than chance would explain"
        if self.low > 0:
            return "more waste, and more than chance would explain"
        return "no clear change: a difference this size could be chance"

    def to_dict(self) -> dict[str, Any]:
        def r(x): return None if x is None else round(x, 4)
        return {"before": self.before.to_dict(), "after": self.after.to_dict(), "change": r(self.change),
                "low": r(self.low), "high": r(self.high), "verdict": self.verdict}


def split(days: Iterable[Day], on: date, first: date | None = None, last: date | None = None) -> Comparison:
    """Compare the days before ``on`` with ``on`` and later."""
    kept = [d for d in days if (first is None or d.day >= first) and (last is None or d.day <= last)]
    halves = [[d for d in kept if d.day < on], [d for d in kept if d.day >= on]]
    a, b = (Period(min((d.day for d in h), default=None), max((d.day for d in h), default=None), h) for h in halves)
    was, now = a.per_100("waste"), b.per_100("waste")
    if not was or not b.total("cost"):
        return Comparison(a, b, None)
    c = Comparison(a, b, now / was - 1)
    x, y = a.by_session(), b.by_session()
    if min(len(x), len(y)) >= MIN_SESSIONS:
        c.low, c.high = _interval(x, y)
    return c


def _interval(x: list[tuple[float, float]], y: list[tuple[float, float]]) -> tuple[float | None, float | None]:
    rng = random.Random(0)            # same data, same answer
    changes = []
    for _ in range(RESAMPLES):
        was, now = _ratio(rng.choices(x, k=len(x))), _ratio(rng.choices(y, k=len(y)))
        if was > 0:
            changes.append(now / was - 1)
    if len(changes) < RESAMPLES * 0.9:
        return None, None
    changes.sort()
    return changes[int(0.025 * len(changes))], changes[int(0.975 * len(changes)) - 1]


def _ratio(rows: list[tuple[float, float]]) -> float:
    return sum(w for w, _ in rows) / sum(c for _, c in rows)


def weekly(days: Iterable[Day], weeks: int = 16) -> list[tuple[date, Period]]:
    """Periods of one week, starting on Mondays, oldest first.  Weeks without spend are left out."""
    by: dict[date, list[Day]] = {}
    for d in days:
        by.setdefault(d.day - timedelta(days=d.day.weekday()), []).append(d)
    out = [(w, Period(w, w + timedelta(days=6), by[w])) for w in sorted(by)]
    return [(w, p) for w, p in out if p.total("cost") > 0][-weeks:]


def text(c: Comparison) -> str:
    a, b = c.before.to_dict(), c.after.to_dict()
    L = [f"{'':<34} {'before':>14} {'after':>14}",
         f"{'':<34} {a['first'] or '-':>14} {b['first'] or '-':>14}",
         f"{'':<34} {'to ' + (a['last'] or '-'):>14} {'to ' + (b['last'] or '-'):>14}"]

    def line(label, key, fmt):
        L.append(f"{label:<34} {fmt(a[key]):>14} {fmt(b[key]):>14}")

    line("sessions", "sessions", str)
    line("spend", "cost_usd", lambda v: f"${v:,.2f}")
    line("waste per $100 spent", "waste_per_100", lambda v: f"${v:,.2f}")
    for k, name in KINDS.items():
        line(f"  {name}", f"{k}_per_100", lambda v: f"${v:,.2f}")
    line("late returns per 100 prompts", "idle_returns_per_100_prompts", lambda v: f"{v:.1f}")
    line("/compact runs", "manual_compactions", str)
    line("average context per call", "average_context", lambda v: f"{v:,}")
    line("cache hit rate", "cache_hit_rate", lambda v: f"{v:.0%}")
    L.append("")
    if c.change is not None:
        rng = f" (95% interval {c.low:+.0%} to {c.high:+.0%})" if c.low is not None and c.high is not None else ""
        L.append(f"Waste per dollar changed by {c.change:+.0%}{rng}.")
    L.append(f"Verdict: {c.verdict}.")
    if a["main_model"] and b["main_model"] and a["main_model"] != b["main_model"]:
        L.append(f"Note: most spend moved from {a['main_model']} ({a['main_model_share']:.0%}) to {b['main_model']} "
                 f"({b['main_model_share']:.0%}). Models price cache writes differently, so part of the change can come "
                 "from that. Late returns per 100 prompts does not depend on price.")
    return "\n".join(L)
