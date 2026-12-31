"""Where tokentrace keeps its own files.

One fixed place per user, so every command reads the same history no matter
which directory it runs from.  Override with ``TOKENTRACE_HOME``.
"""

from __future__ import annotations

import os
from pathlib import Path


def data_dir() -> Path:
    override = os.environ.get("TOKENTRACE_HOME")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "tokentrace"


def db_path() -> Path:
    return data_dir() / "usage.db"


def dashboard_dir() -> Path:
    return data_dir() / "dashboard"
