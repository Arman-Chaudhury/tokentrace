"""Budget and cache-expiry alerts for ``tokentrace watch``.

Three kinds of alert, each printed once per threshold:

* ``session_budget``  the watched session passed ``warn_at`` of its budget, then the budget
* ``day_budget``      spend across every session today (local date) did the same
* ``cache_expiring``  the session has been idle long enough that its prompt cache expires
                      soon.  This is the moment /compact is cheap: it still reads from cache.
* ``cache_expired``   the cache has expired, so the next message rewrites the whole context.
                      /compact would pay that same rewrite now, so the advice changes.

Defaults can live in ``~/.config/tokentrace/config.toml``::

    [budget]
    session_usd = 20
    day_usd = 60
    warn_at = 0.8          # fraction of a budget that triggers the first warning
    expiry_lead_min = 10   # minutes before cache expiry to warn
    notify = true          # macOS notification as well as the terminal line

Command-line flags override the file.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from . import attribution, checks, pricing
from .adapters import claude_code
from .schema import Event

CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "tokentrace" / "config.toml"
# Below this context size an expired cache costs too little to interrupt anyone.
MIN_EXPIRY_CONTEXT = 20_000
# How often the other sessions' spend for today is re-read, in seconds.
DAY_REFRESH_S = 60.0


@dataclass
class Budget:
    session_usd: float | None = None
    day_usd: float | None = None
    warn_at: float = 0.8
    expiry_lead_s: float = 600.0
    notify: bool = False


@dataclass
class Alert:
    code: str
    message: str
    key: str


def load_config(path: Path | str | None = None) -> dict[str, Any]:
    """The ``[budget]`` table of the config file, or ``{}`` when there is none."""
    p = Path(path) if path else CONFIG_PATH
    if not p.is_file():
        return {}
    import tomllib
    with p.open("rb") as fh:
        data = tomllib.load(fh)
    return dict(data.get("budget") or {})


def from_sources(config: dict[str, Any], session_usd: float | None = None, day_usd: float | None = None,
                 warn_at: float | None = None, notify: bool | None = None) -> Budget:
    """Build a Budget from the config file, with explicit flags taking precedence."""
    def pick(flag, key, default):
        return flag if flag is not None else config.get(key, default)
    b = Budget(
        session_usd=_num(pick(session_usd, "session_usd", None)),
        day_usd=_num(pick(day_usd, "day_usd", None)),
        warn_at=float(pick(warn_at, "warn_at", 0.8)),
        expiry_lead_s=float(config.get("expiry_lead_min", 10)) * 60,
        notify=bool(pick(notify, "notify", False)),
    )
    if not 0 < b.warn_at <= 1:
        raise ValueError(f"warn_at must be between 0 and 1, got {b.warn_at}")
    return b


def _num(v: Any) -> float | None:
    if v is None or v == "" or v == 0:
        return None
    return float(v)


# --------------------------------------------------------------------------- #
# Spend for one local day
# --------------------------------------------------------------------------- #

def local_day(ts: str) -> date | None:
    dt = attribution.parse_ts(ts)
    return dt.astimezone().date() if dt else None


def events_cost_on(events: list[Event], day: date) -> float:
    total = 0.0
    for e in events:
        if e.kind != "api_call" or not e.ts or local_day(e.ts) != day:
            continue
        total += pricing.event_cost(e) or 0.0
    return total


@dataclass
class DaySpend:
    """Spend today in every session except the watched one, cached by file mtime."""
    root: Path | str
    exclude: str
    clock: Callable[[], float] = time.time
    _cache: dict[str, tuple[float, date, float]] = field(default_factory=dict)
    _checked: float = -1e18
    _total: float = 0.0

    def others(self, day: date) -> float:
        now = self.clock()
        if now - self._checked < DAY_REFRESH_S:
            return self._total
        self._checked = now
        start = datetime.combine(day, datetime.min.time()).astimezone().timestamp()
        total = 0.0
        for r in claude_code.list_sessions(self.root):
            if r["session_id"] == self.exclude or r["modified"] < start or r["bytes"] == 0:
                continue
            hit = self._cache.get(r["path"])
            if hit and hit[0] == r["modified"] and hit[1] == day:
                total += hit[2]
                continue
            try:
                cost = events_cost_on(claude_code.parse_session(r["path"]), day)
            except (OSError, ValueError):
                continue
            self._cache[r["path"]] = (r["modified"], day, cost)
            total += cost
        self._total = total
        return total


# --------------------------------------------------------------------------- #
# The monitor
# --------------------------------------------------------------------------- #

@dataclass
class Status:
    session_usd: float
    day_usd: float
    idle_s: float | None
    ttl_s: float | None
    context: int
    rewrite_usd: float | None


class Monitor:
    def __init__(self, budget: Budget, root: Path | str, session_id: str,
                 clock: Callable[[], float] = time.time, day_spend: DaySpend | None = None):
        self.budget = budget
        self.clock = clock
        self.day_spend = day_spend or DaySpend(root, session_id, clock)
        self.fired: set[str] = set()

    def status(self, events: list[Event]) -> Status:
        now = self.clock()
        today = datetime.fromtimestamp(now).astimezone().date()
        session = sum(pricing.event_cost(e) or 0.0 for e in events if e.kind == "api_call")
        day = self.day_spend.others(today) + events_cost_on(events, today)
        main = [e for e in events if e.kind == "api_call" and e.agent_id is None
                and not e.payload.get("synthetic") and e.ts]
        if not main:
            return Status(session, day, None, None, 0, None)
        last = main[-1]
        last_write = next((e for e in reversed(main) if e.cache_write_tokens), last)
        ttl = checks._ttl_s(last_write, 300.0)
        dt = attribution.parse_ts(last.ts)
        idle = now - dt.timestamp() if dt else None
        ctx = last.context_tokens + last.output_tokens
        rate = pricing.write_rate(last.model, ttl >= 3600)
        rewrite = ctx * rate / 1e6 if rate is not None else None
        return Status(session, day, idle, ttl, ctx, rewrite)

    def check(self, events: list[Event]) -> list[Alert]:
        s = self.status(events)
        out: list[Alert] = []
        b = self.budget
        out += self._threshold("session", s.session_usd, b.session_usd, "this session")
        today = datetime.fromtimestamp(self.clock()).astimezone().date().isoformat()
        out += self._threshold(f"day:{today}", s.day_usd, b.day_usd, "today across all sessions")
        out += self._expiry(s, events)
        return out

    def _threshold(self, scope: str, spent: float, limit: float | None, label: str) -> list[Alert]:
        if not limit:
            return []
        out = []
        for frac in sorted({self.budget.warn_at, 1.0}):
            key = f"{scope}:{frac}"
            if spent >= limit * frac and key not in self.fired:
                self.fired.add(key)
                code = "session_budget" if scope == "session" else "day_budget"
                if frac >= 1.0:
                    msg = f"over budget: ${spent:,.2f} spent {label}, budget ${limit:,.2f}"
                else:
                    msg = f"{frac:.0%} of budget: ${spent:,.2f} of ${limit:,.2f} spent {label}"
                out.append(Alert(code, msg, key))
        return out

    def _expiry(self, s: Status, events: list[Event]) -> list[Alert]:
        if s.idle_s is None or s.ttl_s is None or s.context < MIN_EXPIRY_CONTEXT:
            return []
        last_ts = max(e.ts for e in events if e.kind == "api_call" and e.ts)
        cost = f"~${s.rewrite_usd:,.2f}" if s.rewrite_usd is not None else "the cache-write price"
        ttl_txt = _fmt_dur(s.ttl_s)
        lead = min(self.budget.expiry_lead_s, s.ttl_s / 2)
        if s.idle_s >= s.ttl_s:
            key = f"expired:{last_ts}"
            if key in self.fired:
                return []
            self.fired.add(key)
            self.fired.add(f"expiring:{last_ts}")
            return [Alert("cache_expired", (
                f"cache expired after {ttl_txt} idle: the next message rewrites {s.context // 1000}k tokens "
                f"({cost}). /compact now costs about the same, so if you are switching tasks, /clear first."), key)]
        if s.idle_s >= s.ttl_s - lead:
            key = f"expiring:{last_ts}"
            if key in self.fired:
                return []
            self.fired.add(key)
            left = _fmt_dur(s.ttl_s - s.idle_s)
            return [Alert("cache_expiring", (
                f"cache expires in {left}: if you are stepping away, /compact now while it reads from cache. "
                f"Coming back after expiry rewrites {s.context // 1000}k tokens ({cost})."), key)]
        return []


def status_line(s: Status, b: Budget) -> str:
    parts = [f"session ${s.session_usd:,.2f}" + (f" of ${b.session_usd:,.2f}" if b.session_usd else ""),
             f"today ${s.day_usd:,.2f}" + (f" of ${b.day_usd:,.2f}" if b.day_usd else "")]
    if s.ttl_s is not None:
        parts.append(f"cache lifetime {_fmt_dur(s.ttl_s)}")
    return "budget: " + ", ".join(parts)


def notify(alert: Alert) -> None:
    """Best-effort macOS notification; silent everywhere else."""
    if sys.platform != "darwin":
        return
    title = {"session_budget": "Session budget", "day_budget": "Daily budget",
             "cache_expiring": "Cache expiring", "cache_expired": "Cache expired"}.get(alert.code, "tokentrace")
    msg = alert.message.replace("\\", "").replace('"', "'")
    try:
        subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "tokentrace: {title}"'],
                       check=False, timeout=5, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


def _fmt_dur(s: float) -> str:
    s = max(s, 0)
    if s >= 3600:
        h = s / 3600
        return f"{h:.0f} hour" if abs(h - round(h)) < 0.05 else f"{h:.1f} hours"
    m = round(s / 60)
    return f"{m} minute{'s' if m != 1 else ''}" if m else f"{s:.0f} seconds"
