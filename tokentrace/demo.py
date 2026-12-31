"""Invented sessions, for trying tokentrace without any and for screenshots.

Nothing here comes from a real transcript.  ``write`` produces files in Claude
Code's format, and everything after that is the normal pipeline: the same
parser, database and pages.  The people behind these sessions come back late
often in the first weeks and rarely in the last ones, so ``compare`` has
something to find.
"""

from __future__ import annotations

import json
import random
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MARKER = ".tokentrace-demo"
SESSIONS = 36
WEEKS = 10
CHARS_PER_TOKEN = 3.3

PROJECTS = {
    "weather-cli": ["Add hourly forecast to the weather command", "Cache API responses on disk",
                    "Fix wrong units in the wind report", "Write tests for the parser", "Support city names with accents"],
    "recipe-box": ["Import recipes from plain text", "Speed up ingredient search", "Add a shopping list page",
                   "Fix duplicate tags", "Move image upload to a queue"],
    "trail-maps": ["Draw elevation profile under the map", "Load map tiles offline", "Fix distance rounding",
                   "Split the route planner into modules", "Add GPX export"],
}
ASKS = ["Now run the tests and fix what breaks", "Can you explain why that failed?", "Do the same for the other module",
        "Clean this up before I merge it", "Add a test for the edge case", "Check that the old behaviour still works"]
FILES = ["src/main.py", "src/parser.py", "src/store.py", "tests/test_parser.py", "README.md", "src/api.py"]
COMMANDS = ["pytest -q", "git diff", "ruff check src", "python -m build", "grep -rn TODO src", "cat build.log"]
TOOLS = {"Bash": 9_000, "Read": 4_200, "Edit": 3_600, "Grep": 5_200, "Write": 2_100, "Agent": 11_000, "WebFetch": 3_000,
         "mcp__tickets__search": 3_400, "mcp__tickets__create": 4_800, "mcp__tickets__comment": 3_900,
         "mcp__browser__open": 2_600, "mcp__browser__screenshot": 2_200}


@dataclass
class _Session:
    """Writes transcript lines while keeping the token counts consistent with the text."""
    rng: random.Random
    sid: str
    now: datetime
    model: str
    agent: str | None = None
    lines: list[dict[str, Any]] = field(default_factory=list)
    context: float = 0.0             # tokens in the prompt so far
    cached: int = 0                  # tokens the last call left in the cache
    last_call: datetime | None = None
    n: int = 0

    def add(self, **line: Any) -> None:
        self.n += 1
        line |= {"uuid": f"{self.sid[:8]}-{self.agent or 'main'}-{self.n}", "sessionId": self.sid,
                 "timestamp": self.now.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "isSidechain": self.agent is not None}
        if self.agent:
            line["agentId"] = self.agent
        self.lines.append(line)

    def text(self, chars: int) -> str:
        self.context += chars / CHARS_PER_TOKEN
        return ("demo text " * (chars // 10 + 1))[:chars]

    def wait(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def start(self) -> None:
        tools = [{"name": n, "description": self.text(c)} for n, c in TOOLS.items()]
        self.add(type="api-request-shape", shape={"system": [{"type": "text", "text": self.text(9_500)}], "tools": tools})
        files = [{"path": "/home/demo/CLAUDE.md", "content": self.text(2_400)},
                 {"path": "/home/demo/project/CLAUDE.md", "content": self.text(11_000)}]
        self.add(type="attachment", rendered=[{"content": "".join(f["content"] for f in files)}],
                 attachment={"type": "instructions", "files": files})
        self.add(type="attachment", rendered=[{"content": self.text(8_000)}], attachment={"type": "skill_listing"})

    def prompt(self, text: str, compact: bool = False) -> None:
        self.context += len(text) / CHARS_PER_TOKEN
        self.add(type="user", message={"role": "user", "content": text}, **({"isCompactSummary": True} if compact else {}))

    def call(self, content: list[dict[str, Any]], out: int) -> None:
        self.wait(self.rng.uniform(4, 25))
        lifetime = 300 if self.agent else 3600
        warm = self.last_call is not None and (self.now - self.last_call).total_seconds() < lifetime
        size = round(self.context)
        read = min(self.cached, size) if warm else 0
        write = size - read
        kind = "ephemeral_5m_input_tokens" if self.agent else "ephemeral_1h_input_tokens"
        self.add(type="assistant", version="2.1.358",
                 message={"id": f"msg_{self.sid[:8]}_{self.agent}_{self.n}", "model": self.model, "role": "assistant",
                          "content": content, "stop_reason": "tool_use" if content[-1]["type"] == "tool_use" else "end_turn",
                          "usage": {"input_tokens": 3, "cache_read_input_tokens": read, "cache_creation_input_tokens": write,
                                    "cache_creation": {kind: write}, "output_tokens": out}})
        self.cached, self.last_call = size, self.now
        self.context += out

    def tool(self, name: str, args: dict[str, Any], chars: int, seconds: float = 2.0) -> str:
        use = f"toolu_{self.sid[:8]}_{self.agent}_{self.n}"
        self.call([{"type": "tool_use", "id": use, "name": name, "input": args}], out=self.rng.randint(120, 900))
        self.wait(seconds)
        self.add(type="user", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": use, "content": self.text(chars), "is_error": self.rng.random() < 0.04}]})
        return use

    def compact(self) -> None:
        before = round(self.context)
        self.add(type="system", subtype="compact_boundary",
                 compactMetadata={"trigger": "manual", "preTokens": before, "postTokens": 22_000})
        self.context = 20_000
        self.prompt("Summary of the work so far. " * 60, compact=True)
        self.cached = 18_000

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(x) for x in self.lines) + "\n", encoding="utf-8")


def prepare(out: Path) -> None:
    """Empty the demo folder.  Refuses a folder with anything in it that ``demo`` did not create.

    The folder has the same layout as ``~/.claude`` (``projects/``) and as the
    data folder (``usage.db``), so clearing the wrong one would lose real history.
    """
    if out.exists() and any(out.iterdir()) and not (out / MARKER).exists():
        raise ValueError(f"{out} is not empty and was not made by tokentrace demo; choose a new folder")
    out.mkdir(parents=True, exist_ok=True)
    (out / MARKER).write_text("Made by tokentrace demo. The next run deletes projects/ and usage.db here.\n")
    shutil.rmtree(out / "projects", ignore_errors=True)
    for old in out.glob("usage.db*"):
        old.unlink()


def write(root: Path, end: datetime | None = None, seed: int = 7) -> int:
    """Write the demo transcripts under ``root``.  Returns how many sessions."""
    rng = random.Random(seed)
    end = end or datetime.now(timezone.utc).replace(hour=15, minute=0, second=0, microsecond=0)
    first = end - timedelta(weeks=WEEKS)
    for i in range(SESSIONS):
        progress = i / (SESSIONS - 1)
        start = first + (end - first - timedelta(days=2)) * progress + timedelta(minutes=rng.randint(-240, 240))
        project = rng.choice(list(PROJECTS))
        sid = f"{rng.getrandbits(32):08x}-demo-4000-8000-{i:012d}"
        model = rng.choices(["claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2"], [6, 3, 1])[0]
        _one(rng, root / f"-home-demo-{project}", sid, start, model, rng.choice(PROJECTS[project]), careful=progress > 0.6)
    return SESSIONS


def _one(rng: random.Random, folder: Path, sid: str, start: datetime, model: str, title: str, careful: bool) -> None:
    s = _Session(rng, sid, start, model)
    s.add(type="ai-title", aiTitle=title)
    s.start()
    s.prompt(title)
    for turn in range(rng.randint(3, 9)):
        if turn:
            late = rng.random() < (0.10 if careful else 0.38)
            if careful and s.context > 110_000:
                s.compact()
            s.wait(rng.uniform(4_500, 30_000) if late else rng.uniform(40, 900))
            s.prompt(rng.choice(ASKS))
        for _ in range(rng.randint(3, 14)):
            kind = rng.choices(["Read", "Bash", "Edit", "Grep", "browser", "Agent"], [5, 6, 4, 3, 0.6, 0.5])[0]
            if kind == "Read":
                s.tool("Read", {"file_path": f"/home/demo/project/{rng.choice(FILES)}"}, rng.randint(1_500, 16_000))
            elif kind == "Bash":
                big = rng.random() < 0.12
                s.tool("Bash", {"command": rng.choice(COMMANDS)}, rng.randint(18_000, 29_000) if big else rng.randint(100, 5_000),
                       seconds=rng.uniform(1, 40))
            elif kind == "Edit":
                s.tool("Edit", {"file_path": f"/home/demo/project/{rng.choice(FILES)}"}, rng.randint(80, 900))
            elif kind == "Grep":
                s.tool("Grep", {"pattern": "def ", "path": "src"}, rng.randint(200, 6_000))
            elif kind == "browser":
                s.tool("mcp__browser__open", {"url": "http://localhost:8000"}, rng.randint(1_000, 5_000))
            else:
                _subagent(rng, s, folder)
        s.call([{"type": "text", "text": "Done."}], out=rng.randint(300, 1_800))
    s.save(folder / f"{sid}.jsonl")


def _subagent(rng: random.Random, parent: _Session, folder: Path) -> None:
    name = f"a{rng.getrandbits(40):010x}"
    child = _Session(rng, parent.sid, parent.now + timedelta(seconds=30), "claude-haiku-5-5", agent=name)
    child.start()
    child.prompt("Find every place that builds a URL and report the file and line.")
    for _ in range(rng.randint(4, 12)):
        child.tool("Grep", {"pattern": "http", "path": "src"}, rng.randint(500, 9_000))
    child.call([{"type": "text", "text": "Found them."}], out=600)
    use = parent.tool("Agent", {"description": "Find URL builders", "subagent_type": "Explore", "prompt": "Find them"},
                      1_800, seconds=(child.now - parent.now).total_seconds() + 5)
    sub = folder / parent.sid / "subagents"
    child.save(sub / f"agent-{name}.jsonl")
    (sub / f"agent-{name}.meta.json").write_text(json.dumps(
        {"agentType": "Explore", "description": "Find URL builders", "toolUseId": use, "spawnDepth": 1}), encoding="utf-8")
