#!/usr/bin/env python3
"""ctc, the Coding agent Tmux Companion: track, restore and restart agent sessions in tmux panes."""
from __future__ import annotations

import argparse
import calendar
import json
import os
import shutil
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from itertools import chain, groupby
from pathlib import Path
from typing import ClassVar, Optional, Sequence

CAPTURE_OVERDUE = timedelta(minutes=15)     # cron captures every 5 minutes
START_GAP = 1.0     # seconds between agent starts, so they do not all load their transcripts at once
PAUSED = "the snapshot is from another tmux server: ctc restore uses it, ctc capture --force starts new tracking"

# --- helpers ------------------------------------------------------------------------------


def process_starts(pids: list[int]) -> dict[int, int]:
    """When each pid that is still alive started, in epoch seconds, from one ps call."""
    if not pids:
        return {}
    ps = subprocess.run(["ps", "-o", "pid=,lstart=", "-p", ",".join(map(str, pids))],
                        capture_output=True, text=True, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    starts = {}
    for line in ps.stdout.splitlines():
        pid, *stamp = line.split()
        starts[int(pid)] = calendar.timegm(time.strptime(" ".join(stamp), "%a %b %d %H:%M:%S %Y"))
    return starts


@cache
def command_output(*command: str) -> str:
    """Empty when the command cannot run or fails; asked once per run."""
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout if r.returncode == 0 else ""


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "ctc"


def home_relative(path: str) -> str:
    home = str(Path.home())
    return path.replace(home, "$HOME", 1) if path.startswith(home + "/") else path


def ago(then: datetime) -> str:
    minutes = int((datetime.now(timezone.utc) - then).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 120:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago" if minutes < 48 * 60 else f"{minutes // 1440} d ago"


def alert(line: str) -> str:
    """Marked with '!', and bold red on a terminal."""
    line = "! " + line
    return f"\033[1;31m{line}\033[0m" if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else line


def crontab_line(ctc: Path, tools: list[str]) -> str:
    """cron runs with PATH=/usr/bin:/bin and without XDG_STATE_HOME, so the line sets both."""
    env = "PATH=" + ":".join(dict.fromkeys([os.path.dirname(t) for t in tools] + ["/usr/bin", "/bin"]))
    if os.environ.get("XDG_STATE_HOME"):
        env += " XDG_STATE_HOME=" + home_relative(os.environ["XDG_STATE_HOME"])
    log = home_relative(str(state_dir() / "cron.log"))
    return f"*/5 * * * * {env} {home_relative(str(ctc))} capture > {log} 2>&1"


# --- agents -------------------------------------------------------------------------------


@dataclass
class Agent(ABC):
    """One running process of a coding agent in a tmux pane; each kind of agent is a subclass."""
    name: ClassVar[str]
    executable: ClassVar[str]

    pid: int
    conversation: str
    cwd: str
    pane_id: str
    status: str
    version: str
    started_at: int

    @classmethod
    @abstractmethod
    def discover(cls) -> list[Agent]: ...

    @classmethod
    @abstractmethod
    def resume_command(cls, conversation: str) -> str: ...

    @classmethod
    @abstractmethod
    def installed_version(cls) -> Optional[str]: ...

    @property
    def idle(self) -> bool:
        return self.status == "idle"

    def still_idle(self) -> bool:
        """Asked again just before a restart, because the status read at the start grows old."""
        return any(a.idle and (a.pid, a.conversation) == (self.pid, self.conversation) for a in self.discover())

    @property
    def stale(self) -> bool:
        """Never when the installed version is unknown."""
        installed = self.installed_version()
        return installed is not None and installed != self.version


class Claude(Agent):
    """Claude Code, found through the ~/.claude/sessions/<pid>.json file each process keeps."""
    name = "claude"
    executable = "claude"
    sessions_dir: ClassVar[Path] = Path.home() / ".claude" / "sessions"

    @classmethod
    def discover(cls) -> list[Agent]:
        """A session file can outlive its process and its pid can be reused, so the live
        process must have started before the session did."""
        sessions = [a for a in map(cls.read, cls.sessions_dir.glob("*.json")) if a]
        started = process_starts([a.pid for a in sessions])
        return [a for a in sessions if a.pid in started and started[a.pid] <= a.started_at + 5]

    @classmethod
    def read(cls, session_file: Path) -> Optional[Claude]:
        """None for a file that is not an interactive session in a tmux pane."""
        try:
            d = json.loads(session_file.read_text())
            if d.get("kind", "interactive") != "interactive" or not d["tmux"] or not d["sessionId"]:
                return None
            return cls(pid=int(d["pid"]), conversation=str(d["sessionId"]), cwd=str(d["cwd"]),
                       pane_id=d["tmux"][d["tmux"].rindex("%"):], status=str(d.get("status", "?")),
                       version=str(d.get("version", "?")), started_at=int(d["startedAt"]) // 1000)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    @classmethod
    def resume_command(cls, conversation: str) -> str:
        return f"{cls.executable} --resume {conversation}"

    @classmethod
    def installed_version(cls) -> Optional[str]:
        """`claude --version` prints `2.1.311 (Claude Code)`."""
        words = command_output(cls.executable, "--version").split()
        return words[0] if words and words[0][0].isdigit() else None


AGENTS: dict[str, type[Agent]] = {kind.name: kind for kind in (Claude,)}


# --- tmux ---------------------------------------------------------------------------------


@dataclass
class Pane:
    id: str
    session: str
    window_index: int
    window_name: str
    window_layout: str
    window_width: int
    window_height: int
    window_active: bool
    pane_index: int
    cwd: str
    agent: Optional[Agent] = None

    @property
    def where(self) -> str:
        return f"{self.session}:{self.window_index}.{self.pane_index}"


class TmuxError(Exception):
    pass


class Tmux:
    """The default tmux server, and the agents that run in its panes."""
    SEP = "\x1f"
    FIELDS = ["pane_id", "session_name", "window_index", "window_name", "window_layout", "window_width",
              "window_height", "window_active", "pane_index", "pane_current_path"]

    def __init__(self, agents: Sequence[Agent] = ()):
        self.agents = agents

    def run(self, *args: str, check: bool = True) -> str:
        # -u: without a UTF-8 locale, as under cron, tmux replaces SEP in its output.
        try:
            r = subprocess.run(["tmux", "-u", *args], capture_output=True, text=True)
        except FileNotFoundError:
            raise TmuxError("tmux is not on PATH") from None
        if check and r.returncode != 0:
            raise TmuxError(f"tmux {args[0]}: {r.stderr.strip()}")
        return r.stdout if r.returncode == 0 else ""

    @staticmethod
    def inside() -> bool:
        return bool(os.environ.get("TMUX"))

    def identity(self) -> Optional[str]:
        """None when no server runs; the start time tells a reused pid apart after a reboot."""
        return self.run("display-message", "-p", "#{pid}:#{start_time}", check=False).strip() or None

    def panes(self) -> list[Pane]:
        """Every pane in tmux order, with its agent; the later start wins a pane."""
        out = self.run("list-panes", "-a", "-F", self.SEP.join("#{%s}" % f for f in self.FIELDS), check=False)
        panes = [self.parse_pane(line) for line in out.splitlines() if line]
        by_id = {p.id: p for p in panes}
        for a in sorted(self.agents, key=lambda a: a.started_at):
            if a.pane_id in by_id:
                by_id[a.pane_id].agent = a
        return panes

    def agent_panes(self) -> list[tuple[Pane, Agent]]:
        return [(p, p.agent) for p in self.panes() if p.agent]

    @classmethod
    def parse_pane(cls, line: str) -> Pane:
        f = line.split(cls.SEP)
        return Pane(id=f[0], session=f[1], window_index=int(f[2]), window_name=f[3], window_layout=f[4],
                    window_width=int(f[5]), window_height=int(f[6]), window_active=f[7] == "1",
                    pane_index=int(f[8]), cwd=f[9])

    def sessions(self) -> list[str]:
        return self.run("list-sessions", "-F", "#{session_name}", check=False).splitlines()

    def kill_server(self) -> None:
        """Waits for the server to be gone, so the next command starts a new one."""
        self.run("kill-server", check=False)
        for _ in range(100):
            if self.identity() is None:
                return
            time.sleep(0.1)
        raise TmuxError("tmux kill-server: the server is still running")

    def default_shell(self) -> str:
        shell = self.run("show-options", "-gv", "default-shell", check=False).strip()
        return shell or os.environ.get("SHELL", "/bin/sh")

    def new_session(self, name: str, window: str, cwd: str, width: int, height: int) -> tuple[str, str]:
        """Returns (session id, pane id); a name with '.' or ':' is not a safe target, the id is."""
        out = self.run("new-session", "-d", "-s", name, "-n", window, "-c", cwd,
                       "-x", str(width), "-y", str(height), "-P", "-F", "#{session_id} #{pane_id}").split()
        if len(out) != 2:
            raise TmuxError(f"tmux new-session: no session came back for {name}")
        return out[0], out[1]

    def new_window(self, session_id: str, index: int, window: str, cwd: str) -> str:
        return self.run("new-window", "-d", "-t", f"{session_id}:{index}", "-n", window, "-c", cwd,
                        "-P", "-F", "#{pane_id}").strip()

    def move_window(self, pane_id: str, session_id: str, index: int) -> None:
        """Fails harmlessly when the window already has that index."""
        self.run("move-window", "-s", pane_id, "-t", f"{session_id}:{index}", check=False)

    def split(self, pane_id: str, cwd: str) -> str:
        return self.run("split-window", "-d", "-t", pane_id, "-c", cwd, "-P", "-F", "#{pane_id}").strip()

    def select_layout(self, pane_id: str, layout: str) -> None:
        self.run("select-layout", "-t", pane_id, layout, check=False)

    def select_window(self, pane_id: str) -> None:
        self.run("select-window", "-t", pane_id, check=False)

    def send(self, pane_id: str, command: str) -> None:
        self.run("send-keys", "-t", pane_id, command, "Enter")

    def respawn(self, pane_id: str, cwd: str, shell: str) -> None:
        """A fresh login shell in the same pane, which keeps its place and its session's environment."""
        if not os.path.isdir(cwd):
            raise TmuxError(f"{cwd} is gone")
        self.run("respawn-pane", "-k", "-t", pane_id, "-c", cwd, shell, "-l")


# --- snapshot -----------------------------------------------------------------------------


@dataclass
class SavedPane:
    session: str
    window_index: int
    window_name: str
    window_layout: str
    window_width: int
    window_height: int
    window_active: bool
    cwd: str
    agent: Optional[str] = None
    conversation: Optional[str] = None

    @classmethod
    def of(cls, p: Pane) -> SavedPane:
        """An agent resumes from the directory it started in, which the pane may have left."""
        saved = cls(session=p.session, window_index=p.window_index, window_name=p.window_name,
                    window_layout=p.window_layout, window_width=p.window_width, window_height=p.window_height,
                    window_active=p.window_active, cwd=p.cwd)
        if p.agent:
            saved.cwd, saved.agent, saved.conversation = p.agent.cwd, p.agent.name, p.agent.conversation
        return saved

    @property
    def resume_command(self) -> Optional[str]:
        kind = AGENTS.get(self.agent or "")
        return kind.resume_command(self.conversation) if kind and self.conversation else None


class Snapshot:
    """snapshot.json: the tmux server it was taken from and that server's panes, in tmux order."""

    def __init__(self, server: str, panes: list[SavedPane], taken: Optional[datetime] = None):
        self.server = server
        self.panes = panes
        self.taken = taken or datetime.now(timezone.utc)

    @staticmethod
    def path() -> Path:
        return state_dir() / "snapshot.json"

    @classmethod
    def take(cls, tmux: Tmux) -> Optional[Snapshot]:
        """None when no tmux server runs, or it stops while being read."""
        server = tmux.identity()
        panes = [SavedPane.of(p) for p in tmux.panes()]
        return cls(server, panes) if server and panes else None

    @classmethod
    def load(cls) -> Optional[Snapshot]:
        """None when there is no file; ValueError when the file is not a snapshot."""
        try:
            d = json.loads(cls.path().read_text())
            return cls(d["server"], [SavedPane(**pane) for pane in d["panes"]], datetime.fromisoformat(d["taken"]))
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError):
            raise ValueError(f"{cls.path()} is not a snapshot") from None

    def save(self) -> None:
        path = self.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.taken = datetime.now(timezone.utc)
        content = {"server": self.server, "taken": self.taken.isoformat(timespec="seconds"),
                   "panes": [asdict(p) for p in self.panes]}
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(content, indent=1) + "\n")
        os.replace(tmp, path)

    def summary(self) -> str:
        sessions = len({p.session for p in self.panes})
        agents = sum(p.agent is not None for p in self.panes)
        return f"{sessions} sessions, {len(self.panes)} panes, {agents} with agents"

    def restore(self, tmux: Tmux) -> list[SavedPane]:
        """All or nothing into an empty tmux: a failure kills what was built. The snapshot then
        belongs to the new server. Returns the agent panes left unresumed because their directory is gone."""
        if tmux.sessions():
            raise TmuxError("tmux already has sessions")
        try:
            placed: list[tuple[str, SavedPane]] = []
            for name, in_session in groupby(self.panes, key=lambda p: p.session):
                placed += self.rebuild(tmux, name, list(in_session))
            unresumed, started = [], 0
            for pane_id, p in placed:
                command = p.resume_command
                if not command:
                    continue
                if not os.path.isdir(p.cwd):
                    unresumed.append(p)
                    continue
                if started:
                    time.sleep(START_GAP)
                tmux.send(pane_id, command)
                started += 1
            server = tmux.identity()
            if server is None:
                raise TmuxError("tmux: the server stopped during the restore")
            self.server = server
            return unresumed
        except BaseException:
            tmux.kill_server()
            raise

    @staticmethod
    def rebuild(tmux: Tmux, name: str, panes: list[SavedPane]) -> list[tuple[str, SavedPane]]:
        """Makes one session; returns each saved pane with the id of the pane made for it."""
        placed: list[tuple[str, SavedPane]] = []
        session_id, active = "", None
        for _, in_window in groupby(panes, key=lambda p: p.window_index):
            window = list(in_window)
            first = window[0]
            if not session_id:
                session_id, first_id = tmux.new_session(name, first.window_name, first.cwd,
                                                        first.window_width, first.window_height)
                tmux.move_window(first_id, session_id, first.window_index)
            else:
                first_id = tmux.new_window(session_id, first.window_index, first.window_name, first.cwd)
            # Splitting the last pane keeps the order, tiling makes room for the next split,
            # and the saved layout then places every pane, however deep the splits were nested.
            ids = [first_id]
            for p in window[1:]:
                ids.append(tmux.split(ids[-1], p.cwd))
                tmux.select_layout(first_id, "tiled")
            tmux.select_layout(first_id, first.window_layout)
            placed += zip(ids, window)
            if first.window_active:
                active = first_id
        if active:
            tmux.select_window(active)
        return placed


# --- commands -----------------------------------------------------------------------------


def snapshot_line(tmux: Tmux) -> str:
    """What the snapshot holds, as an alert when capture is not keeping it up to date."""
    try:
        snap = Snapshot.load()
    except ValueError as e:
        return alert(f"snapshot: {e}; ctc capture replaces it")
    if snap is None:
        return alert("snapshot: none; ctc capture takes one")
    line = f"snapshot: {snap.summary()}, taken {ago(snap.taken)}"
    server = tmux.identity()
    if server is None:
        return alert(f"{line}; no tmux server runs, ctc restore rebuilds it")
    if server != snap.server:
        return alert(f"capture is PAUSED, {PAUSED}\n  {line}")
    if datetime.now(timezone.utc) - snap.taken > CAPTURE_OVERDUE:
        return alert(f"{line}; capture is not running, ctc install prints its crontab line")
    return line


def agent_table(panes: list[tuple[Pane, Agent]]) -> list[str]:
    if not panes:
        return ["no agent panes"]
    rows = [("PANE", "AGENT", "STATUS", "VERSION", "CONV", "CWD")]
    for p, a in panes:
        mark = "?" if a.installed_version() is None else "*" if a.stale else ""
        rows.append((p.where, a.name, a.status, a.version + mark, a.conversation[:8], a.cwd))
    widths = [max(map(len, column)) for column in zip(*rows)]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]
    if any(a.stale for _, a in panes):
        lines.append("* not the installed version; ctc cycle restarts them")
    if any(a.installed_version() is None for _, a in panes):
        lines.append("? the installed version is unknown")
    return lines


def cmd_list(tmux: Tmux, _args: argparse.Namespace) -> None:
    print(snapshot_line(tmux), "", *agent_table(tmux.agent_panes()), sep="\n")


def cmd_capture(tmux: Tmux, args: argparse.Namespace) -> None:
    snap = Snapshot.take(tmux)
    if snap is None:
        print("ctc: no tmux server; nothing captured")
        return
    try:
        old = Snapshot.load()
    except ValueError as e:
        print(f"ctc: {e}; replacing it", file=sys.stderr)
        old = None
    if old and old.server != snap.server and not args.force:
        raise SystemExit(f"ctc: nothing captured, {PAUSED}")
    snap.save()
    print(f"captured {snap.summary()}")


def cmd_restore(tmux: Tmux, args: argparse.Namespace) -> None:
    try:
        snap = Snapshot.load()
    except ValueError as e:
        raise SystemExit(f"ctc: {e}") from None
    if snap is None:
        raise SystemExit(f"ctc: no snapshot at {Snapshot.path()}")
    existing = tmux.sessions()
    if existing:
        if not args.force:
            raise SystemExit(f"ctc: tmux already has sessions ({', '.join(existing)}); restore needs an empty tmux.\n"
                             "  ctc restore --force   to close them and restore the snapshot\n"
                             "  ctc capture --force   to drop the snapshot and track what runs now")
        if tmux.inside():
            raise SystemExit("ctc: restore --force closes every tmux session, this one included; "
                             "run it from a terminal outside tmux")
        tmux.kill_server()
    try:
        unresumed = snap.restore(tmux)
    except (TmuxError, KeyboardInterrupt) as e:
        raise SystemExit(f"ctc: {str(e) or 'interrupted'}\n"
                         "ctc: restore failed; nothing was restored and the snapshot is unchanged") from None
    snap.save()
    print(f"restored {snap.summary()}")
    for p in unresumed:
        print(f"ctc: {p.session}: {p.cwd} is gone; not resumed: {p.resume_command}", file=sys.stderr)


def cmd_cycle(tmux: Tmux, args: argparse.Namespace) -> None:
    panes = tmux.agent_panes()
    if not args.all:
        if any(a.installed_version() is None for _, a in panes):
            raise SystemExit("ctc: cannot tell which panes are stale: the installed version is unknown; "
                             "ctc cycle --all restarts every idle pane")
        panes = [(p, a) for p, a in panes if a.stale]
    busy = [(p, a) for p, a in panes if not a.idle]
    idle = [(p, a) for p, a in panes if a.idle]
    for p, a in busy:
        print(f"skip {p.where} ({a.status})")
    shell = tmux.default_shell()
    restarted = late = 0
    for p, a in idle:
        if restarted:
            time.sleep(START_GAP)
        if not a.still_idle():
            print(f"skip {p.where} (no longer idle)")
            late += 1
            continue
        try:
            tmux.respawn(p.id, a.cwd, shell)
            tmux.send(p.id, a.resume_command(a.conversation))
        except TmuxError as e:
            print(f"failed {p.where}: {e}")
            continue
        print(f"restarted {p.where}")
        restarted += 1
    failed = len(idle) - restarted - late
    print(f"{restarted} restarted, {len(busy) + late} busy" + (f", {failed} failed" if failed else ""))
    if failed:
        raise SystemExit(1)


def cmd_install(_tmux: Tmux, _args: argparse.Namespace) -> None:
    tools = [shutil.which(n) for n in ("tmux", *(kind.executable for kind in AGENTS.values()))]
    state_dir().mkdir(parents=True, exist_ok=True)  # cron's log redirect needs it before ctc first runs
    print(crontab_line(Path(sys.argv[0]).absolute(), [t for t in tools if t]))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="ctc", description="Coding agent Tmux Companion")
    parser.set_defaults(run=cmd_list)
    commands = parser.add_subparsers()
    capture = commands.add_parser("capture", help="save the panes to snapshot.json")
    capture.add_argument("--force", action="store_true", help="start new tracking after a tmux server change")
    capture.set_defaults(run=cmd_capture)
    restore = commands.add_parser("restore", help="rebuild the panes from snapshot.json into an empty tmux")
    restore.add_argument("--force", action="store_true", help="close the tmux sessions that exist first")
    restore.set_defaults(run=cmd_restore)
    cycle = commands.add_parser("cycle", help="restart idle agent panes that are not on the installed version")
    cycle.add_argument("--all", action="store_true", help="restart every idle agent pane, whatever its version")
    cycle.set_defaults(run=cmd_cycle)
    commands.add_parser("install", help="print the crontab line for capture").set_defaults(run=cmd_install)
    args = parser.parse_args(argv)

    tmux = Tmux(list(chain.from_iterable(kind.discover() for kind in AGENTS.values())))
    try:
        args.run(tmux, args)
    except TmuxError as e:
        print(f"ctc: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("ctc: interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
