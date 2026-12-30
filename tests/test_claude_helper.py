"""Every test runs in a throwaway $HOME: the real ~/.claude is never touched."""
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from claude_helper import artifacts, browser, config, launch, manpage, profiles, sessions  # noqa: E402


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        env = {"HOME": str(self.home), "XDG_CONFIG_HOME": "", "XDG_STATE_HOME": "",
               "XDG_DATA_HOME": "", "CLAUDE_PROFILE": "", "CLAUDE_CONFIG_DIR": ""}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.main = self.home / ".claude"
        (self.main / "projects").mkdir(parents=True)
        (self.main / "skills").mkdir()
        (self.main / "CLAUDE.md").write_text("# user\n")
        (self.main / "settings.json").write_text('{"theme": "dark"}\n')
        self.write_json(self.home / ".claude.json", {
            "oauthAccount": {"emailAddress": "main@example.com"},
            "projects": {"/work": {"hasTrustDialogAccepted": True}},
        })

    def write_json(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def configure(self, text):
        (self.home / ".config" / "claude-helper").mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "claude-helper" / "config.toml").write_text(text)

    def quiet(self, fn, *args):
        with redirect_stdout(io.StringIO()):
            return fn(*args)


class Names(Home):
    def test_main_profile_name_is_configurable(self):
        self.assertEqual(profiles.name_of(self.main), "main")
        self.configure('main_profile = "pro"\n')
        self.assertEqual(profiles.name_of(self.main), "pro")
        self.assertEqual(profiles.directory("pro"), self.main)
        self.assertEqual(profiles.directory("work"), self.home / ".claude-work")

    def test_unknown_setting_is_an_error(self):
        self.configure('main_profil = "pro"\n')
        with self.assertRaises(SystemExit):
            profiles.main_name()

    def test_open_launcher_survives_an_invalid_file(self):
        self.configure('main_profile = "pro"\n')
        self.assertEqual(profiles.main_name(), "pro")
        for text in ('main_profile = "x"\nfuture = 1\n', 'broken = \n'):
            self.configure(text)
            os.utime(config.config_file(), ns=(0, len(text)))
            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(profiles.main_name(), "pro")
            self.assertIn("kept", err.getvalue())

    def test_process_keeps_its_profile(self):
        self.quiet(profiles.init, "work")
        profiles.set_current("work")
        self.assertEqual(profiles.of_this_process(), "work")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude-other")}):
            self.assertEqual(profiles.of_this_process(), "other")
        with mock.patch.dict(os.environ, {"CLAUDE_PROFILE": "main"}):
            self.assertEqual(profiles.of_this_process(), "main")


class Linking(Home):
    def test_init_links_and_drops_identity(self):
        self.quiet(profiles.init, "work")
        work = self.home / ".claude-work"
        for entry in ("projects", "skills", "CLAUDE.md", "settings.json"):
            self.assertTrue((work / entry).is_symlink(), entry)
            self.assertEqual((work / entry).resolve(), (self.main / entry).resolve())
        self.assertFalse((work / "agents").exists())  # absent from the main profile: not linked
        own = json.loads((work / ".claude.json").read_text())
        self.assertNotIn("oauthAccount", own)
        self.assertIn("/work", own["projects"])
        self.assertEqual((work / ".claude.json").stat().st_mode & 0o777, 0o600)

    def test_sync_adopts_merges_and_sets_aside(self):
        self.quiet(profiles.init, "work")
        work = self.home / ".claude-work"
        (work / "settings.json").unlink()
        (work / "settings.json").write_text('{"theme": "light"}\n')  # a copy that drifted
        (work / "skills").unlink()
        (work / "skills" / "mine").mkdir(parents=True)                # a real dir with its own content
        (work / "agents").mkdir()                                     # unknown to the main profile
        (work / "agents" / "a.md").write_text("agent")
        with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            profiles.sync("work")
        self.assertTrue((work / "settings.json").is_symlink())
        self.assertEqual(json.loads((self.main / "settings.json").read_text())["theme"], "dark")
        self.assertEqual(len(list(work.glob("settings.json.replaced-*"))), 1)
        self.assertTrue((self.main / "skills" / "mine").is_dir())
        self.assertTrue((self.main / "agents" / "a.md").exists())
        self.assertTrue((work / "agents").is_symlink())
        out = io.StringIO()
        with redirect_stdout(out), mock.patch("sys.stderr", io.StringIO()):
            profiles.doctor("work")
        self.assertNotIn("✗", out.getvalue())

    def test_mcp_servers_reconciled_main_wins(self):
        self.quiet(profiles.init, "work")
        work = self.home / ".claude-work" / ".claude.json"
        main = json.loads((self.home / ".claude.json").read_text())
        main["mcpServers"] = {"a": {"command": "main"}, "b": {"command": "b"}}
        self.write_json(self.home / ".claude.json", main)
        own = json.loads(work.read_text())
        own["mcpServers"] = {"a": {"command": "work"}, "c": {"command": "c"}}
        own["projects"]["/p"] = {"mcpServers": {"d": {"command": "d"}}}
        self.write_json(work, own)
        moves = profiles.reconcile_mcp(work.parent)
        for path in (self.home / ".claude.json", work):
            data = json.loads(path.read_text())
            self.assertEqual(set(data["mcpServers"]), {"a", "b", "c"})
            self.assertEqual(data["mcpServers"]["a"]["command"], "main")
            self.assertIn("d", data["projects"]["/p"]["mcpServers"])
        self.assertIn("c→main", moves)
        self.assertIn("b→work", moves)

    def test_trust_propagates(self):
        self.quiet(profiles.init, "work")
        work = self.home / ".claude-work"
        own = json.loads((work / ".claude.json").read_text())
        own["projects"] = {}
        self.write_json(work / ".claude.json", own)
        profiles.propagate_trust(work, "/work")
        self.assertTrue(json.loads((work / ".claude.json").read_text())
                        ["projects"]["/work"]["hasTrustDialogAccepted"])


class Launching(Home):
    def test_kept_options(self):
        self.assertEqual(
            launch.kept_options(["--model", "opus", "fix it", "--resume", "x", "--verbose", "--add-dir"]),
            ["--model", "opus", "--verbose", "--add-dir"])

    def test_run_relaunches_on_the_marked_profile(self):
        self.quiet(profiles.init, "work")
        (self.main / "projects" / "p").mkdir()
        (self.main / "projects" / "p" / "sid-1.jsonl").write_text(
            '{"type":"custom-title","customTitle":"old"}\n{}\n{"type":"custom-title","customTitle":"my \\"own\\" name"}\n')
        (self.main / "settings.json").write_text('{"remoteControlAtStartup": true}')
        calls = self.home / "calls"
        fake = self.home / "fake-claude"
        # The first launch leaves the marker `switch` would write, the second one does not.
        fake.write_text(f"""#!/bin/sh
echo "${{CLAUDE_CONFIG_DIR:-none}} $CLAUDE_PROFILE $*" >> {calls}
marker="$HOME/.local/state/claude-helper/relaunch/$CLAUDE_HELPER_LAUNCHER_PID"
[ -e {calls}.once ] || {{ touch {calls}.once; printf 'work\\nsid-1\\n' > "$marker"; }}
""")
        fake.chmod(0o755)
        self.configure(f'claude_bin = "{fake}"\n')
        # A process of its own: the launcher replaces itself, to relaunch with the code of the day.
        done = subprocess.run([str(config.ENTRY), "profile", "run", "main", "--model", "opus", "hello"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(calls.read_text().splitlines(), [
            "none main --model opus hello",
            f"""{self.home / '.claude-work'} work --model opus --resume sid-1 --remote-control=my "own" name""",
        ])

    def test_remote_control_name_only_when_it_applies(self):
        transcript = self.main / "projects" / "p" / "sid-2.jsonl"
        transcript.parent.mkdir()
        transcript.write_text('{"type":"custom-title","customTitle":"x"}\n')
        self.assertEqual(launch.remote_control_name("sid-2"), [], "Remote Control is not on")
        (self.main / "settings.json").write_text('{"remoteControlAtStartup": true}')
        self.assertEqual(launch.remote_control_name("sid-2"), ["--remote-control=x"])
        transcript.write_text("{}\n")
        self.assertEqual(launch.remote_control_name("sid-2"), [], "no name")
        transcript.write_text('{"type":"custom-title","customTitle":["x"]}\n')
        self.assertEqual(launch.remote_control_name("sid-2"), [], "not a text")

    def relaunch_in_kitty(self, cwd):
        session = {"pid": 1, "sessionId": "sid-3", "cwd": cwd, "profile": "main"}
        with mock.patch.object(launch, "env_of", return_value=""), mock.patch.object(launch, "alive", return_value=False), \
                mock.patch.object(launch, "kitty_window", return_value=("unix:x", "7")), \
                mock.patch.object(launch, "stop") as stop, mock.patch.object(launch, "log"), \
                mock.patch.object(launch, "back_to_shell", return_value=True), \
                mock.patch.object(launch.subprocess, "run") as run:
            launch.relaunch(session, "work")
        return stop, run

    def test_kitty_window_gets_no_name_and_no_unusual_directory(self):
        stop, run = self.relaunch_in_kitty("/my work/it's")
        typed = run.call_args.kwargs["input"].decode()
        self.assertIn("--stdin", run.call_args.args[0])
        self.assertEqual(shlex.split(typed), ["cd", "/my work/it's", "&&", str(config.ENTRY), "profile", "run", "work",
                                              "--resume", "sid-3", launch.KEEP_NAME])
        for cwd in ("/a\rb", "/a\x1bb", "/a\\x27b"):
            stop, run = self.relaunch_in_kitty(cwd)
            stop.assert_not_called()
            run.assert_not_called()

    def test_run_looks_the_name_up_itself(self):
        name = "x\\x27; touch /tmp/no; '\r\x03"
        transcript = self.main / "projects" / "p" / "sid-3.jsonl"
        transcript.parent.mkdir()
        transcript.write_text(json.dumps({"type": "custom-title", "customTitle": name}, separators=(",", ":")) + "\n")
        (self.main / "settings.json").write_text('{"remoteControlAtStartup": true}')
        previous = signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        with mock.patch.object(launch.subprocess, "call", return_value=0) as call:
            launch.run("main", ["--resume", "sid-3", launch.KEEP_NAME])
        self.assertEqual(call.call_args.args[0][1:], ["--resume", "sid-3", "--remote-control=x\\x27; touch /tmp/no; '"])

    def test_claude_command_runs_in_the_memory_slice(self):
        real = Path("/bin/claude")
        self.assertEqual(launch.claude_command(real, ["-c"]), ["/bin/claude", "-c"])
        self.configure('memory_slice = "claude.slice"\n')
        with mock.patch.object(launch.shutil, "which", return_value="/usr/bin/systemd-run"):
            self.assertEqual(launch.claude_command(real, ["-c"]), [
                "systemd-run", "--user", "--scope", "--quiet", "--collect", "--slice=claude.slice",
                "--", "/bin/claude", "-c"])
        with mock.patch.object(launch.shutil, "which", return_value=None), \
                self.assertRaises(SystemExit):
            launch.claude_command(real, ["-c"])

    def test_session_env_is_set_for_every_session(self):
        self.assertEqual(launch.session_env(), {})
        self.configure('[session_env]\nFICHE_ROLE_DIR = "~/roles"\n')
        self.assertEqual(launch.session_env(), {"FICHE_ROLE_DIR": os.path.expanduser("~/roles")})
        self.configure('[session_env]\nA = "1"\nB = "1"\n')
        config.machine_file().write_text('[session_env]\nB = "~/x"\n')
        self.assertEqual(launch.session_env(), {"A": "1", "B": os.path.expanduser("~/x")})
        config.machine_file().unlink()
        self.configure('session_env = { N = 3 }\n')
        with self.assertRaises(SystemExit):
            launch.session_env()

class Restart(Home):
    def setUp(self):
        super().setUp()
        self.open = [{"pid": 101, "sessionId": "aaaa1111-x", "profile": "main"},
                     {"pid": 102, "sessionId": "aaaa2222-y", "profile": "work"},
                     {"pid": 103, "sessionId": "bbbb3333-z", "profile": "main"}]
        for name, value in (("live_sessions", lambda: self.open), ("detach", mock.Mock())):
            patcher = mock.patch.object(launch, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def restart(self, *args, manual=(), **kw):
        with mock.patch.object(launch, "launched_by", lambda pid: "manual" if pid in manual else "launcher"):
            return self.quiet(launch.restart, list(args), *kw.values())

    def test_by_prefix_or_pid_each_on_its_profile(self):
        self.assertEqual(self.restart("aaaa2", "103"), 0)
        launch.detach.assert_called_once_with(["profile", "_restart-worker", "0", "-", "aaaa2222-y", "bbbb3333-z"])

    def test_unknown_or_ambiguous(self):
        self.assertEqual(self.restart("cccc"), launch.RESTART_UNKNOWN)
        self.assertEqual(self.restart("aaaa"), launch.RESTART_UNKNOWN)
        launch.detach.assert_not_called()

    def test_not_relaunchable(self):
        self.assertEqual(self.restart("bbbb", manual=(103,)), launch.RESTART_MANUAL)
        launch.detach.assert_not_called()

    def test_all_skips_what_cannot_be_relaunched(self):
        self.assertEqual(self.restart(manual=(101,), every=True, force=True), 0)
        launch.detach.assert_called_once_with(["profile", "_restart-worker", "1", "-", "aaaa2222-y", "bbbb3333-z"])

    def test_to_another_profile_which_must_exist(self):
        with self.assertRaises(SystemExit):
            self.restart("bbbb", every=False, force=False, to="nope")
        self.quiet(profiles.init, "team")
        with mock.patch.object(launch, "is_logged_in", return_value=True):
            self.assertEqual(self.restart("bbbb", every=False, force=False, to="team"), 0)
        launch.detach.assert_called_once_with(["profile", "_restart-worker", "0", "team", "bbbb3333-z"])

    def test_model_is_given_once_to_the_sessions_named(self):
        self.assertEqual(self.restart("bbbb", every=False, force=False, to=None, model="sonnet"), 0)
        resume = ["--resume", "bbbb3333-z"]
        self.assertEqual(launch.take_model_once(["--resume", "aaaa1111-x"]), ["--resume", "aaaa1111-x"])
        self.assertEqual(launch.take_model_once(["--verbose"]), ["--verbose"])
        self.assertEqual(launch.take_model_once(["--model", "opus", *resume]), ["--model", "sonnet", *resume])
        self.assertEqual(launch.take_model_once(resume), resume, "taken once")

    def test_worker_relaunches_on_the_own_profile(self):
        with mock.patch.object(launch, "relaunch_when_idle", return_value=2) as when_idle, \
                mock.patch.object(launch, "notify"):
            self.quiet(launch.restart_worker, False, None, ["aaaa2222-y", "bbbb3333-z"])
            targets = {pid: target for pid, (_, target) in when_idle.call_args.args[0].items()}
            self.assertEqual(targets, {102: "work", 103: "main"})
            self.quiet(launch.restart_worker, False, "team", ["aaaa2222-y"])
            targets = {pid: target for pid, (_, target) in when_idle.call_args.args[0].items()}
            self.assertEqual(targets, {102: "team"})


class LoginFirst(Home):
    def setUp(self):
        super().setUp()
        self.quiet(profiles.init, "team")
        for name in ("detach", "run"):
            patcher = mock.patch.object(launch, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(launch, "live_sessions",
                                    lambda: [{"pid": 101, "sessionId": "aaaa1111-x", "profile": "main"}])
        patcher.start()
        self.addCleanup(patcher.stop)

    def switch(self, logins, is_terminal):
        with mock.patch.object(launch, "is_logged_in", side_effect=logins), \
                mock.patch("sys.stdin", mock.Mock(isatty=lambda: is_terminal)), \
                mock.patch("sys.stderr", io.StringIO()):
            self.quiet(launch.switch, "team")

    def test_refused_before_anything_changes(self):
        for logins, is_terminal in (([False], False), ([False, False], True)):
            with self.assertRaises(SystemExit):
                self.switch(logins, is_terminal)
        with mock.patch.object(launch, "is_logged_in", return_value=False), self.assertRaises(SystemExit), \
                mock.patch("sys.stdin", mock.Mock(isatty=lambda: False)):
            self.quiet(launch.restart, ["aaaa"], False, False, "team")
        self.assertEqual(profiles.current(), "main")
        self.assertFalse((config.state_dir() / "switch.json").exists())
        launch.detach.assert_not_called()

    def test_switch_is_noted_even_without_a_session_to_move(self):
        before = int(time.time() * 1000)
        with mock.patch.object(launch, "live_sessions", lambda: []):
            self.switch([True], False)
        noted = json.loads((config.state_dir() / "switch.json").read_text())
        self.assertEqual(noted["to"], "team")
        self.assertTrue(before <= noted["at"] <= time.time() * 1000)
        self.assertEqual([p.name for p in config.state_dir().glob("switch.json*")], ["switch.json"])
        with mock.patch.object(launch, "is_logged_in", return_value=True):
            self.quiet(launch.restart, ["aaaa"], False, False, "team")
            self.quiet(launch.use, "main")
        self.assertEqual(json.loads((config.state_dir() / "switch.json").read_text()), noted)

    def test_login_offered_in_a_terminal_then_switches(self):
        self.switch([False, True], True)
        launch.run.assert_called_once_with("team", ["auth", "login"])
        self.assertEqual(profiles.current(), "team")
        launch.detach.assert_called_once()

    def test_login_read_from_claude_code_for_that_profile(self):
        def answer(text):
            return mock.patch.object(launch.subprocess, "run", return_value=mock.Mock(stdout=text, returncode=1))
        with mock.patch.object(config, "claude_bin", lambda: Path("/opt/claude")):
            with answer('{"loggedIn": true}') as called:
                self.assertTrue(launch.is_logged_in("team"))
                self.assertEqual(called.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-team"))
            with answer('{"loggedIn": false}'):
                self.assertFalse(launch.is_logged_in("team"))
            with answer("oops"), self.assertRaises(SystemExit):
                launch.is_logged_in("team")


class NotStarted(Home):
    def test_a_child_of_the_launcher_without_a_session(self):
        fake = self.home / "claude"
        env = dict(os.environ, **{launch.LAUNCHER_VAR: str(os.getpid()), "CLAUDE_PROFILE": "work"})
        child = subprocess.Popen([str(fake), "-c", "input()"], executable=sys.executable, stdin=subprocess.PIPE, env=env, cwd=self.home)
        self.addCleanup(child.communicate)
        self.addCleanup(child.kill)
        with mock.patch.object(config, "claude_bin", lambda: fake), mock.patch.object(launch, "START_GRACE", -1):
            found = launch.not_started(set())
            self.assertEqual([(s["pid"], s["profile"]) for s in found], [(child.pid, "work")])
            self.assertEqual(launch.not_started({child.pid}), [])
        with mock.patch.object(config, "claude_bin", lambda: fake):
            self.assertEqual(launch.not_started(set()), [], "still coming up")


class Sessions(Home):
    def transcript(self, project, sid, *entries):
        path = self.main / "projects" / project / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries))
        return path

    def test_typed_text_ignores_injections(self):
        self.assertIsNone(sessions.typed_text({"type": "user", "message": {"content": "<system-reminder>x"}}))
        self.assertEqual(sessions.typed_text({"type": "user", "message": {
            "content": "<system-reminder>a</system-reminder> deploy now"}}), "deploy now")

    def test_search_and_names(self):
        self.transcript("-work", "s1",
                        {"type": "user", "cwd": "/work", "message": {"content": "migrate the datastore"}},
                        {"type": "custom-title", "customTitle": "first"},
                        {"type": "custom-title", "customTitle": "datastore"})
        self.transcript("-other", "s2",
                        {"type": "user", "cwd": "/other", "message": {"content": "hello"}},
                        {"type": "tool_result", "content": "datastore"})
        files = sessions.transcripts()
        self.assertEqual(sessions.names(files)[str(files[0].parent.parent / "-work" / "s1.jsonl")], "datastore")
        out = io.StringIO()
        with redirect_stdout(out):
            sessions.search("datastore", 10, False)
        self.assertIn("1 conversation(s)", out.getvalue())
        self.assertIn("claude --resume s1", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            sessions.by_name("datastore", 10, False)
        self.assertIn("1 session(s)", out.getvalue())

    def test_project_folder_name(self):
        self.assertEqual(sessions.project_of("/home/a/.claude").name, "-home-a--claude")


class Browser(Home):
    def test_only_web_urls(self):
        self.assertEqual(browser.checked(["https://claude.ai/x"]), ["https://claude.ai/x"])
        for bad in ("--renderer-cmd-prefix=/bin/sh", "file:///etc/passwd", "javascript:alert(1)"):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
                browser.checked([bad])



class Artifacts(Home):
    def event(self, tool, given, answer):
        return {"tool_name": tool, "tool_input": given, "tool_response": answer}

    def test_publish_gives_the_first_link_only(self):
        e = self.event("Artifact", {"file_path": "/x.html"},
                       "Published https://claude.ai/artifact/AAAAAAAAAAAAAAAAAAAAAA — design system "
                       "https://claude.ai/artifact/BBBBBBBBBBBBBBBBBBBBBB")
        self.assertEqual(artifacts.published_id(e), "AAAAAAAAAAAAAAAAAAAAAA")

    def test_reads_lists_and_assets_are_ignored(self):
        link = "https://claude.ai/artifact/AAAAAAAAAAAAAAAAAAAAAA"
        for given in ({"action": "read", "url": link}, {"action": "list"}, {"asset": True, "url": link}):
            self.assertIsNone(artifacts.published_id(self.event("Artifact", given, link)))
        self.assertIsNone(artifacts.published_id(self.event("Bash", {}, link)))

    def test_docs_creation_counts_not_an_edit(self):
        link = "https://claude.ai/artifact/CCCCCCCCCCCCCCCCCCCCCC"
        tool = "mcp__claude_ai_Claude_Docs__batch"
        made = self.event(tool, {"container": {"kind": "project", "create": {"name": "x"}}}, [{"text": link}])
        edit = self.event(tool, {"container": {"kind": "project", "id": "x"}}, [{"text": link}])
        self.assertEqual(artifacts.published_id(made), "CCCCCCCCCCCCCCCCCCCCCC")
        self.assertIsNone(artifacts.published_id(edit))

    def hook(self, profile, event):
        with mock.patch.dict(os.environ, {"CLAUDE_PROFILE": profile}), \
                mock.patch.object(artifacts, "background") as bg:
            self.assertEqual(artifacts.hook(io.StringIO(json.dumps(event))), 0)
        return bg

    def test_hook_starts_only_for_the_listed_profiles_and_new_ids(self):
        (self.home / ".config/claude-helper").mkdir(parents=True)
        (self.home / ".config/claude-helper/config.toml").write_text('artifact_share_from = ["team"]\n')
        e = self.event("Artifact", {}, "https://claude.ai/artifact/AAAAAAAAAAAAAAAAAAAAAA")
        self.hook("team", e).assert_called_once_with(
            ["artifact", "share", "--profile", "team", "AAAAAAAAAAAAAAAAAAAAAA"])
        self.hook("main", e).assert_not_called()
        artifacts.save_state({"AAAAAAAAAAAAAAAAAAAAAA": {"status": "done", "profile": "team", "at": ""}})
        self.hook("team", e).assert_not_called()

    def test_hook_never_fails_the_tool_call(self):
        self.assertEqual(artifacts.hook(io.StringIO("not json")), 0)
        self.assertIn("hook error", artifacts.log_file().read_text())

    def test_artifact_id_accepts_links_and_ids(self):
        self.assertEqual(artifacts.artifact_id("https://claude.ai/artifact/AAAAAAAAAAAAAAAAAAAAAA#x"),
                         "AAAAAAAAAAAAAAAAAAAAAA")
        self.assertEqual(artifacts.artifact_id("AAAAAAAAAAAAAAAAAAAAAA"), "AAAAAAAAAAAAAAAAAAAAAA")
        with self.assertRaises(SystemExit):
            artifacts.artifact_id("nope")

    def test_window_says_there_is_no_screen(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("DISPLAY", None)
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaisesRegex(RuntimeError, "no screen"), artifacts.window("team"):
                pass

    def collect(self, there, code=0):
        out = subprocess.CompletedProcess([], code, json.dumps(there), "unreachable")
        with mock.patch.object(artifacts.subprocess, "run", return_value=out), \
                mock.patch.object(artifacts, "share", return_value=0) as share:
            return artifacts.collect("host"), share

    def test_collect_shares_only_what_is_not_done_on_either_side(self):
        (self.home / ".config/claude-helper").mkdir(parents=True, exist_ok=True)
        (self.home / ".config/claude-helper/config.toml").write_text('artifact_share_from = ["team"]\n')
        failed, done, here = "A" * 22, "B" * 22, "C" * 22
        artifacts.save_state({here: {"status": "done", "profile": "team", "at": ""}})
        there = {failed: {"status": "failed", "profile": "team"}, done: {"status": "done", "profile": "team"},
                 here: {"status": "failed", "profile": "team"}}
        code, share = self.collect(there)
        self.assertEqual(code, 0)
        share.assert_called_once_with([failed], "team")
        with self.assertRaises(SystemExit):
            self.collect({failed: {"status": "failed", "profile": "main"}})
        with self.assertRaises(SystemExit):
            self.collect({}, code=255)

if __name__ == "__main__":
    unittest.main()


class ManPage(unittest.TestCase):
    def test_committed_page_matches_the_parser(self):
        page = Path(__file__).resolve().parent.parent / "man" / "man1" / manpage.PAGE
        self.assertEqual(page.read_text(), manpage.render(),
                         "run: python3 -m claude_helper.manpage > man/man1/claude-helper.1")
