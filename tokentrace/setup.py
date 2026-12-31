"""Connect tokentrace to Claude Code: a status bar line and a sync when a session ends.

``tokentrace setup`` shows the change; ``--write`` makes it, after copying the
old settings file next to the original.  Nothing the user configured is
replaced: an existing status line stays unless ``--replace-statusline``.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

SETTINGS = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))) / "settings.json"
REFRESH_S = 30            # re-run while idle, so the cache countdown keeps moving
HOOK_TIMEOUT_S = 30       # SessionEnd hooks get 1.5 seconds unless they ask for more


def executable() -> str:
    """Absolute path of the tokentrace command being run."""
    me = Path(sys.argv[0])
    if me.name == "tokentrace" and me.exists():
        return str(me.absolute())
    beside = Path(sys.executable).with_name("tokentrace")
    return str(beside) if beside.exists() else shutil.which("tokentrace") or "tokentrace"


def plan(settings: dict[str, Any], exe: str, statusline: bool = True, hook: bool = True,
         replace_statusline: bool = False) -> tuple[dict[str, Any], list[str]]:
    """Return the new settings and one line per change or reason for none."""
    new = deepcopy(settings)
    notes: list[str] = []
    cmd = shlex.quote(exe)
    if statusline:
        want = {"type": "command", "command": f"{cmd} statusline", "refreshInterval": REFRESH_S}
        have = settings.get("statusLine")
        if have == want:
            notes.append("status line: already set")
        elif have and not replace_statusline and not _ours(have, "statusline"):
            notes.append("status line: kept yours; pass --replace-statusline to use tokentrace's")
        else:
            new["statusLine"] = want
            notes.append("status line: added" if not have else "status line: updated")
    if hook:
        want = {"type": "command", "command": f"{cmd} sync --quiet", "timeout": HOOK_TIMEOUT_S}
        hooks = new.setdefault("hooks", {})
        groups = hooks.setdefault("SessionEnd", []) if isinstance(hooks, dict) else None
        if not isinstance(groups, list):
            raise ValueError("the hooks section of the settings file has an unexpected shape")
        mine = [(g, i) for g in groups if isinstance(g, dict)
                for i, h in enumerate(g.get("hooks") or []) if _ours(h, "sync")]
        if mine and mine[0][0]["hooks"][mine[0][1]] == want:
            notes.append("sync when a session ends: already set")
        elif mine:
            mine[0][0]["hooks"][mine[0][1]] = want
            notes.append("sync when a session ends: updated")
        else:
            groups.append({"hooks": [want]})
            notes.append("sync when a session ends: added")
    return new, notes


def _ours(entry: Any, command: str) -> bool:
    text = entry.get("command") if isinstance(entry, dict) else None
    try:
        words = shlex.split(text) if isinstance(text, str) else []
    except ValueError:
        return False
    return len(words) >= 2 and Path(words[0]).name == "tokentrace" and words[1] == command


def load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8") or "{}")
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def write(path: Path, settings: dict[str, Any]) -> Path | None:
    """Write the settings atomically.  Returns the backup path, if there was a file to back up."""
    target = path.resolve()               # keep a symlinked settings file a symlink
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if target.exists():
        backup = target.with_name(f"{target.name}.tokentrace-{time.strftime('%Y%m%d-%H%M%S')}.bak")
        shutil.copy2(target, backup)
    tmp = target.with_name(target.name + ".tokentrace-tmp")
    tmp.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if backup:
        shutil.copymode(backup, tmp)
    tmp.replace(target)
    return backup
