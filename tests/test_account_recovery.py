import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ai_sub as app
import handoff as h
import native_shell as native


class AccountRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = app.Store(Path(temporary.name) / "state")
        self.source = self.store.add("claude", "midwest", email="m@example.com")
        self.target = self.store.add("claude", "tjm", email="t@example.com")
        with self.store.edit() as config:
            for p in config["profiles"].values():
                p["verified_email"] = p["email"]
        self.source = self.store.profile("claude", "midwest")
        self.target = self.store.profile("claude", "tjm")
        self.run = h.Run.create(self.store, "claude", self.store.home, "Fix the report; do not deploy.")
        self.attempt = self.run.begin(self.source)
        self.session = str(uuid.uuid4())
        h.hook_event(self.run, {"hook_event_name": "SessionStart", "session_id": self.session,
                               "source": "startup"}, self.attempt)
        transcript = Path(self.source["home"]) / "projects" / "example" / f"{self.session}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Changed report.py; verification remains."}]}}) + "\n")
        for p, used in ((self.source, 100), (self.target, 20)):
            self.store.save(p, [app.window("short", used, time.time() + 3600, 300),
                               app.window("week", used, time.time() + 86400, 10080)], "fixture")
        self.env = {"AI_SUB_HOME": str(self.store.home), "AI_SUB_RUN_DIR": str(self.run.directory),
                    "AI_SUB_RUN_ATTEMPT": self.attempt}

    def choose(self, needs_login=False):
        with patch.dict(os.environ, self.env), patch.object(app, "refresh"), \
                patch.object(app, "identity", side_effect=app.LoginNeeded("Sign in required", self.target)
                             if needs_login else None):
            return h.request_switch(self.store, "claude/tjm")

    def test_login_picker_selects_registered_account_without_changing_default(self):
        for selection in ("2", "tjm", "t@example.com"):
            with self.subTest(selection=selection), patch("builtins.input", return_value=selection), \
                    patch.object(sys.stdin, "isatty", return_value=True), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.login_profile(self.store, "claude"), self.target)
        self.assertEqual(self.store.profile("claude"), self.source)
        for selection in ("q", "typo"):
            with patch("builtins.input", return_value=selection), patch.object(sys.stdin, "isatty", return_value=True), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaises(app.UserError):
                app.login_profile(self.store, "claude")

    def test_claude_login_named_profile_and_email_do_not_prompt_or_use_default(self):
        for options in (["login", "tjm"], ["auth", "login", "tjm"], ["login", "--email", "t@example.com"]):
            with self.subTest(options=options), patch.dict(os.environ, self.env), \
                    patch.object(sys.stdin, "isatty", return_value=True), \
                    patch.object(sys.stdout, "isatty", return_value=True), \
                    patch("builtins.input", side_effect=AssertionError("Named login must not prompt")), \
                    patch.object(app, "login") as login:
                native.launch("claude", options)
            self.assertEqual(login.call_args.args[1], self.target)
            self.assertEqual(self.store.profile("claude"), self.target)

    def test_failed_explicit_login_does_not_change_the_selected_profile(self):
        with patch.dict(os.environ, self.env), patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(app, "login", side_effect=app.LoginNeeded("Wrong email", self.target)), \
                self.assertRaises(app.UserError):
            native.launch("claude", ["login", "tjm"])
        self.assertEqual(self.store.profile("claude"), self.source)

    def test_exhausted_source_or_unsigned_target_never_requests_a_model_checkpoint(self):
        for login in (False, True):
            with self.subTest(login=login):
                result = self.choose(login)
                self.assertTrue(result["exit_required"])
                self.assertIsNone(result["prompt"])
                for event in ("UserPromptSubmit", "Stop"):
                    output, hold = h.hook_event(self.run, {"hook_event_name": event,
                        "session_id": self.session, "prompt": "continue"}, self.attempt)
                    self.assertEqual((output, hold), ({}, False))
                self.assertIsNone(h.claim_handoff(self.store, self.run))

    def test_no_login_or_replacement_until_outgoing_session_exits(self):
        self.choose(True)
        with patch.object(app, "login") as login, self.assertRaisesRegex(app.UserError, "Exit the outgoing"):
            h.prepare_exit_switch(self.store, self.run)
        login.assert_not_called()

    def test_exit_recovery_preserves_transcript_and_permissions_and_only_recaps(self):
        self.choose(True)
        with self.run.edit() as state:
            state.update(active=False, launch_options=["--permission-mode", "plan"])
        with patch.object(app, "identity", side_effect=app.LoginNeeded("Sign in required", self.target)), \
                patch.object(app, "login") as login, patch.object(app, "refresh"):
            target, launch, prompt = h.prepare_exit_switch(self.store, self.run)
        self.assertEqual(login.call_args.args[1], self.target)
        self.assertEqual(target, self.target)
        self.assertEqual(launch["options"], ["--permission-mode", "plan"])
        self.assertIn("Do not resume implementation", prompt)
        journal = Path(self.run.read()["recovery_path"])
        self.assertIn("Changed report.py", journal.read_text())
        self.assertIn("do not deploy", journal.read_text())
        self.assertIsNone(self.run.read()["pending"])

    def test_failed_login_keeps_local_history_without_shell_retry(self):
        self.choose(True)
        with self.run.edit() as state:
            state["active"] = False
        with patch.object(app, "identity", side_effect=app.LoginNeeded("Wrong account", self.target)), \
                patch.object(app, "login", side_effect=app.LoginNeeded("Wrong account", self.target)):
            with self.assertRaisesRegex(app.UserError, "Saved conversation retained") as caught:
                h.prepare_exit_switch(self.store, self.run)
        self.assertNotIsInstance(caught.exception, app.LoginNeeded)
        self.assertTrue(Path(self.run.read()["recovery_path"]).is_file())

    def test_old_supervisor_gets_explicit_instructions_instead_of_an_unhandled_queue(self):
        with self.run.edit() as state:
            state.pop("exit_switch_supported")
        with self.assertRaisesRegex(app.UserError, "ai-sub login claude tjm; ai-sub claude tjm"):
            self.choose(True)
        self.assertIsNone(self.run.read()["pending"])

    def test_supervisor_waits_for_native_exit_then_logs_in_and_reopens_saved_context(self):
        executable = self.store.home / "fake-claude"
        order = self.store.home / "order.txt"
        script = '''
import os, pathlib, sys
sys.path.insert(0, SCRIPTS)
import handoff as h
run = h.Run(os.environ['AI_SUB_RUN_DIR'])
root = pathlib.Path.cwd()
def record(text):
    with (root / 'order.txt').open('a') as stream: stream.write(text + '\\n')
if os.environ['AI_SUB_PROFILE'] == 'claude/midwest':
    (root / 'user-edit.txt').write_text('Keep this edit')
    with run.edit() as state:
        state['session_id'] = SESSION
        state['pending'] = {'target':'claude/tjm', 'manual':True, 'after_exit':True,
                            'fingerprint':FINGERPRINT}
    record('source exiting')
else:
    assert os.environ['AI_SUB_PROFILE'] == 'claude/tjm'
    assert 'Do not resume implementation' in sys.argv[-1]
    assert '--resume' not in sys.argv
    assert (root / 'user-edit.txt').read_text() == 'Keep this edit'
    assert 'Changed report.py' in pathlib.Path(run.read()['recovery_path']).read_text()
    record('target opened')
'''
        executable.write_text(f"#!{sys.executable}\nSCRIPTS={str(app.ROOT / 'scripts')!r}\n"
            f"SESSION={self.session!r}\nFINGERPRINT={h.fingerprint(self.target)!r}\n" + script)
        executable.chmod(0o700)
        signed_in = False
        def identity(store, profile):
            if profile["name"] == "tjm" and not signed_in:
                raise app.LoginNeeded("Sign in required", profile)
        def login(store, profile):
            nonlocal signed_in
            self.assertEqual(profile["name"], "tjm")
            states = [app.read_json(path) for path in (store.home / "runs").glob("*/run.json")]
            outgoing = next(state for state in states if state.get("child_pid"))
            with self.assertRaises(ProcessLookupError):
                os.kill(outgoing["child_pid"], 0)
            with order.open("a") as stream:
                stream.write("target login\n")
            signed_in = True
        with patch.object(app, "binary", return_value=str(executable)), \
                patch.object(app, "identity", side_effect=identity), patch.object(app, "login", side_effect=login), \
                patch.object(app, "refresh"), patch.object(h, "monitor"), \
                patch.object(h.Path, "cwd", return_value=self.store.home), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(h.termios, "tcgetattr", return_value=[]), patch.object(h.termios, "tcsetattr"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(h.supervise(self.store, self.source, []), 0)
        self.assertEqual(order.read_text().splitlines(), ['source exiting', 'target login', 'target opened'])
