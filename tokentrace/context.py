"""What fills the context, and what each piece costs for as long as it stays there.

The attribution tree answers "which step spent this".  This module answers a
different question: "what was the model re-reading, and who put it there".
Every API call pays for its whole prompt again, so a 5,000-token file read on
the third call of a 200-call session is paid for 198 times.  Here that cost
goes to the file, not to the calls that happened to follow it.

Method, per agent:

1. Text enters the context in pieces: system prompt, tool definitions,
   instruction files, messages, tool output, the model's own replies.  The
   transcript gives each piece's size in characters (replies in tokens).
2. The API reports the exact prompt size of every call.  The growth since the
   previous call is divided among the pieces that arrived in between, in
   proportion to their estimated size.  So the pieces always add up to the
   real prompt size; only the split between pieces that arrived together is an
   estimate.
3. Growth the pieces cannot plausibly explain is shown as ``not itemized``
   rather than spread over them.
4. Each call's input cost is laid over the pieces in prompt order: the front of
   the prompt is what was read from cache, then what was written, then fresh
   input.  A piece's cost is ``entry`` on its first call and ``carry`` after.

Entry plus carry plus output equals the session's cost.  ``ContextCost.gap_usd``
is the difference, and a check fails if it is not zero.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from . import pricing
from .attribution import _tool_label
from .schema import Event

# Measured on 1,700 calls: 2.9 for system prompt and tool JSON, 3.6 for conversation.
CHARS_PER_TOKEN = 3.0
# How far above its estimate a piece may be scaled before the rest counts as not itemized.
MAX_SCALE = 1.25

NOT_ITEMIZED = "not itemized"
MEDIA = "images and documents"
REPLIES = "replies and thinking"
MESSAGES = "your messages"
AGENT_PROMPTS = "subagent prompts"
TOOL_OUTPUT = "tool output"
SUMMARY = "compaction summaries"
# Text every session carries before any work happens, and again after a compaction.
STANDING = frozenset(("system prompt", "built-in tool definitions", "MCP tool definitions", "MCP server instructions",
                      "instruction files", "skill list", "agent list", "deferred tool names"))
MCP_ORIGINS = ("MCP tool definitions", "MCP server instructions")


@dataclass
class _Piece:
    origin: str
    label: str
    tokens: float
    base: bool = False           # part of the fixed front of the prompt
    startup: bool = False        # present before the agent did anything
    chars: int = 0
    entry_usd: float = 0.0
    carry_usd: float = 0.0
    entered: float = 0.0         # tokens at entry
    calls: int = 0


@dataclass
class Row:
    origin: str
    label: str
    tokens: int                  # tokens when it entered, summed over pieces
    pieces: int
    carried_calls: int           # calls that re-read it, for the longest-lived piece
    entry_usd: float
    carry_usd: float

    @property
    def usd(self) -> float:
        return self.entry_usd + self.carry_usd

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"usd": round(self.usd, 6)}


@dataclass
class ContextCost:
    total_usd: float = 0.0
    output_usd: float = 0.0
    origins: list[Row] = field(default_factory=list)      # label is "" here
    items: list[Row] = field(default_factory=list)        # one row per origin and label
    sessions: int = 1
    start_tokens: int = 0        # main thread's context before the first message
    start_usd: float = 0.0       # what it cost to carry, in every agent and after every compaction
    unused_mcp: list[Row] = field(default_factory=list)   # servers whose tools were never called

    @property
    def input_usd(self) -> float:
        return sum(r.usd for r in self.origins)

    @property
    def gap_usd(self) -> float:
        return self.total_usd - self.output_usd - self.input_usd

    @property
    def itemized(self) -> float:
        """Share of the input cost that is tied to a named piece."""
        rest = sum(r.usd for r in self.origins if r.origin == NOT_ITEMIZED)
        return 1 - rest / self.input_usd if self.input_usd else 1.0

    def to_dict(self) -> dict[str, Any]:
        return {"total_usd": round(self.total_usd, 6), "output_usd": round(self.output_usd, 6),
                "input_usd": round(self.input_usd, 6), "itemized_share": round(self.itemized, 4), "sessions": self.sessions,
                "start_tokens": self.start_tokens, "start_usd": round(self.start_usd, 6),
                "origins": [r.to_dict() for r in self.origins], "items": [r.to_dict() for r in self.items],
                "unused_mcp": [r.to_dict() for r in self.unused_mcp]}


def build(events: list[Event]) -> ContextCost:
    by_agent: dict[str | None, list[Event]] = {}
    for e in events:
        if not e.payload.get("meta_only"):
            by_agent.setdefault(e.agent_id, []).append(e)
    uses = {e.id: e for e in events if e.kind == "tool_use"}
    out = ContextCost()
    pieces: list[_Piece] = []
    for agent, evs in by_agent.items():
        walk = _Walk(agent, uses)
        for e in evs:
            walk.step(e)
        out.total_usd += walk.total_usd
        out.output_usd += walk.output_usd
        pieces += walk.done + walk.base + walk.talk
        if agent is None:
            out.start_tokens = round(walk.start_tokens)
    out.start_usd = sum(p.entry_usd + p.carry_usd for p in pieces if p.startup or p.origin in STANDING)
    out.origins = _rows(pieces, by_label=False)
    out.items = _rows(pieces, by_label=True)
    called = {s for s in (_server(e.tool_name) for e in uses.values()) if s}
    out.unused_mcp = _rows([p for p in pieces if p.origin in MCP_ORIGINS and _slug(p.label) not in called],
                           by_label=True, merge_origins=True)
    return out


# Labels that mean the same thing in every session, so they can be added up.
_STABLE = STANDING | {"skills used", "reminders", MEDIA, NOT_ITEMIZED, "file change notices", "attached files"}


def combine(costs: list[ContextCost]) -> ContextCost:
    """Add up several sessions.

    Pieces that belong to one session (a reply, a message, one command's
    output) fold into their origin; tool output keeps the tool's name.
    ``start_tokens`` becomes the median.
    """
    out = ContextCost(sessions=len(costs))
    starts = sorted(c.start_tokens for c in costs if c.start_tokens)
    out.start_tokens = starts[len(starts) // 2] if starts else 0
    for c in costs:
        out.total_usd += c.total_usd
        out.output_usd += c.output_usd
        out.start_usd += c.start_usd
    out.origins = _add_rows([r for c in costs for r in c.origins], lambda r: "")
    out.items = _add_rows([r for c in costs for r in c.items], _shared_label)
    out.unused_mcp = _add_rows([r for c in costs for r in c.unused_mcp], lambda r: r.label)
    return out


def _shared_label(r: Row) -> str:
    if r.origin == TOOL_OUTPUT:
        return r.label.split(":", 1)[0]
    return r.label if r.origin in _STABLE else r.origin


def _add_rows(rows: list[Row], label) -> list[Row]:
    out: dict[tuple[str, str], Row] = {}
    for r in rows:
        key = (r.origin, label(r))
        t = out.setdefault(key, Row(r.origin, key[1], 0, 0, 0, 0.0, 0.0))
        t.tokens += r.tokens
        t.pieces += r.pieces
        t.carried_calls = max(t.carried_calls, r.carried_calls)
        t.entry_usd += r.entry_usd
        t.carry_usd += r.carry_usd
    return sorted(out.values(), key=lambda r: -r.usd)


class _Walk:
    """Replays one agent's thread, keeping the pieces in the order they sit in the prompt."""

    def __init__(self, agent: str | None, uses: dict[str, Event]):
        self.agent = agent
        self.uses = uses
        self.base: list[_Piece] = []
        self.talk: list[_Piece] = []
        self.done: list[_Piece] = []          # pieces that left the context
        self.pending: list[_Piece] = []       # arrived since the last call; tokens is an estimate
        self.media = 0
        self.started = False
        self.start_tokens = 0.0
        self.total_usd = 0.0
        self.output_usd = 0.0

    def step(self, e: Event) -> None:
        p = e.payload
        if e.kind == "context":
            if p.get("base"):
                self._new_base(p.get("parts") or [])
            else:
                for origin, label, chars in p.get("parts") or []:
                    self._add(origin, label, chars)
        elif e.kind == "prompt":
            origin = SUMMARY if p.get("compact_summary") else MESSAGES if self.agent is None else AGENT_PROMPTS
            self._add(origin, _short(p.get("text")) or origin, p.get("chars") or 0)
            self.media += int(p.get("media") or 0)
        elif e.kind == "tool_result":
            use = self.uses.get(e.parent_id or "")
            self._add(TOOL_OUTPUT, _tool_label(use) if use else "unknown tool", p.get("chars") or 0)
            self.media += int(p.get("media") or 0)
        elif e.kind == "compaction":
            self.done += self.talk
            self.talk, self.pending, self.media = [], [], 0
        elif e.kind == "api_call" and not p.get("synthetic"):
            self._call(e)

    def _add(self, origin: str, label: str, chars: int, base: bool = False) -> None:
        if chars > 0:
            self.pending.append(_Piece(origin, label, chars / CHARS_PER_TOKEN, base=base, chars=chars))

    def _new_base(self, parts: list[list[Any]]) -> None:
        """A changed system prompt or tool list: keep what stayed, drop what went, queue what is new."""
        want = {(o, l): c for o, l, c in parts}
        have = {(p.origin, p.label): p for p in self.base}
        for key, piece in have.items():
            if want.get(key) != piece.chars:
                self.base.remove(piece)
                self.done.append(piece)
        self.pending = [p for p in self.pending if not p.base]
        for key, chars in want.items():
            if key not in have or have[key].chars != chars:
                self._add(*key, chars, base=True)

    def _call(self, e: Event) -> None:
        cost = pricing.event_cost(e) or 0.0
        self.total_usd += cost
        size = e.context_tokens
        if size:
            self._settle(size)
            self._charge(e)
        rates = pricing.call_rates(e)
        if rates:
            self.output_usd += e.output_tokens * rates[3]
        if e.output_tokens:
            self.pending.append(_Piece(REPLIES, f"turn {e.turn}", float(e.output_tokens)))

    def _settle(self, size: int) -> None:
        """Turn pending pieces into real ones so that everything adds up to ``size`` tokens."""
        new = size - sum(p.tokens for p in self.base) - sum(p.tokens for p in self.talk)
        guess = sum(p.tokens for p in self.pending)
        if new < guess * 0.25 and self.talk:
            # The prompt shrank, or grew far less than what arrived: older turns were cleared.
            shrink = min(guess - new, sum(p.tokens for p in self.talk))
            _scale(self.talk, 1 - shrink / sum(p.tokens for p in self.talk))
            new += shrink
        if new < 0:                               # only the base is left to give
            _scale(self.base, max(0.0, 1 + new / (sum(p.tokens for p in self.base) or 1)))
            new = 0
        limit = 1.0 if self.media else MAX_SCALE
        _scale(self.pending, min(new / guess, limit) if guess else 0.0)
        rest = new - sum(p.tokens for p in self.pending)
        if rest > 0.5:
            self.pending.append(_Piece(MEDIA, MEDIA, rest) if self.media else
                                _Piece(NOT_ITEMIZED, NOT_ITEMIZED, rest))
        for p in self.pending:
            p.entered = p.tokens
            p.startup = not self.started and p.origin not in (MESSAGES, AGENT_PROMPTS, SUMMARY, MEDIA)
        if not self.started:
            self.started = True
            self.start_tokens = sum(p.tokens for p in self.pending if p.startup)
        self.base += [p for p in self.pending if p.base]
        self.talk += [p for p in self.pending if not p.base]
        self.pending, self.media = [], 0

    def _charge(self, e: Event) -> None:
        rates = pricing.call_rates(e)
        if rates is None:
            return
        fresh, read, write, _ = rates
        read_end = float(e.cache_read_tokens)
        write_end = read_end + e.cache_write_tokens
        at = 0.0
        for p in (*self.base, *self.talk):
            end = at + p.tokens
            if end <= read_end:
                usd = p.tokens * read
            else:
                r = max(0.0, read_end - at)
                w = max(0.0, min(end, write_end) - max(at, read_end))
                usd = r * read + w * write + (p.tokens - r - w) * fresh
            if p.calls:
                p.carry_usd += usd
            else:
                p.entry_usd += usd
            p.calls += 1
            at = end


def _scale(pieces: list[_Piece], by: float) -> None:
    for p in pieces:
        p.tokens *= by


def _rows(pieces: list[_Piece], by_label: bool, merge_origins: bool = False) -> list[Row]:
    rows: dict[tuple[str, str], Row] = {}
    for p in pieces:
        if not p.calls:
            continue
        key = ("" if merge_origins else p.origin, p.label if by_label else "")
        r = rows.setdefault(key, Row(p.origin, key[1], 0, 0, 0, 0.0, 0.0))
        r.tokens += round(p.entered)
        r.pieces += 1
        r.carried_calls = max(r.carried_calls, p.calls - 1)
        r.entry_usd += p.entry_usd
        r.carry_usd += p.carry_usd
    return sorted(rows.values(), key=lambda r: -r.usd)


def _server(tool_name: str | None) -> str | None:
    bits = (tool_name or "").split("__")
    return _slug(bits[1]) if len(bits) >= 3 and bits[0] == "mcp" else None


def _slug(name: str) -> str:
    """Server names as shown (``claude.ai Notion``) and as used in tool names (``claude_ai_Notion``)."""
    return "".join(c if c.isalnum() else "_" for c in name).strip("_").lower()


def _short(text: Any, n: int = 60) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 3] + "..."
