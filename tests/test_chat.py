import contextlib
import io
import json
import os
import pty
from pathlib import Path
import queue
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ai_sub as app
import chat
import chat_providers as providers
from conversation import Conversation, account_candidates, conversation_choices, resolve_conversation, save_run
from chat_terminal import Terminal
import handoff


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.store = app.Store(self.root / "private")
        self.claude = self.store.add("claude", "one", email="one@example.com")
        self.codex = self.store.add("codex", "two", email="two@example.com")
        self.conversation = Conversation(self.store, cwd=self.root)
        self.output = []
        self.console = chat.Console(self.store, self.conversation, "claude/one", self.output.append)
        self.addCleanup(self.console.close)

    def test_exact_account_picker_transcript_never_calls_a_model(self):
        with patch.object(self.console, "begin") as begin, patch.object(app, "identity") as identity:
            self.console.handle_input("/account")
            self.console.handle_input("claude/one")
            self.console.handle_input("exit")
        begin.assert_not_called()
        identity.assert_not_called()
        self.assertEqual(self.console.preferred, "claude/one")
        self.assertEqual(self.conversation.events(), [])
        self.assertTrue(self.console.exit_requested)

    def test_account_picker_handles_names_numbers_email_and_invalid_input_locally(self):
        with patch.object(self.console, "begin") as begin:
            for selection in ("2", "two", "two@example.com", "codex/two"):
                self.console.handle_input("accounts")
                self.console.handle_input(selection)
                self.assertEqual(self.console.preferred, "codex/two")
            self.console.handle_input("account")
            with self.assertRaises(app.UserError):
                self.console.handle_input("missing-account")
            self.assertEqual(self.console.menu, "accounts")
            self.console.handle_input("back")
            self.console.handle_input("claude/one")
        begin.assert_not_called()
        self.assertEqual(self.conversation.events(), [])

    def test_plain_exit_interrupts_busy_worker_without_becoming_a_task(self):
        self.console.worker = object()
        self.console.adapter = Mock(pending={})
        self.console.handle_input("exit")
        self.console.adapter.interrupt.assert_called_once()
        self.assertTrue(self.console.exit_requested)
        self.assertFalse(self.console.resume_requested)
        self.assertEqual(self.conversation.events(), [])
        with patch.object(self.console, "begin") as begin:
            self.console.handle_event("finished", {"safe": True, "outcome": "limited"})
        begin.assert_not_called()

    def test_selecting_account_after_error_waits_for_user_task(self):
        self.conversation.update(status="error")
        with patch.object(self.console, "begin") as begin:
            self.console.handle_input("account two")
        begin.assert_not_called()
        self.assertEqual(self.conversation.events(), [])

    def test_explicit_account_auth_failure_never_silently_uses_another_provider(self):
        with patch.object(app, "identity", side_effect=app.UserError("Signed out")) as identity, \
                patch.object(providers.Transport, "start") as start:
            self.console.submit("Fix the test")
            self.drive()
        self.assertEqual(identity.call_count, 1)
        self.assertEqual(app.profile_key(identity.call_args.args[1]), "claude/one")
        start.assert_not_called()
        self.assertTrue(any("needs sign-in" in line for line in self.output))

    def test_permissions_use_local_yes_no_and_readable_commands(self):
        adapter = providers.Codex(self.store, self.codex, self.conversation, self.console.handle_event)
        self.console.adapter = adapter
        with patch.object(adapter, "send") as send:
            adapter.permission("opaque-native-request", {"method": "item/commandExecution/requestApproval",
                               "params": {"command": "git status", "cwd": str(self.root)}})
            self.console.handle_input("y")
            self.assertEqual(send.call_args.args[0]["result"], {"decision": "accept"})
        self.assertIn("command: git status", self.output)
        self.assertNotIn("opaque-native-request", "\n".join(self.output))
        self.assertFalse(any(e["kind"] == "user" for e in self.conversation.events()))

    def test_multiple_questions_get_separate_answers(self):
        for cls, request in (
            (providers.Codex, {"method": "item/tool/requestUserInput", "params": {"questions": [
                {"id": "color", "question": "Color?", "options": [{"label": "Blue"}]},
                {"id": "size", "question": "Size?"}]}}),
            (providers.Claude, {"subtype": "can_use_tool", "tool_name": "AskUserQuestion", "input": {"questions": [
                {"question": "Color?", "options": [{"label": "Blue"}]}, {"question": "Size?"}]}})):
            adapter = cls(self.store, self.codex if cls == providers.Codex else self.claude,
                          self.conversation, self.console.handle_event)
            self.console.adapter = adapter
            with patch.object(adapter, "send") as send:
                adapter.permission("native-question", request)
                self.console.handle_input("1")
                send.assert_not_called()
                self.console.handle_input("Large")
                response = json.dumps(send.call_args.args[0])
                self.assertIn("Blue", response)
                self.assertIn("Large", response)

    def test_recent_picker_ignores_empty_launches_and_opens_with_no_model(self):
        saved = Conversation(self.store, cwd=self.root)
        saved.update(title="Fix checkout")
        saved.append("user", "Keep existing files")
        for _ in range(32):
            Conversation(self.store, cwd=self.root)
        self.assertEqual(conversation_choices(self.store, self.root)[0]["id"], saved.directory.name)
        self.assertEqual(resolve_conversation(self.store, "last", self.root), saved.directory.name)
        with patch.object(self.console, "begin") as begin:
            self.console.handle_input("resume")
            self.console.handle_input("1")
        begin.assert_not_called()
        self.assertEqual(self.console.conversation.directory, saved.directory)
        with self.assertRaisesRegex(app.UserError, "already open"):
            with saved.lock():
                pass

    def test_real_terminal_account_choice_and_plain_exit(self):
        # Exercise the installed entrypoint's terminal loop without any native
        # request. A mistaken task would fail the child immediately.
        code = """import sys
sys.path.insert(0, sys.argv[1])
import ai_sub, chat_providers
def forbidden(*args, **kwargs):
    raise AssertionError('A local account/exit command tried to call a model')
ai_sub.identity = forbidden
chat_providers.Transport.start = forbidden
raise SystemExit(ai_sub.main([]))
"""
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        env = {**os.environ, "AI_SUB_HOME": str(self.store.home)}
        process = subprocess.Popen([sys.executable, "-c", code, str(Path(app.__file__).parent)],
                                   cwd=self.root, env=env, stdin=slave, stdout=slave, stderr=slave)
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        import select
        transcript = b""
        deadline = time.monotonic() + 8
        while b"Type your task." not in transcript and time.monotonic() < deadline:
            if select.select([master], [], [], .1)[0]:
                transcript += os.read(master, 65536)
        self.assertIn(b"Type your task.", transcript)
        os.write(master, b"/account\nclaude/one\nexit\n")
        while process.poll() is None and time.monotonic() < deadline:
            if select.select([master], [], [], .1)[0]:
                transcript += os.read(master, 65536)
        process.wait(timeout=2)
        while select.select([master], [], [], 0)[0]:
            transcript += os.read(master, 65536)
        self.assertEqual(process.returncode, 0, transcript.decode(errors="replace"))
        self.assertIn(b"Selected claude/one", transcript)
        self.assertIn(b"Saved. Goodbye.", transcript)
        self.assertNotIn(b"Using codex", transcript)
        for path in (self.store.home / "conversations").glob("*/events.jsonl"):
            self.assertNotIn('"kind": "user"', path.read_text())

    def test_terminal_editing_and_multiline_paste_do_not_submit_early(self):
        terminal = Terminal(lambda: "you> ")
        with patch.object(terminal, "write"):
            for char in "exut\x1b[D\x7fi\x1b[F\n":
                terminal.key(char)
            self.assertEqual(terminal.pending, ["exit"])
            terminal.pending.clear()
            for char in "\x1b[200~first\nsecond\x1b[201~":
                terminal.key(char)
            self.assertEqual(terminal.pending, [])
            terminal.key("\n")
            self.assertEqual(terminal.pending, ["first\nsecond"])

    def drive(self, console=None):
        console = console or self.console
        deadline = time.monotonic() + 12
        while console.busy and time.monotonic() < deadline:
            try:
                kind, value = console.events.get(timeout=.1)
                console.handle_event(kind, value)
            except queue.Empty:
                pass
        self.assertFalse(console.busy, self.output)

    def test_controls_remain_local_when_all_accounts_are_exhausted(self):
        for p in (self.claude, self.codex):
            self.store.save(p, [app.window("week", 100, time.time() + 3600, 10080)], "fixture", blocked=True)
        with patch.object(app, "identity") as identity, patch.object(app, "refresh") as refresh, \
                patch.object(providers.Transport, "start") as start:
            self.console.command("/accounts")
            self.console.command("/account codex/two")
            self.console.command("/save")
            self.console.command("/exit")
        identity.assert_not_called()
        refresh.assert_not_called()
        start.assert_not_called()
        self.assertTrue(self.console.exit_requested)
        self.assertEqual(self.console.preferred, "codex/two")
        self.assertTrue(any("Log:" in line for line in self.output))

    def test_event_log_is_durable_private_and_provider_neutral(self):
        self.conversation.append("user", "Fix the bug; do not deploy")
        self.conversation.append("assistant", "Changed app.py", "claude/one")
        self.conversation.append("tool", {"tool_use_id": "edit1", "content": "Saved file"}, "claude/one")
        reopened = Conversation(self.store, self.conversation.directory.name)
        self.assertEqual(len(reopened.events()), 3)
        self.assertIn("do not deploy", reopened.prompt())
        self.assertIn("Saved file", reopened.prompt())
        self.assertEqual(stat.S_IMODE(reopened.journal.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(reopened.directory.stat().st_mode), 0o700)
        with reopened.lock(), self.assertRaisesRegex(app.UserError, "already open"):
            with self.conversation.lock():
                pass

    def test_native_transcript_save_uses_no_model_and_retains_tool_results(self):
        run = handoff.Run.create(self.store, "claude", self.root, "Do not deploy")
        run.begin(self.claude)
        session = "02024e0b-cc94-4dc4-8b67-f9b389f15e05"
        with run.edit() as state:
            state.update(session_id=session, status="rate limited; no safe checkpoint")
        projects = Path(self.claude["home"]) / "projects" / "example"
        projects.mkdir(parents=True)
        rows = [
            {"uuid": "u", "type": "user", "message": {"content": [{"type": "text", "text": "Fix checkout"}]}},
            {"uuid": "a", "type": "assistant", "message": {"content": [
                {"type": "thinking", "thinking": "private reasoning must not be copied"},
                {"type": "tool_use", "id": "t", "name": "Edit", "input": {"file_path": "app.py"}}]}},
            {"uuid": "r", "type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t", "content": "Changed app.py"}]}},
        ]
        (projects / f"{session}.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
        with patch.object(app, "identity") as identity, patch.object(app, "refresh") as refresh:
            saved = save_run(self.store, run.directory.name)
        identity.assert_not_called()
        refresh.assert_not_called()
        self.assertIn("Changed app.py", saved.prompt())
        self.assertNotIn("private reasoning", saved.journal.read_text())
        self.assertEqual(saved.read()["imported_events"], 3)
        console = chat.Console(self.store, saved, output=self.output.append)
        with self.assertRaisesRegex(app.UserError, "original native session"):
            console.submit("Continue")

    def test_incomplete_last_record_does_not_destroy_saved_history_or_future_appends(self):
        self.conversation.append("user", "Keep the files")
        with self.conversation.journal.open("ab") as stream:
            stream.write(b'{"kind":"tool","content":')
        self.assertEqual(len(self.conversation.events()), 1)
        self.conversation.append("user", "Continue")
        self.assertEqual([e["content"] for e in self.conversation.events()], ["Keep the files", "Continue"])
        saved_tail = list(self.conversation.directory.glob("partial-record-*.bin"))
        self.assertEqual(len(saved_tail), 1)
        self.assertEqual(stat.S_IMODE(saved_tail[0].stat().st_mode), 0o600)

    def test_codex_transcript_save_preserves_tool_observations_without_reasoning(self):
        run = handoff.Run.create(self.store, "codex", self.root, "Fix checkout")
        run.begin(self.codex)
        session = "02024e0b-cc94-4dc4-8b67-f9b389f15e05"
        with run.edit() as state:
            state.update(session_id=session, active=False)
        folder = Path(self.codex["home"]) / "sessions" / "2026" / "11" / "30"
        folder.mkdir(parents=True)
        rows = [{"type": "response_item", "payload": item} for item in (
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Changed app.py"}]},
            {"type": "function_call_output", "call_id": "t", "output": "Tests passed"},
            {"type": "reasoning", "summary": "private reasoning"})]
        (folder / f"rollout-{session}.jsonl").write_text("\n".join(map(json.dumps, rows)))
        saved = save_run(self.store, run.directory.name)
        self.assertEqual(saved.read()["imported_events"], 2)
        self.assertIn("Tests passed", saved.prompt())
        self.assertNotIn("private reasoning", saved.journal.read_text())

    def test_unknown_capacity_is_attemptable_but_known_exhaustion_is_not(self):
        self.assertEqual(len(account_candidates(self.store)), 2)
        self.store.save(self.claude, [app.window("week", 100, time.time() + 3600, 10080)], "fixture")
        self.store.save(self.claude, [], "fixture", error="unknown")
        self.assertEqual([app.profile_key(p) for p in account_candidates(self.store)], ["codex/two"])
        self.assertEqual(account_candidates(self.store, excluded={"codex/two"}), [])

    def test_permission_decisions_are_local_and_decline_during_stop(self):
        for cls, request in (
            (providers.Claude, {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "git status"}}),
            (providers.Codex, {"method": "item/commandExecution/requestApproval", "params": {"command": "git status"}})):
            adapter = cls(self.store, self.claude if cls == providers.Claude else self.codex,
                          self.conversation, lambda *args: None)
            with patch.object(adapter, "send") as send:
                adapter.permission("p1", request)
                adapter.answer("p1", True)
                response = send.call_args.args[0]
                self.assertIn("allow" if cls == providers.Claude else "accept", json.dumps(response))
                adapter.permission("p2", request)
                adapter.interrupt()
                self.assertIn("deny" if cls == providers.Claude else "decline", json.dumps(send.call_args.args[0]))
                self.assertEqual(adapter.pending, {})

    def test_unconfirmed_shutdown_never_starts_a_second_writer(self):
        self.console.worker = object()
        self.console.resume_requested = True
        with patch.object(self.console, "begin") as begin:
            self.console.handle_event("finished", {"safe": False, "outcome": "limited"})
        begin.assert_not_called()
        self.assertTrue(self.console.blocked)

    def test_crashed_worker_stays_blocked_until_the_person_unblocks(self):
        gone = subprocess.Popen(["true"], start_new_session=True)
        gone.wait()
        self.conversation.update(worker_pid=gone.pid, worker_stopped=False)
        console = chat.Console(self.store, self.conversation, "claude/one", self.output.append)
        self.addCleanup(console.close)
        self.assertTrue(console.blocked)
        with patch.object(chat, "source_is_active", return_value=False), \
                patch.object(console, "run_worker") as run_worker:
            with self.assertRaisesRegex(app.UserError, "type unblock"):
                console.begin()
            console.handle_input("unblock")
            self.assertFalse(console.blocked)
            self.assertIs(self.conversation.read()["worker_stopped"], True)
            self.assertEqual(self.conversation.events()[-1]["kind"], "unblocked")
            console.begin()
            console.worker.join(5)
        run_worker.assert_called_once()
        console.worker = None
        console.handle_input("unblock")
        self.assertIn("Nothing is blocked", self.output[-1])

    def test_unblock_refuses_while_the_recorded_worker_group_runs(self):
        live = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: live.poll() is None and (live.kill(), live.wait()))
        self.conversation.update(worker_pid=live.pid, worker_stopped=False)
        console = chat.Console(self.store, self.conversation, "claude/one", self.output.append)
        self.addCleanup(console.close)
        with self.assertRaisesRegex(app.UserError, "still running"):
            console.unblock()
        self.assertTrue(console.blocked)
        self.assertIs(self.conversation.read()["worker_stopped"], False)
        live.kill()
        live.wait()
        console.unblock()
        self.assertFalse(console.blocked)

    def test_codex_that_exited_before_terminal_cleanup_is_not_confirmed_stopped(self):
        exited = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, start_new_session=True)
        exited.wait()
        adapter = providers.Codex(self.store, self.codex, self.conversation, lambda *_: None)
        adapter.process, adapter.thread_id = exited, "thread-1"
        with patch.object(adapter, "request") as request:
            self.assertFalse(adapter.close())
        request.assert_not_called()
        self.assertIn("background terminals", adapter.close_reason)
        # Before any thread exists nothing could have started, so exit is clean.
        exited = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, start_new_session=True)
        exited.wait()
        adapter = providers.Codex(self.store, self.codex, self.conversation, lambda *_: None)
        adapter.process = exited
        self.assertTrue(adapter.close())

    def test_codex_running_at_close_always_checks_its_terminals(self):
        exited = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, start_new_session=True)
        exited.wait()
        adapter = providers.Codex(self.store, self.codex, self.conversation, lambda *_: None)
        adapter.process, adapter.thread_id = exited, "thread-1"
        # Alive at the status read, gone a moment later: the cleanup must still run.
        with patch.object(exited, "poll", side_effect=[None] + [0] * 10), \
                patch.object(adapter, "request", return_value={}) as request:
            adapter.close()
        self.assertIn("thread/backgroundTerminals/list", [c.args[0] for c in request.call_args_list])

    def test_dead_supervisor_with_a_live_native_child_is_still_active(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        live = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: live.poll() is None and (live.kill(), live.wait()))
        run = self.root / "run.json"
        self.conversation.update(source_run=str(run))
        app.write_json(run, {"active": True, "supervisor_pid": dead.pid, "child_pid": live.pid})
        self.assertTrue(chat.source_is_active(self.conversation))
        live.kill()
        live.wait()
        self.assertFalse(chat.source_is_active(self.conversation))
        app.write_json(run, {"active": True, "supervisor_pid": dead.pid})
        self.assertFalse(chat.source_is_active(self.conversation))
        app.write_json(run, {"active": True})
        self.assertTrue(chat.source_is_active(self.conversation))

    def test_stop_during_limited_cleanup_does_not_start_another_account(self):
        self.console.worker = object()
        self.console.stop()
        with patch.object(self.console, "begin") as begin:
            self.console.handle_event("finished", {"safe": True, "outcome": "limited"})
        begin.assert_not_called()
        # A deliberate account switch still continues after its stop.
        self.console.worker = object()
        self.console.resume_requested = True
        self.console.stop()
        with patch.object(self.console, "begin") as begin:
            self.console.handle_event("finished", {"safe": True, "outcome": "limited"})
        begin.assert_called_once()

    def test_shutdown_closes_only_the_worker_owned_helper_group(self):
        adapter = providers.Transport(self.store, self.claude, self.conversation, lambda *_: None)
        adapter.start([sys.executable, "-c", "import subprocess,sys; "
            "subprocess.Popen(['sleep','30'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
            "print('{}',flush=True); sys.stdin.read()"])
        self.assertEqual(adapter.receive(time.monotonic() + 5), {})
        self.assertTrue(adapter.close())

    def test_output_cannot_inject_terminal_controls(self):
        self.assertEqual(chat.display("hi\x1b[2J there\x1b]0;fake title\x07"), "hi there")

    def fake_cli(self, exhausted, all_exhausted=False):
        fake = self.root / "native"
        fake.write_text("#!" + sys.executable + "\n" + '''
import json, os, pathlib, sys
root = pathlib.Path.cwd()
account = os.environ['AI_SUB_PROFILE']
provider = account.split('/')[0]
limited = ALL_EXHAUSTED or account == EXHAUSTED
def send(value):
    print(json.dumps(value), flush=True)
def record(text):
    with (root / 'order.txt').open('a') as f: f.write(text + '\\n')
record('started ' + account)
assert '--dangerously-skip-permissions' not in sys.argv
def prompt_seen(prompt):
    assert 'Do not deploy' in prompt
    if not limited:
        assert 'Changed app.py' in prompt
        assert 'exited ' + EXHAUSTED in (root / 'order.txt').read_text()
        assert (root / 'app.py').read_text() == 'keep this edit'
        (root / 'continued.txt').write_text(account)
for line in sys.stdin:
    msg = json.loads(line)
    if provider == 'claude':
        if msg.get('type') == 'control_request':
            send({'type':'control_response', 'response':{'subtype':'success', 'request_id':msg['request_id'], 'response':{}}})
        elif msg.get('type') == 'user':
            prompt_seen(msg['message']['content'])
            if limited:
                (root / 'app.py').write_text('keep this edit')
                send({'type':'assistant','message':{'content':[{'type':'text','text':'Changed app.py'}]}})
                send({'type':'assistant','error':'rate_limit','message':{'content':[]}})
                send({'type':'result','is_error':True,'errors':['rate_limit']})
            else:
                send({'type':'assistant','message':{'content':[{'type':'text','text':'Continued successfully'}]}})
                send({'type':'result','is_error':False})
    else:
        method = msg.get('method')
        if method == 'initialize': send({'id':msg['id'],'result':{}})
        elif method == 'thread/start':
            assert msg['params']['sandbox'] == 'workspace-write'
            assert msg['params']['approvalPolicy'] == 'on-request'
            send({'id':msg['id'],'result':{'thread':{'id':'thread-1'}}})
        elif method == 'turn/start':
            prompt_seen(msg['params']['input'][0]['text'])
            send({'id':msg['id'],'result':{'turn':{'id':'turn-1'}}})
            if limited:
                (root / 'app.py').write_text('keep this edit')
                send({'method':'item/completed','params':{'item':{'type':'agentMessage','id':'m1','text':'Changed app.py'}}})
                send({'method':'turn/completed','params':{'threadId':'thread-1','turn':{'status':'failed','error':{'codexErrorInfo':'usageLimitExceeded'}}}})
            else:
                send({'method':'item/completed','params':{'item':{'type':'agentMessage','id':'m1','text':'Continued successfully'}}})
                send({'method':'turn/completed','params':{'threadId':'thread-1','turn':{'status':'completed'}}})
        elif method == 'thread/backgroundTerminals/clean': send({'id':msg['id'],'result':{}})
        elif method == 'thread/backgroundTerminals/list': send({'id':msg['id'],'result':{'data':[],'nextCursor':None}})
record('exited ' + account)
'''.replace("ALL_EXHAUSTED", repr(all_exhausted)).replace("EXHAUSTED", repr(exhausted)))
        fake.chmod(0o700)
        return fake

    def exercise_rotation(self, source, all_exhausted=False):
        fake = self.fake_cli(source, all_exhausted)
        self.console.preferred = source
        with patch.object(app, "binary", return_value=str(fake)), patch.object(app, "identity"), \
                patch.object(app, "refresh") as refresh:
            self.console.submit("Fix the bug. Do not deploy")
            self.drive()
            refresh.assert_not_called()
        order = (self.root / "order.txt").read_text().splitlines()
        target = "codex/two" if source == "claude/one" else "claude/one"
        self.assertEqual(order, [f"started {source}", f"exited {source}", f"started {target}", f"exited {target}"])
        self.assertIn("Changed app.py", self.conversation.journal.read_text())
        self.assertEqual(self.conversation.read()["status"], "no account available" if all_exhausted else "complete")
        if not all_exhausted:
            self.assertEqual((self.root / "continued.txt").read_text(), target)

    def test_a_limited_conversation_never_rotates_outside_its_accounts(self):
        fake = self.fake_cli("claude/one")
        self.conversation.update(allowed_accounts=["claude/one"])
        self.console.preferred, self.console.explicit_account = "claude/one", False
        with patch.object(app, "binary", return_value=str(fake)), patch.object(app, "identity"), \
                patch.object(app, "refresh"):
            self.console.submit("Fix the bug. Do not deploy")
            self.drive()
        order = (self.root / "order.txt").read_text().splitlines()
        self.assertEqual(order, ["started claude/one", "exited claude/one"])
        self.assertEqual(self.conversation.read()["status"], "no account available")
        self.assertTrue(any("this conversation's limit (claude/one)" in line for line in self.output))

    def test_recovering_a_limited_run_keeps_its_limit(self):
        run = handoff.Run.create(self.store, "claude", self.root, "Do not deploy")
        run.begin(self.claude)
        with run.edit() as state:
            state["allowed_profiles"] = ["claude/one"]
        saved = save_run(self.store, run.directory.name)
        self.assertEqual(saved.read()["allowed_accounts"], ["claude/one"])
        plain = handoff.Run.create(self.store, "claude", self.root, "Do not deploy")
        plain.begin(self.claude)
        self.assertNotIn("allowed_accounts", save_run(self.store, plain.directory.name).read())

    def test_claude_exhaustion_continues_in_codex_without_outgoing_model_checkpoint(self):
        self.exercise_rotation("claude/one")

    def test_codex_exhaustion_continues_in_claude_without_outgoing_model_checkpoint(self):
        self.exercise_rotation("codex/two")

    def test_all_accounts_exhausted_are_attempted_once_then_controls_stay_local(self):
        self.exercise_rotation("claude/one", all_exhausted=True)
        with patch.object(app, "identity") as identity:
            self.console.command("/save")
            self.console.command("/exit")
        identity.assert_not_called()


if __name__ == "__main__":
    unittest.main()
