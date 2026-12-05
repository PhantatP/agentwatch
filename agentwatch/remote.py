"""Follow agent events on remote machines over SSH.

A remote machine logs its events to ~/.agentwatch/events.jsonl (see
remote_hook.py). For each remote in remotes.json, the tray keeps one
`ssh <host> tail -F` running and copies each new line into the local event
log, so the rest of agentwatch sees remote sessions as it sees local ones.
"""

import json
import subprocess
import threading
import time

from . import paths, store

CREATE_NO_WINDOW = 0x08000000
FIRST_RETRY, LAST_RETRY = 5, 60  # seconds between reconnects, doubling

# The remote clock first, then the rotated-out log, the log, and whatever is
# appended to it. All of it, so nothing written while disconnected is missed;
# lines already copied are skipped.
FOLLOW = (
    "mkdir -p ~/.agentwatch && touch ~/.agentwatch/events.jsonl && date +%s.%N"
    " && cat ~/.agentwatch/events.jsonl.1 2>/dev/null; exec tail -n +1 -F ~/.agentwatch/events.jsonl"
)


def load() -> dict:
    """{name: host} for each remote that install.py --remote added."""
    try:
        with open(paths.REMOTES, "r", encoding="utf-8") as fh:
            remotes = json.load(fh)
    except (OSError, ValueError):
        return {}
    return remotes if isinstance(remotes, dict) else {}


def copied(name: str) -> set:
    """The remote timestamps of the events from `name` in the local log. A
    set, not the newest: lines need not arrive in time order, as when the
    remote clock steps back."""
    _, events = store.read_events(0)
    return {e["rts"] for e in events if e.get("remote") == name and "rts" in e}


def to_local(line: str, name: str, offset: float):
    """A remote log line as a local event: tagged with the remote's name, and
    its time moved to the local clock, which the remote's may not match. Never
    later than now: if the remote clock jumps after the offset was measured, a
    time in the future would hold its toasts back and keep its row forever."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict) or not isinstance(event.get("ts"), (int, float)):
        return None
    local = min(event["ts"] + offset, time.time())
    event.update(remote=name, rts=event["ts"], ts=local, pid=0)
    return event


class Follower:
    def __init__(self, name: str, host: str, stopping: threading.Event, log):
        self.name, self.host, self.stopping, self.log = name, host, stopping, log
        self.proc = None

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        if self.proc:
            try:
                self.proc.kill()
            except OSError:
                pass

    def run(self):
        seen, wait, connected = None, FIRST_RETRY, None
        while not self.stopping.is_set():
            began, ok = time.time(), connected
            try:
                if seen is None:
                    seen = copied(self.name)
                ok = self.follow(seen)
            except (
                Exception
            ) as exc:  # e.g. the local log stayed locked: retry, never give up
                self.stop()
                self.log("remote %s: %r" % (self.name, exc))
            if ok != connected:  # log changes only: an offline host retries all day
                state = "disconnected" if ok else "cannot connect to " + self.host
                self.log("remote %s: %s" % (self.name, state))
                connected = ok
            if time.time() - began > LAST_RETRY:
                wait = FIRST_RETRY  # it was up a while: this is a new outage
            self.stopping.wait(wait)
            wait = min(wait * 2, LAST_RETRY)

    def follow(self, seen: set) -> bool:
        """Copy events until the connection ends. -> whether it connected."""
        args = [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "--",
            self.host,
            FOLLOW,
        ]
        try:
            self.proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError:
            return False
        if self.stopping.is_set():
            self.proc.kill()  # quit() ran while it started, and could not stop it
        with self.proc:
            try:
                offset = time.time() - float(self.proc.stdout.readline())
            except ValueError:
                self.proc.kill()  # not our clock line: never wait on what follows
                return False
            for raw in self.proc.stdout:
                event = to_local(raw.decode("utf-8", "replace"), self.name, offset)
                if event and event["rts"] not in seen:
                    store.append(event)
                    seen.add(event["rts"])
        return True


def follow_all(stopping: threading.Event, log) -> list:
    followers = [Follower(name, host, stopping, log) for name, host in load().items()]
    for follower in followers:
        follower.start()
    return followers
