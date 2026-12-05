import io
import json
import os
import subprocess
import sys
import threading
import time

import pytest

import install
from agentwatch import paths, remote, remote_hook, store, tray, winui


class Stdin(io.StringIO):
    """A hook's stdin: a pipe, not a terminal."""

    def isatty(self):
        return False


@pytest.fixture
def remote_log(tmp_path, monkeypatch):
    """The remote machine's event log, in a temp folder; returns its lines."""
    folder = tmp_path / ".agentwatch"
    monkeypatch.setattr(remote_hook, "FOLDER", str(folder))
    monkeypatch.setattr(remote_hook, "EVENTS", str(folder / "events.jsonl"))

    def lines():
        with open(remote_hook.EVENTS, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    return lines


# ---------- the hook on the remote machine ----------


def test_remote_hook_logs_a_hook_payload(remote_log):
    payload = {
        "session_id": "S1",
        "cwd": "/home/indy/RTOS",
        "hook_event_name": "Notification",
        "message": "Claude needs your permission",
    }
    remote_hook.main(
        ["--tool", "codex", "--event", "PostToolUse"], Stdin(json.dumps(payload))
    )
    [event] = remote_log()
    assert (event["tool"], event["session"], event["event"]) == (
        "codex",
        "S1",
        "PostToolUse",
    )
    assert event["cwd"] == "/home/indy/RTOS"
    assert event["message"] == "Claude needs your permission"
    assert abs(event["ts"] - time.time()) < 5


def test_remote_hook_survives_a_bad_payload(remote_log):
    remote_hook.main(["--tool", "claude", "--event", "Stop"], Stdin("not json"))
    [event] = remote_log()
    assert (event["session"], event["event"]) == ("unknown", "Stop")


def test_job_end_reports_its_exit_code(remote_log):
    remote_hook.main(["--job", "train.py", "--exit", "0"], Stdin(""))
    remote_hook.main(["--job", "train.py", "--exit", "2"], Stdin(""))
    done, failed = remote_log()
    assert (done["tool"], done["event"], done["message"]) == (
        "job",
        "JobDone",
        "train.py finished",
    )
    assert (failed["event"], failed["message"]) == (
        "JobFailed",
        "train.py failed with exit code 2",
    )
    assert done["session"] != failed["session"]


def test_remote_log_is_renamed_when_large(remote_log, monkeypatch):
    """Renamed, not truncated: `tail -F` then reads the new file from its start."""
    monkeypatch.setattr(remote_hook, "MAX_BYTES", 50)
    for _ in range(3):
        remote_hook.main(["--tool", "claude", "--event", "Stop"], Stdin("{}"))
    assert len(remote_log()) == 1
    assert os.path.exists(remote_hook.EVENTS + ".1")


def test_remote_hook_runs_standalone(tmp_path):
    """The remote machine has only this one file, not the agentwatch package."""
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    done = subprocess.run(
        [sys.executable, remote_hook.__file__, "--job", "build"],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
    )
    assert (done.returncode, done.stderr) == (0, b"")
    line = (tmp_path / ".agentwatch" / "events.jsonl").read_text(encoding="utf-8")
    assert json.loads(line)["message"] == "build finished"


# ---------- following it from the tray ----------


class FakeSsh:
    """An `ssh ... tail -F` that prints these lines, then disconnects."""

    def __init__(self, lines):
        self.stdout = io.BytesIO(b"".join(lines))
        self.killed = False

    def kill(self):
        self.killed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def line(rts, sid="R"):
    return (
        json.dumps(
            {"tool": "claude", "session": sid, "event": "Stop", "ts": rts}
        ).encode()
        + b"\n"
    )


def test_to_local_moves_time_to_this_clock():
    event = remote.to_local(line(100.0).decode(), "jetson", 5.0)
    assert (event["remote"], event["rts"], event["ts"], event["pid"]) == (
        "jetson",
        100.0,
        105.0,
        0,
    )
    assert remote.to_local("garbage", "jetson", 0.0) is None
    assert remote.to_local('{"no": "time"}', "jetson", 0.0) is None


def test_to_local_never_dates_an_event_in_the_future():
    """The remote clock jumped ahead after the offset was measured."""
    event = remote.to_local(line(time.time() + 3600).decode(), "jetson", 0.0)
    assert event["ts"] <= time.time()


def test_follow_copies_only_lines_not_yet_copied(events, monkeypatch):
    remote_clock = b"%f\n" % (time.time() - 3)  # the remote clock runs 3s behind
    now = time.time() - 60
    # Out of time order, as when the remote clock steps back: both still count.
    lines = [line(now), line(now + 20), line(now + 10), line(now), b"not json\n"]
    ssh = FakeSsh([remote_clock] + lines)
    monkeypatch.setattr(remote.subprocess, "Popen", lambda *a, **kw: ssh)
    follower = remote.Follower("jetson", "indy@jetson", threading.Event(), print)
    seen = {now}  # copied before the reconnect
    assert follower.follow(seen) is True
    _, copied = store.read_events(0)
    assert [e["rts"] for e in copied] == [now + 20, now + 10]
    assert abs(copied[0]["ts"] - (now + 23)) < 1
    assert remote.copied("jetson") == {now + 20, now + 10}
    assert remote.copied("elsewhere") == set()


def test_follow_reports_a_failed_connection(events, monkeypatch):
    monkeypatch.setattr(remote.subprocess, "Popen", lambda *a, **kw: FakeSsh([]))
    follower = remote.Follower("jetson", "indy@jetson", threading.Event(), print)
    assert follower.follow(set()) is False


def test_follow_never_waits_on_output_that_is_not_its_own(events, monkeypatch):
    """A login banner where the clock should be: kill it, or `tail -F` keeps
    the connection, and the follower, stuck."""
    ssh = FakeSsh([b"Welcome to Ubuntu\n", line(1.0)])
    monkeypatch.setattr(remote.subprocess, "Popen", lambda *a, **kw: ssh)
    follower = remote.Follower("jetson", "indy@jetson", threading.Event(), print)
    assert follower.follow(set()) is False
    assert ssh.killed


# ---------- remote sessions in the tray ----------


def remote_event(events, name, **extra):
    fields = dict(sid="R", remote="jetson", pid=0, cwd="/home/indy/RTOS", transcript="")
    events(name, **dict(fields, **extra))


def test_remote_session_is_labelled_and_cannot_be_ended(events):
    t = tray.Tray()
    remote_event(events, "Stop")
    t.tick()
    [row] = t.view
    assert (row["where"], row["project"], row["state"]) == ("jetson", "RTOS", "idle")
    assert not row["can_end"]


def test_remote_events_leave_the_hooks_check_alone(events):
    sessions = store.Sessions()
    remote_event(events, "Stop")
    sessions.poll()
    assert "claude" not in sessions.last_event


def test_answered_remote_prompt_runs_again(events):
    """No transcript to read for a remote session: PostToolUse clears the wait."""
    sessions = store.Sessions()
    remote_event(events, "PermissionRequest")
    sessions.poll()
    remote_event(events, "PostToolUse")
    sessions.poll()
    sessions.reconcile()
    assert sessions.by_key[("claude", "R")].status == "running"


def test_finished_job_toasts_without_a_session_row(events, monkeypatch):
    t = tray.Tray()
    t.first_poll = False
    shown = []
    monkeypatch.setattr(winui, "toast", lambda title, body: shown.append((title, body)))
    remote_event(
        events,
        "JobFailed",
        tool="job",
        sid="job-1",
        message="train.py failed with exit code 2",
    )
    t.tick()
    assert shown == [
        ("Job failed", "train.py failed with exit code 2 — in RTOS on jetson")
    ]
    assert t.sessions.by_key == {}


# ---------- install.py --remote ----------

THEIRS = {"matcher": "Bash", "hooks": [{"type": "command", "command": "guard"}]}


class Files(dict):
    """A remote machine's files by path; `fails` names commands that fail."""


@pytest.fixture
def jetson(tmp_path, monkeypatch):
    """A remote machine with Claude Code but no Codex, reached by a fake ssh.
    Returns its files, by the path the installer names them."""
    monkeypatch.setattr(paths, "REMOTES", tmp_path / "remotes.json")
    files = Files(
        {
            "~/.claude/settings.json": json.dumps(
                {"hooks": {"PreToolUse": [THEIRS]}}
            ).encode()
        }
    )
    files.fails = set()  # by the command's first word

    def fake_ssh(host, command, data=b""):
        out, code = b"", 0
        if command.split()[0] in files.fails or command == "test -d ~/.codex":
            code = 1
        elif command.startswith("if [ -f "):  # a read
            out = files.get(command.split()[3], b"")
        elif " && mv " in command:  # a write, whole
            files[command.rsplit(" ", 1)[1]] = data
        return subprocess.CompletedProcess(command, code, out, b"")

    monkeypatch.setattr(install, "ssh", fake_ssh)
    return files


def test_install_remote_edits_its_configs_over_ssh(jetson):
    lines = install.install_remote("jetson=indy@jetson", remove=False)
    hooks = json.loads(jetson["~/.claude/settings.json"])["hooks"]
    assert hooks["PreToolUse"][0] == THEIRS
    assert hooks["PreToolUse"][1]["matcher"] == "AskUserQuestion|ExitPlanMode"
    assert hooks["PostToolUse"][0]["hooks"][0]["command"] == (
        'python3 "$HOME/.agentwatch/hook.py" --tool claude --event PostToolUse --source agentwatch || true'
    )
    assert jetson["~/.agentwatch/hook.py"] == install.REMOTE_HOOK.read_bytes()
    assert json.loads(paths.REMOTES.read_text(encoding="utf-8")) == {
        "jetson": "indy@jetson"
    }
    assert "remote jetson codex -> skipped (codex not found)" in lines

    install.install_remote("jetson", remove=True)  # the name alone will do
    assert json.loads(jetson["~/.claude/settings.json"])["hooks"] == {
        "PreToolUse": [THEIRS]
    }
    assert json.loads(paths.REMOTES.read_text(encoding="utf-8")) == {}


def test_install_remote_leaves_a_config_it_cannot_read(jetson):
    """A login script that prints text, or a read that fails: written back,
    it would replace the whole config with only our hooks."""
    before = b'Welcome!\n{"model": "opus"}'
    jetson["~/.claude/settings.json"] = before
    lines = install.install_remote("jetson=indy@jetson", remove=False)
    assert (
        "remote jetson claude -> skipped (could not read ~/.claude/settings.json as JSON)"
        in lines
    )
    assert jetson["~/.claude/settings.json"] == before


def test_install_remote_changes_nothing_without_its_script(jetson):
    """Hooks calling a missing script would exit 2, which blocks Claude."""
    before = dict(jetson)
    jetson.fails.add("cat")  # the copy of hook.py fails
    assert install.install_remote("jetson=indy@jetson", remove=False) == [
        "remote jetson -> failed (could not copy the hook script; nothing changed)"
    ]
    assert dict(jetson) == before
    assert not paths.REMOTES.exists()


def test_install_remote_needs_a_working_key(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "REMOTES", tmp_path / "remotes.json")
    monkeypatch.setattr(
        install,
        "ssh",
        lambda host, command, data=b"": subprocess.CompletedProcess(command, 255),
    )
    assert install.install_remote("jetson=indy@jetson", remove=False) == [
        "remote jetson -> skipped (cannot ssh to indy@jetson without a password)"
    ]
    assert install.install_remote("jetson", remove=False) == [
        "remote -> give it as --remote NAME=USER@HOST"
    ]
    assert not paths.REMOTES.exists()
