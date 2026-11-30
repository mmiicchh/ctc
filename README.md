# CTC: Coding agent Tmux Companion

ctc is a companion for coding agents (Claude Code for now) that run in tmux
panes.

A machine that runs many agent sessions in tmux loses track of them easily.
After a reboot the tmux sessions are gone, and nothing records which pane was
running which conversation, so each one has to be found and resumed by hand.
After the agent's CLI is upgraded, every running session stays on the old
version until it is restarted, and restarting dozens of them one by one, each
resuming the right conversation, is slow and easy to get wrong.

ctc covers two cases:

- It tracks which tmux pane runs which agent conversation, and restores the
  panes after a reboot, each resuming its own conversation.
- It restarts the agent sessions after the CLI is upgraded, each resuming its
  own conversation on the new version. Busy sessions are skipped; run it again
  once they are idle.

## Install

ctc is one file and needs Python 3.9 or later and tmux, on macOS or Linux.
Put it on your PATH:

```
ln -s "$PWD/ctc.py" ~/.local/bin/ctc
```

## Commands

```
ctc                       the snapshot's state first (size, age, an alert when capture is paused or
                          not running), then one row per agent pane
ctc capture [--force]     save the panes to snapshot.json
ctc restore [--force]     rebuild the panes from snapshot.json into an empty tmux; --force empties it first
ctc cycle [--all]         restart idle panes on an old version; --all restarts every idle pane
ctc install               print the crontab line for capture
```

`ctc install` prints the line below for `crontab -e`. With it, cron runs
`ctc capture` every 5 minutes, so the snapshot is never more than 5 minutes
old, and writes the last run's output to `cron.log`.

```
*/5 * * * * PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin $HOME/.local/bin/ctc capture > $HOME/.local/state/ctc/cron.log 2>&1
```

## Claude sessions

Every running Claude Code process keeps `~/.claude/sessions/<pid>.json` with
its conversation id, working directory, tmux pane, status (idle or busy) and
version. ctc pairs these files with `tmux list-panes`; restore and cycle start
each pane with `claude --resume <id>`, and cycle uses `tmux respawn-pane` so
the pane keeps its place and environment. A busy pane is not restarted.

## Snapshot

`snapshot.json` records the tmux server it was taken from (its pid and start
time). When the server differs, after a reboot or a `tmux kill-server`,
capture keeps the old snapshot until `ctc restore` uses it or
`ctc capture --force` starts new tracking. `ctc` shows that state on its first
line.

Restore is all or nothing: it needs an empty tmux, and if it fails or is
interrupted it closes what it built and leaves the snapshot as it was, so it
can be run again.

## Limits

- Only the default tmux server is tracked, not servers started with `tmux -L`.
- Grouped sessions (`tmux new-session -t`) are saved once per session.
- A capture that runs while restored agents are still starting saves those
  panes without their conversations.

## Tests

```
python3 -m unittest
```
