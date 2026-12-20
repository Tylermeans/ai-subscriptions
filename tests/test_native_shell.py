import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ai_sub as app
import handoff
import native_shell as native

ROOT = Path(__file__).resolve().parents[1]


class NativeShellTests(unittest.TestCase):
    def test_provider_shortcut_selects_named_profile_and_retries_only_its_login(self):
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(Path(directory) / "state")
            default = store.add("claude", "midwest", email="m@example.com")
            chosen = store.add("claude", "tjm", email="t@example.com")
            seen = []
            def launch_run(store, profile, extra):
                seen.append((profile["name"], list(extra)))
                if len(seen) == 1:
                    raise app.LoginNeeded("Sign in required", profile)
                return 0
            with patch.dict(os.environ, {"AI_SUB_HOME": str(store.home)}), \
                    patch.object(sys.stdin, "isatty", return_value=True), \
                    patch.object(sys.stdout, "isatty", return_value=True), \
                    patch.object(handoff, "policy", return_value={"enabled": True}), \
                    patch.object(handoff, "supervise", side_effect=launch_run), \
                    patch.object(app, "login") as login, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(app.main(["claude", "tjm", "--model", "sonnet"]), 0)
            self.assertEqual(seen, [("tjm", ["--model", "sonnet"])] * 2)
            self.assertEqual(login.call_args.args[1], chosen)
            self.assertEqual(store.profile("claude"), default)

    def test_misspelled_shortcut_account_never_runs_or_logs_into_default(self):
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(Path(directory) / "state")
            store.add("claude", "midwest")
            with patch.dict(os.environ, {"AI_SUB_HOME": str(store.home)}), \
                    patch.object(native, "launch") as launch, patch.object(app, "login") as login:
                with self.assertRaisesRegex(app.UserError, "No such profile"):
                    app.main(["claude", "tjmm"])
                launch.assert_not_called()
                login.assert_not_called()
                app.main(["claude", "--", "tjm"])
                self.assertEqual(launch.call_args.args, ("claude", ["--", "tjm"]))

    def test_interactive_command_uses_selected_profile_and_keeps_prompt_as_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(Path(directory) / "private")
            profile = store.add("claude", "work", email="work@example.com")
            with store.edit() as config:
                config["automatic"] = {"claude": {"enabled": True, "threshold": 90}}
            with patch.dict(os.environ, {"AI_SUB_HOME": str(store.home)}), \
                 patch.object(sys.stdin, "isatty", return_value=True), \
                 patch.object(sys.stdout, "isatty", return_value=True), \
                 patch.object(handoff, "supervise", return_value=23) as supervise:
                result = app.main(["native", "claude", "--", "Fix the current bug", "--permission-mode", "auto"])
            self.assertEqual(result, 23)
            self.assertEqual(supervise.call_args.args[1], profile)
            self.assertEqual(supervise.call_args.args[2], ["Fix the current bug", "--permission-mode", "auto"])

    def test_interactive_start_signs_in_a_profile_that_needs_it_then_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(Path(directory) / "private")
            profile = store.add("claude", "work", email="work@example.com")
            failures = [app.LoginNeeded("The signed-in email does not match this profile.", profile)]

            def run(argv):
                if failures:
                    raise failures.pop()
                return 7

            with patch.dict(os.environ, {"AI_SUB_HOME": str(store.home)}), \
                 patch.object(sys.stdin, "isatty", return_value=True), \
                 patch.object(sys.stdout, "isatty", return_value=True), \
                 patch.object(app, "main", side_effect=run) as main, \
                 patch.object(app, "login") as login, \
                 contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(native.launch("claude", ["Fix it"]), 7)
            self.assertEqual(login.call_args.args[1], profile)
            self.assertEqual(main.call_count, 2)

    def test_failed_sign_in_on_start_stops_instead_of_looping(self):
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(Path(directory) / "private")
            profile = store.add("claude", "work", email="work@example.com")
            error = app.LoginNeeded("This profile needs a Claude subscription login.", profile)
            with patch.dict(os.environ, {"AI_SUB_HOME": str(store.home)}), \
                 patch.object(sys.stdin, "isatty", return_value=True), \
                 patch.object(sys.stdout, "isatty", return_value=True), \
                 patch.object(app, "main", side_effect=error) as main, \
                 patch.object(app, "login", side_effect=error) as login, \
                 contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(app.UserError):
                    native.launch("claude", [])
            self.assertEqual((main.call_count, login.call_count), (1, 1))

    def test_provider_name_as_command_starts_that_cli_or_signs_a_profile_in(self):
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(Path(directory) / "private")
            store.add("claude", "work", email="work@example.com")
            with patch.dict(os.environ, {"AI_SUB_HOME": str(store.home)}), \
                 patch.object(native, "launch", return_value=5) as launch:
                self.assertEqual(app.main(["claude", "Fix it", "--permission-mode", "auto"]), 5)
                self.assertEqual(launch.call_args.args, ("claude", ["Fix it", "--permission-mode", "auto"]))
                app.main(["claude", "login", "--sso"])
                self.assertEqual(launch.call_args.args, ("claude", ["login", "--sso"]))
            with patch.dict(os.environ, {"AI_SUB_HOME": str(store.home)}), \
                 patch.object(app, "login") as login:
                app.main(["claude", "login", "work"])
            self.assertEqual(login.call_args.args[1]["name"], "work")

    def test_headless_and_admin_commands_keep_native_environment_and_never_open_store(self):
        cases = [("claude", ["-p", "Foreman worker prompt"]),
                 ("claude", ["--print", "--output-format", "stream-json", "task"]),
                 ("claude", ["mcp", "list"]),
                 ("claude", ["--version"]),
                 ("codex", ["exec", "--json", "task"]),
                 ("codex", ["mcp-server"]), ("codex", ["--help"])]
        with patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stdout, "isatty", return_value=True), \
             patch.object(app, "Store", side_effect=AssertionError("must not open registry")), \
             patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/worker/config", "ANTHROPIC_API_KEY": "synthetic-fixture"}):
            for provider, extra in cases:
                with self.subTest(provider=provider, extra=extra), \
                     patch.object(app, "binary", return_value="/native/provider"), \
                     patch.object(os, "execvpe") as execute:
                    native.launch(provider, extra)
                    self.assertEqual(execute.call_args.args[1], ["/native/provider", *extra])
                    self.assertEqual(execute.call_args.args[2], dict(os.environ))

    def test_interactive_login_repairs_selected_profile_with_handoffs_on_or_off(self):
        for automatic in (False, True):
            for extra in (["login"], ["auth", "login"],
                          ["login", "--email", "work@example.com", "--sso"]):
                with self.subTest(automatic=automatic, extra=extra), tempfile.TemporaryDirectory() as directory:
                    store = app.Store(Path(directory) / "private")
                    store.add("claude", "other", email="other@example.com")
                    profile = store.add("claude", "work", email="work@example.com")
                    with store.edit() as config:
                        config["defaults"]["claude"] = "work"
                        config["automatic"] = {"claude": {"enabled": automatic, "threshold": 90}}
                    login_result = subprocess.CompletedProcess([], 0)
                    status_result = subprocess.CompletedProcess([], 0, json.dumps({
                        "loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max",
                        "email": "work@example.com"}))
                    with patch.dict(os.environ, {"AI_SUB_HOME": str(store.home)}), \
                         patch.object(sys.stdin, "isatty", return_value=True), \
                         patch.object(sys.stdout, "isatty", return_value=True), \
                         patch.object(app, "binary", return_value="/native/claude"), \
                         patch("builtins.input", return_value="work"), \
                         patch.object(subprocess, "run", side_effect=[login_result, status_result]) as run, \
                         patch.object(handoff, "supervise", side_effect=AssertionError("must not supervise login")), \
                         contextlib.redirect_stdout(io.StringIO()):
                        # redirect_stdout replaces the stream, so keep it interactive.
                        with patch.object(sys.stdout, "isatty", return_value=True):
                            self.assertEqual(app.main(["native", "claude", "--", *extra]), 0)
                    expected = ["/native/claude", "auth", "login", "--claudeai", "--email", "work@example.com"]
                    if "--sso" in extra:
                        expected.append("--sso")
                    self.assertEqual(run.call_args_list[0].args[0], expected)
                    self.assertEqual(run.call_args_list[1].args[0], ["/native/claude", "auth", "status", "--json"])
                    for call in run.call_args_list:
                        self.assertEqual(call.kwargs["env"]["CLAUDE_CONFIG_DIR"], profile["home"])
                    self.assertEqual(store.profile("claude")["verified_email"], "work@example.com")
                    self.assertIsNone(store.profile("claude", "other")["verified_email"])
                    self.assertFalse((store.home / "pending/claude-work.json").exists())

    def test_interactive_auth_status_and_logout_use_selected_home_without_identity_check(self):
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(Path(directory) / "private")
            profile = store.add("claude", "work")
            for extra in (["auth", "status", "--json"], ["auth", "logout"], ["logout"]):
                with self.subTest(extra=extra), \
                     patch.dict(os.environ, {"AI_SUB_HOME": str(store.home), "CLAUDE_CONFIG_DIR": "/other/home",
                                             "ANTHROPIC_API_KEY": "synthetic-fixture"}), \
                     patch.object(sys.stdin, "isatty", return_value=True), \
                     patch.object(sys.stdout, "isatty", return_value=True), \
                     patch.object(app, "binary", return_value="/native/claude"), \
                     patch.object(app, "identity", side_effect=AssertionError("must not check identity")), \
                     patch.object(os, "execvpe") as execute:
                    native.launch("claude", extra)
                expected = ["auth", "logout"] if extra == ["logout"] else extra
                self.assertEqual(execute.call_args.args[1], ["/native/claude", *expected])
                env = execute.call_args.args[2]
                self.assertEqual(env["CLAUDE_CONFIG_DIR"], profile["home"])
                self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_auth_help_and_headless_auth_do_not_require_a_registered_profile(self):
        cases = [(True, ["login", "--help"], ["auth", "login", "--help"]),
                 (True, ["auth"], ["auth"]),
                 (True, ["auth", "login", "--help"], ["auth", "login", "--help"]),
                 (False, ["auth", "login"], ["auth", "login"]),
                 (False, ["auth", "status"], ["auth", "status"])]
        for interactive, extra, expected in cases:
            with self.subTest(interactive=interactive, extra=extra), \
                 patch.object(sys.stdin, "isatty", return_value=interactive), \
                 patch.object(sys.stdout, "isatty", return_value=True), \
                 patch.object(app, "Store", side_effect=AssertionError("must not open registry")), \
                 patch.object(app, "binary", return_value="/native/claude"), \
                 patch.object(os, "execvpe") as execute:
                native.launch("claude", extra)
                self.assertEqual(execute.call_args.args[1], ["/native/claude", *expected])
                self.assertEqual(execute.call_args.args[2], dict(os.environ))

    def test_redirected_streams_do_not_wrap_a_worker(self):
        for stdin, stdout in ((False, True), (True, False), (False, False)):
            with self.subTest(stdin=stdin, stdout=stdout), \
                 patch.object(sys.stdin, "isatty", return_value=stdin), \
                 patch.object(sys.stdout, "isatty", return_value=stdout):
                self.assertTrue(native.passthrough("claude", ["worker task"]))
                self.assertTrue(native.passthrough("codex", []))

    def test_prompt_separator_and_option_values_are_not_passthrough_flags(self):
        with patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stdout, "isatty", return_value=True):
            for extra in (["--", "--print"], ["--model", "--help"],
                          ["Fix auth and --print handling"], ["--permission-mode", "auto"]):
                self.assertFalse(native.passthrough("claude", extra))
            self.assertTrue(native.passthrough("claude", ["--model", "sonnet", "-p", "task"]))

    def test_unsupported_interactive_modes_fail_visibly_instead_of_silently_bypassing(self):
        with patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stdout, "isatty", return_value=True), \
             patch.object(app, "main", side_effect=app.UserError("Unsupported resume")), \
             patch.object(os, "execvpe") as execute:
            with self.assertRaisesRegex(app.UserError, "command claude"):
                native.launch("claude", ["--resume", "session-id"])
            execute.assert_not_called()

    def test_shell_functions_preserve_arguments_status_and_existing_customizations(self):
        for shell in ("zsh", "bash"):
            binary = shutil.which(shell)
            if not binary:
                continue
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as directory:
                directory = Path(directory)
                fixture = directory / "ai-sub"
                fixture.write_text(f"#!{sys.executable}\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\nsys.exit(23)\n")
                fixture.chmod(0o755)
                env = {**os.environ, "PATH": os.pathsep.join([str(directory), str(ROOT / "bin"), os.environ["PATH"]])}
                env.pop("_AI_SUB_NATIVE_ENABLED", None)
                # Source twice, verify quoted arguments survive, and propagate
                # the launcher's exit code without evaluating shell metacharacters.
                source = f"source {shlex.quote(str(ROOT / 'native.zsh'))}"
                prompt = "Fix this; $(echo must-not-run) 'quotes'\nnext line"
                result = subprocess.run([binary, "-c", source + "\n" + source + "\nclaude " + shlex.quote(prompt)],
                                        env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 23, result.stderr)
                self.assertEqual(json.loads(result.stdout), ["native", "claude", "--", prompt])
                result = subprocess.run([binary, "-c", "alias claude='echo existing'\n" + source + "\nalias claude"],
                                        env=env, text=True, capture_output=True)
                self.assertIn("existing", result.stdout)
                self.assertIn("left unchanged", result.stderr)

    def test_shell_functions_are_not_inherited_by_worker_shells(self):
        for shell in ("zsh", "bash"):
            binary = shutil.which(shell)
            if not binary:
                continue
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as directory:
                directory = Path(directory)
                fixture = directory / "claude"
                fixture.write_text("#!/bin/sh\nprintf '%s\\n' native-worker\n")
                fixture.chmod(0o755)
                env = {**os.environ, "PATH": str(directory) + os.pathsep + os.environ["PATH"]}
                env.pop("_AI_SUB_NATIVE_ENABLED", None)
                script = f"source {shlex.quote(str(ROOT / 'native.zsh'))}\n{shlex.quote(binary)} -c claude"
                result = subprocess.run([binary, "-c", script], env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "native-worker")

    def test_real_entrypoint_passes_headless_call_without_initializing_state(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            fixture = directory / "claude"
            fixture.write_text(f"#!{sys.executable}\nimport json,os,sys\n"
                               "print(json.dumps([sys.argv[1:], os.environ.get('CLAUDE_CONFIG_DIR')]))\n")
            fixture.chmod(0o755)
            state = directory / "unused-state"
            env = {**os.environ, "PATH": str(directory) + os.pathsep + os.environ["PATH"],
                   "AI_SUB_HOME": str(state), "CLAUDE_CONFIG_DIR": "/worker/config"}
            result = subprocess.run([sys.executable, str(ROOT / "scripts/ai_sub.py"),
                                     "native", "claude", "--", "-p", "worker task"],
                                    env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [["-p", "worker task"], "/worker/config"])
            self.assertFalse(state.exists())


if __name__ == "__main__":
    unittest.main()
