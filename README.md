# agentwatch

A Windows tray indicator for Claude Code, Codex, and Antigravity sessions.

- The tray icon shows at a glance whether an agent is working, needs you, or
  has just finished.
- You get one Windows toast when an agent's whole job is done, including its
  subagents and background tasks.
- Clicking the icon opens a panel listing your sessions (with a button to end
  idle ones) and showing usage limits, token totals, a 7-day chart, and hook
  health.

It uses no model tokens and sends nothing anywhere: everything comes from hook
events and the transcript files the CLIs already write.

## Install

Requires Windows, Python 3.11+, and `pystray`:

```
pip install pystray
python install.py
```

`install.py` adds agentwatch's hooks to Claude Code, Codex, and (if installed)
Antigravity, backing up each config file first and leaving your other hooks
alone. Then:

1. Restart Claude Code, Codex, and Antigravity, so they load the hooks.
2. For Codex only: run `codex` in a terminal, type `/hooks`, and trust the
   agentwatch hooks. Codex skips untrusted hooks silently.

The tray starts by itself on your next agent turn. To start it by hand:
`python -m agentwatch.tray`.

Codex on Windows runs hooks through PowerShell, which cannot run them if the
path to Python or to this folder has a space in it. Keep both in paths
without spaces.

## WSL

Claude Code and Codex running inside WSL 2 show up in the same tray.
`install.py`, run on Windows as above, also adds hooks in each WSL distro
that has a `~/.claude` or `~/.codex` folder. Those hooks run your Windows
Python through WSL interop, so nothing needs installing inside WSL. If you
install a CLI in WSL later, run `python install.py` again.

For WSL sessions, the tray can't find or flash the terminal window, so you
get a toast even while you're looking at the session. Token totals and usage
limits count Windows sessions only.

## Remote machines over SSH

Claude Code and Codex on a Linux machine you reach over SSH can show up in
the same tray too, and so can the end of a long job there. Your SSH key must
already log you in without a password, and the machine needs Python 3:

```
python install.py --remote jetson=indy@jetson
```

The name (`jetson`) labels the machine in the panel and in toasts. The host
is anything `ssh` accepts, including an alias from `~/.ssh/config`. This
copies a small hook script to `~/.agentwatch/hook.py` there, adds hooks to
its `~/.claude` and `~/.codex` configs (after a backup), and adds the
machine to the ones the tray follows. Then quit the tray from its panel, so
it picks the machine up when it next starts. For Codex there, trust the
hooks with `/hooks` as above.

The hooks only append to `~/.agentwatch/events.jsonl` on that machine. The
tray follows the file with one `ssh <host> tail -F` per machine, so nothing
has to reach back into Windows. Events written while the tray was away are
picked up when it reconnects, as long as there were no more than about a
thousand of them: the file there is kept small.

To get a toast when a job there ends, for example one left running with
`nohup` or in `tmux`, end it with the hook script:

```
python train.py; python3 ~/.agentwatch/hook.py --job train.py --exit $?
```

Remote sessions have no End button and no window to flash, and their tokens
and limits aren't counted. A session you interrupt with Esc shows as
running until its next prompt, and one where you decline a permission
prompt still shows as needing you until then. One whose terminal is killed
stays listed for up to 12 hours.

To remove the hooks from a machine: `python install.py --remote jetson --uninstall`.

## Uninstall

```
python install.py --uninstall
```

Then quit the tray from its panel.
