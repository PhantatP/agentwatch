"""Append-only event log and the session state derived from it.

Hooks only append; the tray derives everything. That keeps hook latency low,
which matters because a hook blocks the CLI turn while it runs.
"""

import contextlib
import json
import msvcrt
import os
import time
from dataclasses import dataclass, field

from . import paths, proc, transcript

MAX_EVENTS_BYTES = 512 * 1024
LOCK_TRIES = 2500  # x 2ms: give up after ~5s rather than hang the agent's turn
# How long a finished turn shows as "idle" (the green ring) before going quiet.
# A session panel in an editor stays open for hours, and green that long stops
# meaning "just finished".
IDLE_FADE = 120
# Claude Code sends this Notification 60s after every finished turn. It is not a
# question or a permission prompt, so it must not turn the icon amber -- which,
# never cleared until the next prompt, kept terminal sessions amber for hours.
IDLE_NUDGE = "waiting for your input"
NEWLINE = bytes([10])

# event -> session status. Events not listed leave status unchanged.
STATUS_BY_EVENT = {
    "SessionStart": "quiet",  # open, but nothing has finished: no green ring
    "UserPromptSubmit": "running",
    "PreToolUse": "running",
    "PostToolUse": "running",
    "PreInvocation": "running",  # Antigravity: before each model call
    "PermissionRequest": "waiting",
    "Notification": "waiting",
    "Stop": "idle",
    "Interrupt": "idle",
    "SessionEnd": "ended",
}

# event -> notification kind. Absent means "no notification". The wording for
# each kind lives in the tray, which is the only thing that shows it.
NOTIFY_BY_EVENT = {
    "Stop": "done",
    "PermissionRequest": "permission",
    "Interrupt": "aborted",
    "JobDone": "job_done",  # the end of a job on a remote machine
    "JobFailed": "job_failed",
}


@contextlib.contextmanager
def _locked():
    """Hold the event-log lock. Hooks from several sessions append at once, and
    on Windows an append is not atomic across processes: unguarded, writes tore
    lines and left gaps. Polls every 2ms: msvcrt.LK_LOCK retries only once a
    second, which would stall a Claude turn a full second on any collision."""
    with open(paths.EVENTS.with_suffix(".lock"), "a+b") as lock:
        lock.seek(0)
        for _ in range(LOCK_TRIES):
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.002)
        else:
            raise TimeoutError("event log stayed locked")
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def append(event: dict) -> None:
    paths.ensure_data()
    event.setdefault("ts", time.time())
    line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
    with _locked(), open(paths.EVENTS, "ab") as fh:
        fh.write(line)


def rotate_if_large(offset: int) -> int:
    """Keep the tail only, and return where a reader that had read up to
    `offset` should continue in the trimmed file. Called by the tray, never by
    a hook. Locked, so an event appended mid-rotation is not lost.

    Bytes are kept exactly: rewritten in text mode, every \\n became \\r\\n,
    and the reader's offset stopped matching the file -- it re-read the whole
    log, toasting every old Stop again. Trims to half the cap, so the file is
    not rewritten on every check."""
    try:
        if paths.EVENTS.stat().st_size <= MAX_EVENTS_BYTES:
            return offset
    except OSError:
        return offset
    with _locked():
        data = paths.EVENTS.read_bytes()
        unread = data[min(offset, len(data)) :]  # appended since the reader's last poll
        start = len(data) - MAX_EVENTS_BYTES // 2
        start = (
            data.index(NEWLINE, start) + 1
            if data.find(NEWLINE, start) != -1
            else len(data)
        )
        start = min(start, len(data) - len(unread))  # never cut into what is unread
        keep = data[start:]
        tmp = paths.EVENTS.with_suffix(".tmp")
        tmp.write_bytes(keep)
        os.replace(tmp, paths.EVENTS)
        return len(keep) - len(unread)


def read_events(offset: int = 0):
    """Yield (new_offset, events), reading only bytes appended since offset.

    Binary mode: byte offsets stay meaningful, and a half-written final line is
    left for the next poll instead of being parsed as truncated JSON.
    """
    try:
        size = paths.EVENTS.stat().st_size
    except OSError:
        return 0, []
    if size < offset:  # file was rotated or replaced
        offset = 0
    if size == offset:
        return offset, []
    with open(paths.EVENTS, "rb") as fh:
        fh.seek(offset)
        data = fh.read()
    cut = data.rfind(NEWLINE)
    if cut == -1:
        return offset, []
    complete, new_offset = data[: cut + 1], offset + cut + 1
    out = []
    for line in complete.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return new_offset, out


@dataclass
class Session:
    tool: str
    sid: str
    cwd: str = ""
    pid: int = 0  # a Linux pid when `wsl` names the distro the session runs in
    wsl: str = ""
    remote: str = ""  # the machine it runs on, reached over SSH; then pid is 0
    model: str = ""
    transcript: str = ""
    status: str = "idle"
    since: float = field(default_factory=time.time)
    last_event: str = ""
    agents: dict = field(default_factory=dict)  # mid-turn subagent id -> transcript
    background: dict = field(default_factory=dict)  # pending task id -> label

    @property
    def win_pid(self) -> int:
        """The pid for Windows window lookups: none for a WSL session."""
        return 0 if self.wsl else self.pid

    @property
    def state(self) -> str:
        """Status as shown. A turn that ended while its agents or background
        tasks still work has not really finished, so it reads as running. A finished
        one is news only briefly: after IDLE_FADE it goes quiet."""
        if self.status != "idle":
            return self.status
        if self.agents or self.background:
            return "running"
        return "quiet" if time.time() - self.since > IDLE_FADE else "idle"


class Sessions:
    """Live session table, fed incrementally from the event log."""

    STALE_AFTER = 12 * 3600

    def __init__(self):
        self.by_key: dict[tuple[str, str], Session] = {}
        self.offset = 0
        self.last_event: dict[str, float] = {}  # tool -> newest event time

    def poll(self):
        """Read new events. Returns the list of (event, session) to notify on."""
        self.offset, events = read_events(self.offset)
        notifications = []
        for ev in events:
            tool, sid = ev.get("tool", "?"), ev.get("session", "?")
            if not ev.get("remote"):  # the hooks check is about this machine's hooks
                self.last_event[tool] = max(
                    self.last_event.get(tool, 0.0), ev.get("ts", 0.0)
                )
            key = (tool, sid)
            name = ev.get("event", "")
            if tool == "job":  # a finished job is a toast, not a session to list
                job = Session(tool=tool, sid=sid, cwd=ev.get("cwd", ""),
                              remote=ev.get("remote", ""), since=ev.get("ts", time.time()))
                notifications.append((ev, job))
                continue
            sess = self.by_key.get(key)
            if sess is None:
                # Dated from its first event, not from when the tray read it:
                # rebuilt from history at startup, it would otherwise look new.
                sess = Session(tool=tool, sid=sid, since=ev.get("ts", time.time()))
                self.by_key[key] = sess
            for attr in ("cwd", "pid", "wsl", "remote", "model", "transcript"):
                if ev.get(attr):
                    setattr(sess, attr, ev[attr])
            status = STATUS_BY_EVENT.get(name)
            if name == "Notification" and IDLE_NUDGE in (ev.get("message") or ""):
                status = None  # a reminder that the turn ended, not a question
            if status and status != sess.status:
                sess.status = status
                sess.since = ev.get("ts", time.time())
            sess.last_event = name
            if name == "Stop":
                sess.agents = transcript.live_agents(sess.transcript)
                sess.background = transcript.background(sess.transcript)
            if status == "ended":
                self.by_key.pop(key, None)
            elif name == "Stop" and (sess.agents or sess.background):
                # The main agent paused to wait on its agents or background
                # tasks -- or woke to read one's result. Each ending wakes it
                # again, so only the Stop after the last one is "done".
                continue
            elif name in NOTIFY_BY_EVENT:
                notifications.append((ev, sess))
        self._drop_stale()
        return notifications

    def reconcile(self):
        """Correct sessions whose status no event will ever fix.

        Neither CLI emits an event when you hit Esc or close the terminal, so
        without this a stopped session shows as working forever; and none when
        you answer a permission prompt, so an answered one stays amber until the
        turn ends. Two independent checks: the owning process is gone, or the
        transcript has moved on -- the turn ended, or work resumed after the
        prompt.
        """
        for key, sess in list(self.by_key.items()):
            # A WSL check reaches the distro's /proc. Were the distro stopped,
            # that starts it, once: the pid is gone, so the session goes too.
            alive = proc.wsl_alive(sess.wsl, sess.pid) if sess.wsl else proc.process_alive(sess.pid)
            if sess.pid and not alive:
                del self.by_key[key]
                continue
            sess.agents = transcript.live_agents(sess.transcript)
            sess.background = transcript.background(sess.transcript)
            if sess.status not in ("running", "waiting"):
                continue
            # Only an entry written after this status began counts. Claude
            # writes a new prompt ~140ms after the UserPromptSubmit hook, so
            # just after it the tail still holds the previous turn's end.
            state, when = transcript.latest(sess.transcript)
            if when is None or when <= sess.since:
                continue
            when = min(when, time.time())  # an unstamped entry counts as new
            if state == "idle":
                sess.status, sess.since = "idle", when
            elif state == "running" and sess.status == "waiting":
                sess.status, sess.since = "running", when

    def _drop_stale(self):
        cutoff = time.time() - self.STALE_AFTER
        for key, sess in list(self.by_key.items()):
            if sess.since < cutoff:
                del self.by_key[key]

    def active(self):
        order = {"waiting": 0, "running": 1, "idle": 2, "quiet": 3}
        return sorted(
            self.by_key.values(), key=lambda s: (order.get(s.state, 3), -s.since)
        )

    def agent_count(self) -> int:
        return sum(len(s.agents) for s in self.by_key.values())

    def background_count(self) -> int:
        return sum(len(s.background) for s in self.by_key.values())

    def aggregate(self) -> str:
        statuses = {s.state for s in self.by_key.values()}
        if "waiting" in statuses:
            return "waiting"
        if "running" in statuses:
            return "running"
        if "idle" in statuses:
            return "idle"
        if statuses:
            return "quiet"
        return "none"
