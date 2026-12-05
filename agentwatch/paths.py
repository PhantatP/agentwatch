"""Filesystem locations. Runtime state lives outside OneDrive to avoid sync churn."""
import os
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
GEMINI_HOME = HOME / ".gemini"  # Antigravity's config lives under it

CLAUDE_PROJECTS = CLAUDE_HOME / "projects"
CODEX_SESSIONS = CODEX_HOME / "sessions"

DATA = Path(os.environ.get("LOCALAPPDATA") or HOME) / "agentwatch"
EVENTS = DATA / "events.jsonl"
USAGE_CACHE = DATA / "usage_cache.json"
LIMITS_CACHE = DATA / "limits_cache.json"
TRAY_LOCK = DATA / "tray.pid"
LOG = DATA / "agentwatch.log"
REMOTES = DATA / "remotes.json"  # {name: ssh host}, written by install.py --remote


def wsl_path(distro: str, linux_path: str) -> str:
    """A path inside a WSL distro, as Windows reaches it."""
    return "\\\\wsl.localhost\\" + distro + linux_path.replace("/", "\\")


def ensure_data() -> Path:
    DATA.mkdir(parents=True, exist_ok=True)
    return DATA
