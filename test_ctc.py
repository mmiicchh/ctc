import argparse
import json
import os
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ctc


def session_file(d: Path, pid: int, pane: str, conversation: str, **kw) -> None:
    data = {"pid": pid, "sessionId": conversation, "cwd": "/w/" + conversation, "tmux": f"S:@1.{pane}",
            "status": "idle", "version": "2.1.0", "kind": "interactive", "startedAt": pid * 1000}
    data.update(kw)
    (d / f"{pid}.json").write_text(json.dumps(data))


def agent(conversation, pane="%1", cwd="/w", version="1", started=200, idle=True):
    return ctc.Claude(pid=1, conversation=conversation, cwd=cwd, pane_id=pane,
                      status="idle" if idle else "busy", version=version, started_at=started)


def pane_line(session, window, index, pane_id, cwd="/home", name="zsh", active="0"):
    return ctc.Tmux.SEP.join([pane_id, session, str(window), name, "abcd,80x24,0,0,1", "80", "24", active,
                              str(index), cwd])


def saved(session, window, cwd, active=False, **agent):
    return ctc.SavedPane(session=session, window_index=window, window_name="w", window_layout="L",
                         window_width=80, window_height=24, window_active=active, cwd=cwd, **agent)


def snapshot(*panes):
    return ctc.Snapshot("1:1", list(panes))


def temp_dir(test: unittest.TestCase) -> Path:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return Path(tmp.name)


class FakeTmux(ctc.Tmux):
    """Records every call, answers queries from canned text, numbers new panes as tmux does;
    kill-server leaves no server, and the next new-session starts server 9:900."""
    def __init__(self, panes=(), identity="7:100", sessions="", fail=None, agents=()):
        super().__init__(agents)
        self.calls, self.created, self.fail = [], 0, fail
        self.canned = {"list-panes": "\n".join(panes), "display-message": identity, "list-sessions": sessions}

    def run(self, *args, check=True):
        command = args[0]
        self.calls.append(args)
        if command == self.fail:
            raise ctc.TmuxError(f"tmux {command}: failed")
        if command == "kill-server":
            self.canned.update({"display-message": "", "list-sessions": ""})
        elif command in self.canned:
            return self.canned[command]
        elif command in ("new-session", "new-window", "split-window"):
            self.canned["display-message"] = self.canned["display-message"] or "9:900"
            self.created += 1
            return f"$1 %{self.created}" if command == "new-session" else f"%{self.created}"
        return ""

    def called(self, command):
        return [c for c in self.calls if c[0] == command]

    def options(self, command, flag):
        return [c[c.index(flag) + 1] for c in self.called(command)]


class StateTestCase(unittest.TestCase):
    def setUp(self):
        self.state = temp_dir(self)
        patch = unittest.mock.patch.dict("os.environ", {"XDG_STATE_HOME": str(self.state)})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("TMUX", None)    # the patch puts it back

    def write_snapshot(self, text):
        ctc.Snapshot.path().parent.mkdir(parents=True, exist_ok=True)
        ctc.Snapshot.path().write_text(text)


class ClaudeTests(unittest.TestCase):
    def test_resume_command(self):
        self.assertEqual(ctc.Claude.resume_command("abc"), "claude --resume abc")

    def test_never_stale_without_an_installed_version(self):
        for installed, stale in (("2", True), ("1", False), (None, False)):
            with unittest.mock.patch.object(ctc.Claude, "installed_version", return_value=installed):
                self.assertEqual(agent("c", version="1").stale, stale)


class ClaudeDiscover(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir(self)
        patch = unittest.mock.patch.object(ctc.Claude, "sessions_dir", self.dir)
        patch.start()
        self.addCleanup(patch.stop)

    def discover(self, dead=(), started=None):
        starts = {"side_effect": lambda pids: {p: (started or {}).get(p, p) for p in pids if p not in dead}}
        with unittest.mock.patch.object(ctc, "process_starts", **starts):
            return ctc.Claude.discover()

    def test_live_interactive_processes_in_panes(self):
        session_file(self.dir, 10, "%1", "aaa")
        session_file(self.dir, 11, "%2", "bbb", kind="print")
        session_file(self.dir, 12, "%3", "ccc")
        session_file(self.dir, 14, "%4", "ddd", status="busy")
        found = self.discover(dead=[12])
        self.assertEqual(sorted((a.pid, a.pane_id, a.name, a.conversation, a.cwd, a.idle) for a in found),
                         [(10, "%1", "claude", "aaa", "/w/aaa", True), (14, "%4", "claude", "ddd", "/w/ddd", False)])
        self.assertEqual({a.started_at for a in found}, {10, 14})

    def test_process_outside_tmux_is_ignored(self):
        session_file(self.dir, 30, "%9", "x", tmux=None)
        self.assertEqual(self.discover(), [])

    def test_a_reused_pid_is_not_the_agent(self):
        session_file(self.dir, 40, "%1", "old")
        session_file(self.dir, 41, "%2", "live")
        found = self.discover(started={40: 9000})      # pid 40 now belongs to a process started later
        self.assertEqual([a.conversation for a in found], ["live"])

    def test_odd_files_are_skipped(self):
        session_file(self.dir, 50, "%1", "good")
        session_file(self.dir, 51, "%2", "bad", startedAt=None)
        session_file(self.dir, 52, "no-pane-id", "bad")
        (self.dir / "53.json").write_text("{half")
        (self.dir / "54.json").write_text("[1]")
        self.assertEqual([a.conversation for a in self.discover()], ["good"])


class Panes(unittest.TestCase):
    LINES = [pane_line("A", 1, 1, "%1"), pane_line("A", 10, 1, "%3", active="1"), pane_line("B", 2, 1, "%5")]

    def test_parses_tmux_order(self):
        panes = FakeTmux(self.LINES).panes()
        self.assertEqual([(p.id, p.where, p.window_width, p.window_active, p.cwd) for p in panes],
                         [("%1", "A:1.1", 80, False, "/home"), ("%3", "A:10.1", 80, True, "/home"),
                          ("%5", "B:2.1", 80, False, "/home")])
        self.assertTrue(all(p.agent is None for p in panes))

    def test_later_start_wins_a_pane_and_unknown_panes_are_dropped(self):
        agents = [agent("new", "%5", started=300), agent("old", "%5", started=200), agent("first", "%1"),
                  agent("gone", "%7")]
        tmux = FakeTmux(self.LINES, agents=agents)
        self.assertEqual([(p.where, p.agent and p.agent.conversation) for p in tmux.panes()],
                         [("A:1.1", "first"), ("A:10.1", None), ("B:2.1", "new")])
        self.assertEqual([(p.where, a.conversation) for p, a in tmux.agent_panes()],
                         [("A:1.1", "first"), ("B:2.1", "new")])

    def test_identity(self):
        self.assertEqual(FakeTmux(identity="7:100\n").identity(), "7:100")
        self.assertIsNone(FakeTmux(identity="").identity())


class SnapshotTests(StateTestCase):
    def take(self):
        lines = [pane_line("A", 1, 1, "%1", cwd="/somewhere/else", name="claude", active="1"),
                 pane_line("A", 2, 1, "%2"), pane_line("A", 2, 2, "%3"), pane_line("B", 1, 1, "%4")]
        return ctc.Snapshot.take(FakeTmux(lines, "5:6", agents=[agent("c1", "%1", cwd="/proj")]))

    def test_panes_are_flat_and_agent_panes_keep_their_conversation(self):
        snap = self.take()
        self.assertEqual([(p.session, p.window_index) for p in snap.panes], [("A", 1), ("A", 2), ("A", 2), ("B", 1)])
        self.assertEqual(snap.panes[0], ctc.SavedPane(
            session="A", window_index=1, window_name="claude", window_layout="abcd,80x24,0,0,1", window_width=80,
            window_height=24, window_active=True, cwd="/proj", agent="claude", conversation="c1"))   # the agent's cwd
        self.assertEqual((snap.panes[2].cwd, snap.panes[2].agent), ("/home", None))
        self.assertEqual((snap.server, snap.summary()), ("5:6", "2 sessions, 4 panes, 1 with agents"))

    def test_saves_and_loads(self):
        self.assertEqual(ctc.Snapshot.path(), self.state / "ctc" / "snapshot.json")
        self.assertIsNone(ctc.Snapshot.load())
        snap = self.take()
        snap.save()
        back = ctc.Snapshot.load()
        self.assertEqual((back.server, back.panes), (snap.server, snap.panes))

    def test_a_file_that_is_not_a_snapshot_is_an_error(self):
        for text in ("{half", "{}", json.dumps({"server": "1:1", "panes": [{"session": "A"}]})):
            self.write_snapshot(text)
            with self.assertRaises(ValueError):
                ctc.Snapshot.load()

    def test_resume_command_needs_a_known_agent(self):
        self.assertEqual(saved("A", 1, "/1", agent="claude", conversation="c1").resume_command, "claude --resume c1")
        self.assertIsNone(saved("A", 1, "/1", agent="unknown", conversation="c1").resume_command)
        self.assertIsNone(saved("A", 1, "/1").resume_command)

    def test_rebuild_splits_the_last_pane_and_targets_the_session_by_id(self):
        panes = [saved("a.b", 1, "/1", active=True), saved("a.b", 1, "/2"), saved("a.b", 1, "/3"),
                 saved("a.b", 4, "/4")]
        tmux = FakeTmux()
        placed = ctc.Snapshot.rebuild(tmux, "a.b", panes)
        self.assertEqual(tmux.options("split-window", "-t"), ["%1", "%2"])   # each splits the one before
        self.assertEqual(tmux.options("new-window", "-t"), ["$1:4"])          # not "a.b", which tmux renames
        self.assertEqual(tmux.options("move-window", "-t"), ["$1:1"])
        self.assertEqual(placed, list(zip(["%1", "%2", "%3", "%4"], panes)))

    def test_restore_builds_every_session_and_starts_the_agents(self):
        here = saved("B", 1, str(self.state), agent="claude", conversation="c1")
        gone = saved("B", 2, "/gone", agent="claude", conversation="c2")
        tmux = FakeTmux()
        unresumed = snapshot(saved("A", 1, "/0"), here, gone).restore(tmux)
        self.assertEqual(tmux.options("new-session", "-s"), ["A", "B"])
        self.assertEqual([c[1:] for c in tmux.called("send-keys")], [("-t", "%2", "claude --resume c1", "Enter")])
        self.assertEqual(unresumed, [gone])

    def test_restore_that_fails_kills_what_it_built(self):
        tmux = FakeTmux(fail="new-window")
        with self.assertRaises(ctc.TmuxError):
            snapshot(saved("A", 1, "/0"), saved("A", 2, "/1", agent="claude", conversation="c1")).restore(tmux)
        self.assertEqual(len(tmux.called("kill-server")), 1)
        self.assertEqual(tmux.called("send-keys"), [])


class RestoreCommand(StateTestCase):
    def restore(self, tmux, force=False):
        with unittest.mock.patch("builtins.print") as out:
            ctc.cmd_restore(tmux, argparse.Namespace(force=force))
        return [c.args[0] for c in out.call_args_list]

    def test_refuses_a_tmux_that_has_sessions(self):
        snapshot(saved("A", 1, "/0")).save()
        tmux = FakeTmux(sessions="mine\n")
        with self.assertRaises(SystemExit) as refused:
            self.restore(tmux)
        self.assertIn("mine", str(refused.exception))
        self.assertEqual({c[0] for c in tmux.calls}, {"list-sessions"})

    def test_force_empties_tmux_first_and_adopts_the_new_server(self):
        snapshot(saved("A", 1, "/0")).save()
        tmux = FakeTmux(sessions="mine\n")
        self.restore(tmux, force=True)
        done = [c[0] for c in tmux.calls]
        self.assertLess(done.index("kill-server"), done.index("new-session"))
        self.assertEqual(ctc.Snapshot.load().server, "9:900")

    def test_force_refuses_inside_tmux(self):
        snapshot(saved("A", 1, "/0")).save()
        tmux = FakeTmux(sessions="mine\n")
        with unittest.mock.patch.dict("os.environ", {"TMUX": "/tmp/tmux-501/default,1,0"}), \
                self.assertRaises(SystemExit) as refused:
            self.restore(tmux, force=True)
        self.assertIn("outside tmux", str(refused.exception))
        self.assertEqual(tmux.called("kill-server"), [])

    def test_names_the_agents_it_could_not_resume(self):
        snapshot(saved("A", 1, "/gone", agent="claude", conversation="c1")).save()
        lines = self.restore(FakeTmux())
        self.assertEqual(lines, ["restored 1 sessions, 1 panes, 1 with agents",
                                 "ctc: A: /gone is gone; not resumed: claude --resume c1"])

    def test_a_failure_leaves_the_snapshot_unchanged(self):
        snapshot(saved("A", 1, "/0"), saved("A", 2, "/1")).save()
        before = ctc.Snapshot.path().read_text()
        with self.assertRaises(SystemExit) as failed:
            self.restore(FakeTmux(fail="new-window"))
        self.assertIn("nothing was restored", str(failed.exception))
        self.assertEqual(ctc.Snapshot.path().read_text(), before)

    def test_an_interrupt_is_a_failed_restore(self):
        snapshot(saved("A", 1, "/0"), saved("A", 2, "/1")).save()
        tmux = FakeTmux()
        with unittest.mock.patch.object(tmux, "new_window", side_effect=KeyboardInterrupt), \
                self.assertRaises(SystemExit) as failed:
            self.restore(tmux)
        self.assertIn("interrupted\nctc: restore failed; nothing was restored", str(failed.exception))
        self.assertEqual(len(tmux.called("kill-server")), 1)

    def test_a_file_that_is_not_a_snapshot_is_refused(self):
        self.write_snapshot("{half")
        with self.assertRaises(SystemExit) as refused:
            self.restore(FakeTmux())
        self.assertIn("is not a snapshot", str(refused.exception))


class ListCommand(StateTestCase):
    def list(self, tmux):
        with unittest.mock.patch("builtins.print") as out, \
                unittest.mock.patch.object(ctc.Claude, "installed_version", return_value="2"):
            ctc.cmd_list(tmux, argparse.Namespace())
        return out.call_args.args

    def test_snapshot_first_then_rows_and_the_stale_mark(self):
        tmux = FakeTmux([pane_line("A", 1, 1, "%1")], agents=[agent("c1234567890", "%1", cwd="/p1")])
        self.assertEqual(self.list(tmux), (
            "! snapshot: none; ctc capture takes one", "",
            "PANE   AGENT   STATUS  VERSION  CONV      CWD", "A:1.1  claude  idle    1*       c1234567  /p1",
            "* not the installed version; ctc cycle restarts them"))

    def test_alerts_when_capture_is_not_updating_the_snapshot(self):
        snap = snapshot(saved("A", 1, "/0"))
        snap.save()
        summary = "snapshot: 1 sessions, 1 panes, 0 with agents, taken just now"
        self.assertEqual(self.list(FakeTmux(identity="1:1")), (summary, "", "no agent panes"))
        self.assertEqual(self.list(FakeTmux(identity="2:2"))[0],
                         f"! capture is PAUSED, {ctc.PAUSED}\n  {summary}")
        self.assertEqual(self.list(FakeTmux(identity=""))[0],
                         f"! {summary}; no tmux server runs, ctc restore rebuilds it")
        with unittest.mock.patch.object(ctc, "CAPTURE_OVERDUE", timedelta(seconds=-1)):
            self.assertIn("capture is not running", self.list(FakeTmux(identity="1:1"))[0])
        self.write_snapshot("{half")
        self.assertRegex(self.list(FakeTmux())[0], "^! snapshot: .* is not a snapshot")

    def test_alert_is_coloured_only_on_a_terminal(self):
        with unittest.mock.patch("sys.stdout.isatty", return_value=True, create=True), \
                unittest.mock.patch.dict("os.environ") as env:
            env.pop("NO_COLOR", None)
            self.assertEqual(ctc.alert("x"), "\033[1;31m! x\033[0m")
            env["NO_COLOR"] = "1"
            self.assertEqual(ctc.alert("x"), "! x")

    def test_snapshot_age(self):
        now = datetime.now(timezone.utc)
        ages = [ctc.ago(now - timedelta(minutes=m)) for m in (0, 7, 119, 300, 3 * 1440)]
        self.assertEqual(ages, ["just now", "7 min ago", "119 min ago", "5 h ago", "3 d ago"])


class CaptureCommand(StateTestCase):
    LINES = [pane_line("A", 1, 1, "%1")]

    def capture(self, tmux, force=False):
        with unittest.mock.patch("builtins.print"), unittest.mock.patch("sys.stderr"):
            ctc.cmd_capture(tmux, argparse.Namespace(force=force))

    def test_waits_for_restore_after_a_server_change(self):
        self.capture(FakeTmux(self.LINES, "7:100"))
        self.capture(FakeTmux(self.LINES, "7:100"))
        with self.assertRaises(SystemExit):
            self.capture(FakeTmux(self.LINES, "7:200"))                     # pid reused after a reboot
        self.assertEqual(ctc.Snapshot.load().server, "7:100")
        self.capture(FakeTmux(self.LINES, "7:200"), force=True)
        self.assertEqual(ctc.Snapshot.load().server, "7:200")

    def test_no_server_captures_nothing(self):
        self.capture(FakeTmux(identity=""))
        self.capture(FakeTmux())                  # the server stopped between the two reads
        self.assertIsNone(ctc.Snapshot.load())

    def test_replaces_a_file_that_is_not_a_snapshot(self):
        self.write_snapshot("{half")
        self.capture(FakeTmux(self.LINES))
        self.assertEqual(len(ctc.Snapshot.load().panes), 1)


class CycleCommand(unittest.TestCase):
    LINES = [pane_line("A", 1, 1, "%1"), pane_line("A", 2, 1, "%2"), pane_line("B", 1, 1, "%3")]
    AGENTS = [agent("c1", "%1", cwd="/p1"), agent("c2", "%2", idle=False), agent("c3", "%3", cwd="/p3", version="2")]

    def cycle(self, tmux, every=False, installed="2", gone=(), now=None):
        with unittest.mock.patch("builtins.print") as out, unittest.mock.patch("time.sleep"), \
                unittest.mock.patch("os.path.isdir", lambda d: d not in gone), \
                unittest.mock.patch.object(ctc.Claude, "discover", return_value=now or self.AGENTS), \
                unittest.mock.patch.object(ctc.Claude, "installed_version", return_value=installed):
            try:
                ctc.cmd_cycle(tmux, argparse.Namespace(all=every))
            finally:
                self.lines = [c.args[0] for c in out.call_args_list]

    def test_all_restarts_idle_panes_one_at_a_time_and_skips_busy_ones(self):
        tmux = FakeTmux(self.LINES, agents=self.AGENTS)
        self.cycle(tmux, every=True)
        self.assertEqual(self.lines[-1], "2 restarted, 1 busy")
        self.assertEqual([(c[0], c[c.index("-t") + 1]) for c in tmux.calls if c[0] in ("respawn-pane", "send-keys")],
                         [("respawn-pane", "%1"), ("send-keys", "%1"), ("respawn-pane", "%3"), ("send-keys", "%3")])
        self.assertEqual(tmux.called("send-keys")[0][3], "claude --resume c1")
        self.assertEqual(tmux.options("respawn-pane", "-c"), ["/p1", "/p3"])

    def test_restarts_only_old_versions_by_default(self):
        tmux = FakeTmux(self.LINES, agents=self.AGENTS)
        self.cycle(tmux)
        self.assertEqual(tmux.options("respawn-pane", "-t"), ["%1"])

    def test_refuses_when_the_installed_version_is_unknown(self):
        tmux = FakeTmux(self.LINES, agents=self.AGENTS)
        with self.assertRaises(SystemExit):
            self.cycle(tmux, installed=None)
        self.assertEqual(tmux.called("respawn-pane"), [])

    def test_a_pane_that_fails_does_not_stop_the_others(self):
        with self.assertRaises(SystemExit) as failed:
            self.cycle(FakeTmux(self.LINES, fail="send-keys", agents=self.AGENTS), every=True)
        self.assertEqual((failed.exception.code, self.lines[-1]), (1, "0 restarted, 1 busy, 2 failed"))

    def test_a_pane_that_became_busy_is_skipped(self):
        tmux = FakeTmux(self.LINES, agents=self.AGENTS)
        self.cycle(tmux, every=True, now=[agent("c1", "%1", idle=False), self.AGENTS[2]])
        self.assertEqual(tmux.options("respawn-pane", "-t"), ["%3"])
        self.assertEqual(self.lines[-1], "1 restarted, 2 busy")

    def test_a_pane_whose_directory_is_gone_keeps_its_agent(self):
        tmux = FakeTmux(self.LINES, agents=self.AGENTS)
        with self.assertRaises(SystemExit):
            self.cycle(tmux, every=True, gone=["/p1"])
        self.assertEqual(tmux.options("respawn-pane", "-t"), ["%3"])
        self.assertIn("failed A:1.1: /p1 is gone", self.lines)


class Install(StateTestCase):
    def test_crontab_line_puts_tool_dirs_on_path_and_carries_the_state_dir(self):
        line = ctc.crontab_line(Path("/x/bin/ctc"), ["/opt/homebrew/bin/tmux", "/opt/homebrew/bin/claude"])
        self.assertEqual(line, f"*/5 * * * * PATH=/opt/homebrew/bin:/usr/bin:/bin XDG_STATE_HOME={self.state} "
                               f"/x/bin/ctc capture > {self.state}/ctc/cron.log 2>&1")

    def test_crontab_line_uses_home_and_the_default_state_dir(self):
        with unittest.mock.patch.dict("os.environ") as env:
            del env["XDG_STATE_HOME"]
            line = ctc.crontab_line(Path.home() / ".local/bin/ctc", ["/usr/bin/claude"])
        self.assertEqual(line, "*/5 * * * * PATH=/usr/bin:/bin $HOME/.local/bin/ctc capture "
                               "> $HOME/.local/state/ctc/cron.log 2>&1")


if __name__ == "__main__":
    unittest.main()
