"""agentwatch's hook on a remote Linux machine, copied there as ~/.agentwatch/hook.py.

Claude Code and Codex hooks run it, and so can the end of a long job. It
appends one JSON line to ~/.agentwatch/events.jsonl, which the Windows tray
follows over SSH. Standalone on purpose: the remote machine has none of
agentwatch, only Python 3.

    python3 ~/.agentwatch/hook.py --tool claude --event Stop   # a hook; payload on stdin
    python3 ~/.agentwatch/hook.py --job train.py --exit $?     # the end of a job

It never fails loudly: a crashing hook would show up as noise in the agent's turn.
"""

import json
import os
import sys
import time

try:
    import fcntl
except ImportError:  # not Linux: only the tests run it elsewhere
    fcntl = None

FOLDER = os.path.join(os.path.expanduser("~"), ".agentwatch")
EVENTS = os.path.join(FOLDER, "events.jsonl")
# The tray reads the whole file again after each reconnect, so keep it small.
# Renamed, not truncated: `tail -F` sees a new file and reads it from the start.
MAX_BYTES = 256 * 1024


def _arg(argv, name, default=""):
    if name in argv and argv.index(name) + 1 < len(argv):
        return argv[argv.index(name) + 1]
    return default


def record(argv, raw):
    if "--job" in argv:
        job, code = _arg(argv, "--job", "job"), _arg(argv, "--exit", "0")
        failed = code not in ("", "0")
        return {
            "tool": "job",
            "session": "job-" + os.urandom(6).hex(),
            "event": "JobFailed" if failed else "JobDone",
            "cwd": os.getcwd(),
            "message": "%s failed with exit code %s" % (job, code)
            if failed
            else "%s finished" % job,
        }
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {
        "tool": _arg(argv, "--tool", "claude"),
        "session": payload.get("session_id") or payload.get("sessionId") or "unknown",
        "event": _arg(argv, "--event") or payload.get("hook_event_name") or "",
        "cwd": payload.get("cwd") or os.getcwd(),
        "model": payload.get("model") or "",
        "message": payload.get("message") or "",
    }


def append(event):
    os.makedirs(FOLDER, exist_ok=True)
    # Locked, so hooks running at once write in the order they stamp their
    # times, and never both rotate the file -- the second rename would carry
    # the first hook's fresh line into .1, unread.
    with open(os.path.join(FOLDER, "lock"), "a") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if os.path.getsize(EVENTS) > MAX_BYTES:
                os.replace(EVENTS, EVENTS + ".1")
        except OSError:
            pass
        event["ts"] = time.time()
        with open(EVENTS, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")


def main(argv, stdin):
    raw = ""
    if "--job" not in argv and not stdin.isatty():
        raw = stdin.read()
    append(record(argv, raw))


if __name__ == "__main__":
    try:
        main(sys.argv[1:], sys.stdin)
    except Exception:
        pass
    sys.exit(0)
