import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_switchr_homes import sandbox, switchr

SESSION = "d3df825d-4f08-4fb0-8215-b2be4da1fdd5"
SCRIPT = str(Path(switchr.__file__).resolve())


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def terminal(pid, name="claude", argv=None, state="idle", life="live"):
    fg = None if pid is None else {"pid": pid, "name": name, "argv": argv or [name], "cwd": "/w"}
    return {"address": "t1", "state": life, "foreground": fg,
            "status": {"app": "claude-code", "state": state}}


# Claude Code 2.1.340's answer to /exit while it has work in the background,
# copied from a live screen (2026-12-09, a throwaway session with one
# session-only scheduled task).
BACKGROUND_DIALOG = """\
  Background work is running
  The following will stop when you exit:
  scheduled task · every day at 5:07 AM · say hi
  agent · Reviewing the funnels page
  ❯ 1. Exit and stop tasks
    2. Move to background and exit
    3. Stay
  Enter to confirm · Esc to cancel
"""


# What Claude Code 2.1.340 asks when it resumes a conversation started on
# another account, and the confirmation after its third choice; copied from
# live screens on 2026-12-09.
def owner_question(cursor):
    choices = ["Exit Claude Code", "Change login", "Copy to claude@tasteray.com (TasteRay) and continue"]
    return ("  This session belongs to another account\n  Started as    another account\n"
            "  Logged in as  claude@tasteray.com (TasteRay)\n"
            + "".join(f"  {'❯' if i == cursor else ' '} {c}\n" for i, c in enumerate(choices))
            + "  Enter to confirm · Esc to exit\n")


def copy_question(cursor):
    choices = ["Continue", "Go Back"]
    return ("  Copy this session to claude@tasteray.com (TasteRay)?\n  Continuing this conversation "
            "in a new account shares its history, including the files that Claude read, with that "
            "account. Its organization's admins may be able to read it.\n"
            + "".join(f"  {'❯' if i == cursor else ' '} {c}\n" for i, c in enumerate(choices))
            + "  Enter to confirm · Esc to cancel\n")


class FakeHc:
    """Scripted `hc`: `gets` and `screens` are consumed one per `get` / `read`;
    the last one repeats."""

    def __init__(self, gets, screens=("",)):
        self.gets = list(gets)
        self.screens = list(screens)
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[0] == "get":
            return self.gets.pop(0) if len(self.gets) > 1 else self.gets[0]
        if args[0] == "read":
            text = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
            return {"complete": True, "how": "screen", "text": text}
        if args[0] in ("send", "keys"):
            return {"started": True}
        raise AssertionError(args)

    def sends(self):
        return [c for c in self.calls if c[0] in ("send", "keys")]


class ResumeArgvTests(unittest.TestCase):
    def test_resume_argv_claude_variants(self):
        cases = {
            ("claude", "--dangerously-skip-permissions", "--resume"):
                ["--dangerously-skip-permissions"],
            ("claude", "-r", "abc", "--model", "x"): ["--model", "x"],
            ("claude", "-c"): [],
            ("/opt/claude/latest/claude", "--resume=abc", "--continue", "--model", "x"):
                ["--model", "x"],
            ("claude", "--resume", "--model", "x"): ["--model", "x"],
        }
        for argv, kept in cases.items():
            self.assertEqual(switchr.resume_argv("claude", list(argv), "S"),
                             [*kept, "--resume", "S"], argv)

    def test_resume_argv_claude_drops_prompts_keeps_values(self):
        cases = {
            ("claude", "--model", "x", "fix X"): ["--model", "x"],
            ("claude", "fix X", "--add-dir", "d"): ["--add-dir", "d"],
            ("claude", "--add-dir", "d1", "d2", "--verbose"): ["--add-dir", "d1", "d2", "--verbose"],
            ("claude", "--model=x", "--resume=abc", "fix X"): ["--model=x"],
            ("claude", "-n", "work", "--", "fix X"): ["-n", "work"],
            ("claude", "--session-id", "u", "--from-pr", "12", "--fork-session",
             "--teleport", "--model", "x"): ["--model", "x"],
            ("claude", "--from-pr", "--verbose"): ["--verbose"],
            ("claude", "--some-new-flag"): ["--some-new-flag"],
            ("claude", "--some-new-flag", "--verbose"): ["--some-new-flag", "--verbose"],
        }
        for argv, kept in cases.items():
            self.assertEqual(switchr.resume_argv("claude", list(argv), "S"),
                             [*kept, "--resume", "S"], argv)

    def test_resume_argv_refuses_unknown_flag_before_a_word(self):
        for kind, argv in (("claude", ["claude", "--some-new-flag", "thing"]),
                           ("codex", ["codex", "--some-new-flag", "thing"])):
            with self.assertRaises(switchr.SwitchrError, msg=argv):
                switchr.resume_argv(kind, argv, "S")

    def test_resume_argv_codex_drops_prompts_keeps_values(self):
        self.assertEqual(switchr.resume_argv("codex", ["codex", "do Y"], "S"), ["resume", "S"])
        self.assertEqual(
            switchr.resume_argv("codex", ["codex", "-m", "x", "--no-daemon", "resume", "old", "do Y"], "S"),
            ["resume", "S", "-m", "x", "--no-daemon"])
        self.assertEqual(
            switchr.resume_argv("codex", ["codex", "--add-dir", "d", "-c", "k=v", "do Y"], "S"),
            ["resume", "S", "--add-dir", "d", "-c", "k=v"])
        self.assertEqual(
            switchr.resume_argv("codex", ["codex", "-i", "a.png", "b.png", "--search", "resume", "--last"], "S"),
            ["resume", "S", "-i", "a.png", "b.png", "--search"])

    def test_resume_argv_codex(self):
        self.assertEqual(switchr.resume_argv("codex", ["codex", "resume", "old", "--no-daemon"], "S"),
                         ["resume", "S", "--no-daemon"])
        self.assertEqual(switchr.resume_argv("codex", ["codex", "resume", "--last"], "S"),
                         ["resume", "S"])
        self.assertEqual(switchr.resume_argv("codex", ["/x/bin/codex", "--approve-for-me"], "S"),
                         ["resume", "S", "--approve-for-me"])


class ProcTests(unittest.TestCase):
    def setUp(self):
        self.proc = tempfile.TemporaryDirectory()
        self.addCleanup(self.proc.cleanup)
        patcher = patch.object(switchr, "_proc_path",
                               side_effect=lambda pid, leaf: Path(self.proc.name) / str(pid) / leaf)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_proc(self, pid, env, cmdline=("claude",)):
        directory = Path(self.proc.name) / str(pid)
        directory.mkdir()
        (directory / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
        (directory / "cmdline").write_bytes(b"\0".join(c.encode() for c in cmdline) + b"\0")
        return directory

    def test_account_of_reads_environ(self):
        with sandbox():
            entry = switchr.add("claude", "bonus")
            self.fake_proc(10, {"PATH": "/bin", "CLAUDE_CONFIG_DIR": entry["home"]})
            self.fake_proc(11, {"PATH": "/bin"})
            self.fake_proc(12, {"CLAUDE_CONFIG_DIR": "/somewhere/else"})
            self.fake_proc(13, {"CODEX_HOME": ""}, cmdline=("/x/bin/codex", "--no-daemon"))
            self.assertEqual(switchr.account_of(10), ("claude", "bonus"))
            self.assertEqual(switchr.account_of(11), ("claude", "main"))
            self.assertEqual(switchr.account_of(12), ("claude", "main"))
            self.assertEqual(switchr.account_of(13), ("codex", "main"))
            self.assertIsNone(switchr.account_of(99))

    def test_codex_session_of_skips_subagents(self):
        with sandbox() as root:
            day = root / "home" / ".codex" / "sessions" / "2026" / "11" / "13"
            day.mkdir(parents=True)
            main_id = "01a1cfd3-0fc8-7033-8090-a3a5327b53fd"
            sub_id = "01a1d002-39e8-7970-875c-8b3b833466be"
            files = {}
            for uuid, payload in ((main_id, {"id": main_id, "source": "cli"}),
                                  (sub_id, {"id": sub_id, "parent_thread_id": main_id,
                                            "source": {"subagent": {}}})):
                path = day / f"rollout-2026-11-13T07-26-00-{uuid}.jsonl"
                path.write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n")
                files[uuid] = path
            os.utime(files[main_id], (1, 1))  # the subagent's file is newer
            fd = self.fake_proc(20, {}, cmdline=("codex",)) / "fd"
            fd.mkdir()
            (fd / "3").symlink_to(root / "home" / ".codex" / "state_5.sqlite")
            (fd / "47").symlink_to(files[main_id])
            (fd / "71").symlink_to(files[sub_id])
            self.assertEqual(switchr.session_of("codex", 20), main_id)
            self.assertIsNone(switchr.session_of("codex", 21))

    def test_claude_session_needs_a_transcript(self):
        with sandbox() as root:
            sessions = root / "home" / ".claude" / "sessions"
            sessions.mkdir(parents=True)
            (sessions / "30.json").write_text(json.dumps({"pid": 30, "sessionId": SESSION}))
            self.assertIsNone(switchr.session_of("claude", 30))  # nothing said yet
            project = root / "home" / ".claude" / "projects" / "-w"
            project.mkdir(parents=True)
            (project / f"{SESSION}.jsonl").write_text("{}\n")
            self.assertEqual(switchr.session_of("claude", 30), SESSION)


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        for name, value in (("_clock", self.clock.time), ("_sleep", self.clock.sleep)):
            patcher = patch.object(switchr, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    session_name = None

    def run_move(self, hc, accounts, session=SESSION, name="bonus", sessions=None):
        """`accounts`: pid -> account name; `sessions`: pid -> claude sessionId (default SESSION)."""
        sessions = sessions or {}
        with patch.object(switchr, "_hc", hc), \
                patch.object(switchr, "account_of", side_effect=lambda pid, kind=None: (kind or "claude", accounts.get(pid, "main"))), \
                patch.object(switchr, "session_of", return_value=session), \
                patch.object(switchr, "_claude_session_id", side_effect=lambda pid: sessions.get(pid, SESSION)), \
                patch.object(switchr, "_claude_session_name", return_value=self.session_name):
            return switchr.move("t1", name)

    def test_move_refuses_working_and_blocked(self):
        with sandbox():
            switchr.add("claude", "bonus")
            for state in ("working", "blocked", None):
                hc = FakeHc([terminal(100, state=state)])
                result = self.run_move(hc, {})
                self.assertFalse(result["ok"], state)
                self.assertEqual(hc.sends(), [], state)
            hc = FakeHc([terminal(100, state="working")])
            self.assertEqual(self.run_move(hc, {})["message"], "Still working — try when it has finished.")

    def test_move_refuses_same_unknown_and_pending_account(self):
        with sandbox():
            switchr.add("claude", "bonus")  # pending: not logged in yet
            hc = FakeHc([terminal(100)])
            self.assertFalse(self.run_move(hc, {})["ok"])
            self.assertEqual(hc.sends(), [])
            self.confirm_bonus()
            for name, accounts in (("bonus", {100: "bonus"}), ("main", {}), ("nope", {})):
                hc = FakeHc([terminal(100)])
                self.assertFalse(self.run_move(hc, accounts, name=name)["ok"], name)
                self.assertEqual(hc.sends(), [], name)

    def test_move_without_session_starts_fresh(self):
        with sandbox():
            self.confirm_bonus()
            argv = ["claude", "--model", "x", "fix X"]
            hc = FakeHc([
                terminal(100, argv=argv),
                terminal(50, name="bash", argv=["/usr/bin/bash"]),
                terminal(200, argv=["claude"]),
            ])
            result = self.run_move(hc, {200: "bonus"}, session=None, sessions={200: "other"})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["message"], "Moved to bonus.")
            launch = shlex.join([SCRIPT, "run", "claude", "bonus", "--", "--model", "x"])
            self.assertEqual(hc.sends(), [["send", "t1", "/exit"], ["send", "t1", launch]])

    def test_move_takes_an_agent_stopped_by_an_error(self):
        with sandbox():
            self.confirm_bonus()
            hc = FakeHc([
                terminal(100, state="error"),
                terminal(50, name="bash", argv=["/usr/bin/bash"]),
                terminal(200, argv=["claude"]),
            ])
            result = self.run_move(hc, {200: "bonus"})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["message"], "Moved to bonus, same conversation.")

    def test_move_gives_up_after_quit_timeout(self):
        with sandbox():
            self.confirm_bonus()
            hc = FakeHc([terminal(100, state="done")])  # never returns to the shell
            result = self.run_move(hc, {})
            self.assertFalse(result["ok"])
            # A draft in the input box turns the quit command into a typed or
            # sent message, so "nothing was changed" would be wrong.
            self.assertEqual(result["message"],
                             "The agent did not quit within 20 seconds and is still running on its "
                             "old account. Switchr typed /exit into it, which may have been added to "
                             "unsent text in its input box or sent as a message; check the terminal.")
            self.assertNotIn("nothing was changed", result["message"])
            self.assertEqual(hc.sends(), [["send", "t1", "/exit"]])
            self.assertGreaterEqual(self.clock.now, 20)
            self.assertLess(self.clock.now, 21)

    def test_move_happy_path_sends_one_launch(self):
        with sandbox():
            self.confirm_bonus()
            argv = ["/opt/claude/latest/claude", "--dangerously-skip-permissions", "-c"]
            hc = FakeHc([
                terminal(100, argv=argv),  # first look
                terminal(100, argv=argv),  # still quitting
                terminal(50, name="bash", argv=["/usr/bin/bash"]),  # back at the shell
                terminal(200, name="python3", argv=["python3", SCRIPT]),  # switchr starting
                terminal(200, argv=["claude"]),  # claude, still on the old session
                terminal(200, argv=["claude"]),
            ])
            result = self.run_move(hc, {200: "bonus"})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["message"], "Moved to bonus, same conversation.")
            launch = shlex.join([SCRIPT, "run", "claude", "bonus", "--",
                                 "--dangerously-skip-permissions", "--resume", SESSION])
            self.assertEqual(hc.sends(), [["send", "t1", "/exit"], ["send", "t1", launch]])

    def test_move_takes_claude_started_by_a_wrapper_shell(self):
        # Reef opens a video's chat as `bash -c 'export REEF_CHAT=...; "$@"; exec bash -i'
        # reef-chat cs ...`: Herdr then sees that bash in front, Claude is its child.
        with sandbox():
            self.confirm_bonus()
            wrapper = ["bash", "-c", 'export REEF_CHAT=video:X; "$@"; exec "${SHELL:-bash}" -i',
                       "reef-chat", "cs", "--model", "sonnet"]
            child = ["claude", "--dangerously-skip-permissions", "--model", "sonnet",
                     "--name", "reef:X", "--session-id", "u", "Where does it stand?"]
            hc = FakeHc([
                terminal(100, name="bash", argv=wrapper),  # first look
                terminal(100, name="bash", argv=wrapper),  # still quitting
                terminal(100, name="bash", argv=["bash", "-i"]),  # the wrapper's own shell
                terminal(200, argv=["claude"]),
            ])
            def children(pid):  # Claude runs under the wrapper until the third look
                looks = sum(1 for c in hc.calls if c[0] == "get")
                return [101] if pid == 100 and looks <= 2 else []

            with patch.object(switchr, "_children", side_effect=children), \
                    patch.object(switchr, "_cmdline", side_effect=lambda pid: child if pid == 101 else None):
                result = self.run_move(hc, {200: "bonus"})
            self.assertTrue(result["ok"], result)
            launch = shlex.join([SCRIPT, "run", "claude", "bonus", "--", "--dangerously-skip-permissions",
                                 "--model", "sonnet", "--name", "reef:X", "--resume", SESSION])
            self.assertEqual(hc.sends(), [["send", "t1", "/exit"], ["send", "t1", launch]])

    def test_an_interactive_shell_is_not_taken_for_its_background_claude(self):
        with patch.object(switchr, "_children", return_value=[101]), \
                patch.object(switchr, "_cmdline", return_value=["claude"]):
            self.assertIsNone(switchr.agent_foreground({"pid": 100, "name": "bash", "argv": ["bash"]}))

    def test_move_goes_past_background_work_and_brings_scheduled_tasks_back(self):
        """Claude asks before quitting when work runs in the background, and
        a move that stopped there left the session to quit later with
        nothing started after it (exe / daily assistant, 2026-12-09). A move
        is meant to happen: Switchr stops the work, and since a scheduled
        task does not survive a restart, the moved session sets it up again."""
        with sandbox():
            self.confirm_bonus()
            hc = FakeHc([
                terminal(100),  # first look
                terminal(100),  # asking about the background work
                terminal(50, name="bash", argv=["/usr/bin/bash"]),
                terminal(200),
            ], screens=[BACKGROUND_DIALOG, ""])
            result = self.run_move(hc, {200: "bonus"})
            self.assertTrue(result["ok"], result)
            sends = hc.sends()
            self.assertEqual(sends[:2], [["send", "t1", "/exit"], ["keys", "t1", "enter"]])
            launch = shlex.split(sends[2][2])
            self.assertEqual(launch[:6], [SCRIPT, "run", "claude", "bonus", "--", "--resume"])
            self.assertEqual(launch[6], SESSION)
            prompt = launch[7]
            self.assertIn("every day at 5:07 AM · say hi", prompt)
            self.assertIn("CronList", prompt)
            self.assertNotIn("Reviewing the funnels page", prompt)
            self.assertEqual(len(sends), 3)
            self.assertIn("every day at 5:07 AM · say hi", result["message"])

    def test_move_stops_other_background_work_without_bringing_it_back(self):
        with sandbox():
            self.confirm_bonus()
            screen = BACKGROUND_DIALOG.replace("  scheduled task · every day at 5:07 AM · say hi\n", "")
            hc = FakeHc([terminal(100), terminal(100), terminal(50, name="bash"), terminal(200)],
                        screens=[screen, ""])
            result = self.run_move(hc, {200: "bonus"})
            self.assertTrue(result["ok"], result)
            launch = shlex.join([SCRIPT, "run", "claude", "bonus", "--", "--resume", SESSION])
            self.assertEqual(hc.sends(), [["send", "t1", "/exit"], ["keys", "t1", "enter"],
                                          ["send", "t1", launch]])

    def test_move_answers_the_question_once_and_only_on_its_first_choice(self):
        with sandbox():
            self.confirm_bonus()
            elsewhere = BACKGROUND_DIALOG.replace("❯ 1.", "  1.").replace("    3. Stay", "  ❯ 3. Stay")
            hc = FakeHc([terminal(100, state="done")], screens=[elsewhere])
            self.assertFalse(self.run_move(hc, {})["ok"])
            self.assertEqual(hc.sends(), [["send", "t1", "/exit"]])
            hc = FakeHc([terminal(100, state="done")], screens=[BACKGROUND_DIALOG])
            self.assertFalse(self.run_move(hc, {})["ok"])
            self.assertEqual(hc.sends(), [["send", "t1", "/exit"], ["keys", "t1", "enter"]])

    def test_move_copies_the_conversation_when_claude_asks_whose_it_is(self):
        """Resumed on another account, Claude asks whose the conversation is
        and waits; Switchr reported the move done while it sat there. Its
        third choice copies the conversation to the new account, under a new
        session id, and continues it."""
        with sandbox():
            self.confirm_bonus()
            hc = FakeHc([terminal(100), terminal(50, name="bash"), terminal(200)],
                        screens=[owner_question(0), owner_question(1), owner_question(2),
                                 copy_question(1), copy_question(0), ""])
            self.session_name = "exe"
            result = self.run_move(hc, {200: "bonus"}, sessions={200: "copied-one"})
            self.assertTrue(result["ok"], result)
            self.assertEqual([c for c in hc.sends() if c[0] == "keys"],
                             [["keys", "t1", k] for k in ("down", "down", "enter", "up", "enter")])
            self.assertIn("copied", result["message"])
            # The copy is named after its first prompt, so the name is set back.
            self.assertEqual(hc.sends()[-1], ["send", "t1", "/rename exe"])

    def test_move_is_not_done_while_claude_asks_whose_the_conversation_is(self):
        with sandbox():
            self.confirm_bonus()
            stuck = "  This session belongs to another account\n  ❯ Exit Claude Code\n  Enter to confirm\n"
            hc = FakeHc([terminal(100), terminal(50, name="bash"), terminal(200)],
                        screens=[stuck])
            result = self.run_move(hc, {200: "bonus"})
            self.assertFalse(result["ok"], result)
            self.assertIn("could not confirm", result["message"])

    def test_move_refuses_unknown_flag_before_a_word(self):
        with sandbox():
            self.confirm_bonus()
            hc = FakeHc([terminal(100, argv=["claude", "--some-new-flag", "thing"])])
            result = self.run_move(hc, {})
            self.assertFalse(result["ok"])
            self.assertIn("--some-new-flag", result["message"])
            self.assertEqual(hc.sends(), [])

    def test_move_accepts_login_shell(self):
        with sandbox():
            self.confirm_bonus()
            hc = FakeHc([terminal(100), terminal(50, name="-bash", argv=["-bash"]), terminal(200)])
            self.assertTrue(self.run_move(hc, {200: "bonus"})["ok"])
            self.assertEqual(len(hc.sends()), 2)

    def test_move_reports_unrecognised_shell(self):
        with sandbox():
            self.confirm_bonus()
            hc = FakeHc([terminal(100), terminal(50, name="nu", argv=["/usr/bin/nu"])])
            result = self.run_move(hc, {})
            self.assertFalse(result["ok"])
            self.assertIn("quit", result["message"])
            self.assertNotIn("nothing was changed", result["message"])
            self.assertIn(shlex.join([SCRIPT, "run", "claude", "bonus", "--", "--resume", SESSION]),
                          result["message"])
            self.assertEqual(hc.sends(), [["send", "t1", "/exit"]])

    def test_move_waits_for_the_same_conversation(self):
        with sandbox():
            self.confirm_bonus()
            hc = FakeHc([terminal(100), terminal(50, name="bash"), terminal(200)])
            result = self.run_move(hc, {200: "bonus"}, sessions={200: "fresh-one"})
            self.assertFalse(result["ok"])
            self.assertEqual(len(hc.sends()), 2)

    def test_move_codex_uses_quit(self):
        with sandbox():
            switchr.add("codex", "bonus")
            self.confirm_bonus("codex")
            hc = FakeHc([terminal(100, name="codex", argv=["/x/bin/codex", "--no-daemon"]),
                         terminal(50, name="bash"),
                         terminal(200, name="codex")])
            result = self.run_move(hc, {200: "bonus"}, session="01a1d395-9ec6-7f23-84c1-c663a63c59ec")
            self.assertTrue(result["ok"], result)
            self.assertEqual(hc.sends()[0], ["send", "t1", "/quit"])
            self.assertEqual(hc.sends()[1][2], shlex.join(
                [SCRIPT, "run", "codex", "bonus", "--", "resume",
                 "01a1d395-9ec6-7f23-84c1-c663a63c59ec", "--no-daemon"]))

    def confirm_bonus(self, kind="claude"):
        if switchr.account(kind, "bonus") is None:
            switchr.add(kind, "bonus")
        reg = switchr.load_registry()
        for entry in reg["accounts"]:
            entry.pop("pending", None)
        switchr.save_registry(reg)


class WhichTests(unittest.TestCase):
    def test_which_lists_agent_terminals(self):
        listing = {"hidden_finished": 0, "terminals": [
            {"address": "t1", "agent": "claude-code", "state": "live"},
            {"address": "t2", "agent": "bash", "state": "live"},
            {"address": "t3", "agent": "codex", "state": "live"}]}
        gets = {"t1": terminal(100, state="idle"),
                "t3": terminal(300, name="codex", state="working")}

        def hc(args):
            return listing if args[0] == "ls" else gets[args[1]]
        accounts = {100: ("claude", "main"), 300: ("codex", "bonus")}
        with sandbox(), patch.object(switchr, "_hc", hc), \
                patch.object(switchr, "account_of", side_effect=lambda pid, kind=None: accounts[pid]):
            reg = switchr.load_registry()
            reg["colors"]["codex"]["bonus"] = "cyan"
            switchr.save_registry(reg)
            self.assertEqual(switchr.which(), {
                "t1": {"kind": "claude", "account": "main", "color": None, "main": True, "state": "idle"},
                "t3": {"kind": "codex", "account": "bonus", "color": "cyan", "main": False, "state": "working"}})


if __name__ == "__main__":
    unittest.main()

