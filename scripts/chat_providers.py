"""Native subscription transports for the local console; controls never call a model."""
from __future__ import annotations

import contextlib
import json
import os
import queue
import signal
import subprocess
import threading
import time
import uuid

import ai_sub as app
from conversation import claude_content


class Transport:
    def __init__(self, store, profile, conversation, emit):
        self.store, self.profile, self.conversation, self.emit = store, profile, conversation, emit
        self.account = app.profile_key(profile)
        self.messages = queue.Queue()
        self.write_lock = threading.Lock()
        self.process = None
        self.pending = {}
        self.stopping = threading.Event()
        self.stop_time = None
        self.limited = False
        self.tasks = set()
        self.outcome = None
        self.close_reason = None
        # Set by close() when native tasks or terminals were left unresolved: a
        # vanished worker process group is then no proof the work has stopped.
        self.cleanup_unresolved = False

    def record(self, kind, content):
        self.conversation.append(kind, content, self.account)
        self.emit(kind, content)

    def start(self, command, extra_env=None):
        env = app.cli_env(self.store, self.profile)
        for key in app.SESSION_ENV:
            env.pop(key, None)
        env.update(extra_env or {})
        self.process = subprocess.Popen(command, cwd=self.conversation.read()["cwd"], env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, start_new_session=True)
        self.conversation.update(worker_pid=self.process.pid, worker_stopped=False, worker_tasks_unresolved=False)
        def read():
            try:
                for line in self.process.stdout:
                    try:
                        message = json.loads(line)
                        if isinstance(message, dict):
                            self.messages.put(message)
                    except ValueError:
                        continue
            finally:
                self.messages.put(None)
        threading.Thread(target=read, daemon=True).start()

    def send(self, message):
        with self.write_lock:
            if not self.process or self.process.poll() is not None:
                return False
            try:
                self.process.stdin.write(json.dumps(message) + "\n")
                self.process.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

    def receive(self, deadline=None, closing=False):
        while True:
            if deadline and time.monotonic() > deadline:
                raise app.UserError("The native control request timed out. Conversation saved locally.")
            if not closing and self.stop_time and time.monotonic() - self.stop_time > 10:
                raise app.UserError("Stopping the native worker; conversation saved locally.")
            try:
                message = self.messages.get(timeout=.2)
            except queue.Empty:
                continue
            if message is None:
                raise app.UserError("The native worker exited. Conversation saved locally.")
            return message

    def permission(self, identifier, request):
        self.pending[str(identifier)] = (identifier, request)
        self.emit("permission", {"id": str(identifier), "request": request})

    def answer(self, identifier, allow=False, text=None):
        item = self.pending.pop(identifier, None)
        if not item:
            raise app.UserError("That permission request is no longer pending.")
        self.record("approval", {"id": identifier, "allowed": allow, "answer": text})
        self.respond(item[0], item[1], allow, text)

    def interrupt(self):
        self.stopping.set()
        self.stop_time = self.stop_time or time.monotonic()
        for identifier in list(self.pending):
            with contextlib.suppress(app.UserError):
                self.answer(identifier, False)

    def close(self):
        """Close only our own worker. No successor starts until it is confirmed gone."""
        if not self.process:
            return True
        if self.process.poll() is None:
            with contextlib.suppress(OSError, ValueError):
                self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.close_reason = "Native worker did not exit after a local stop request."
                    self.cleanup_unresolved = bool(self.tasks)
                    return False
        # The native worker has exited. Close any helper processes in the new
        # process group we created for it (MCP servers can otherwise outlive it).
        # This never addresses the user's shell, another session or a detached PID.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.process.pid, signal.SIGTERM)
        # A still-live child in that owned group must settle before replacement.
        deadline, safe = time.monotonic() + 3, False
        while True:
            try:
                os.killpg(self.process.pid, 0)
            except ProcessLookupError:
                safe = True
                break
            except PermissionError:
                self.close_reason = "Could not inspect the native worker's process group."
                break
            if time.monotonic() >= deadline:
                self.close_reason = "Native worker subprocesses have not finished exiting."
                break
            time.sleep(.05)
        for stream in (self.process.stdin, self.process.stdout):
            with contextlib.suppress(OSError, ValueError):
                stream.close()
        self.cleanup_unresolved = bool(self.tasks)
        return safe and not self.tasks


class Claude(Transport):
    def control(self, request, wait=True, closing=False):
        identifier = uuid.uuid4().hex
        self.send({"type": "control_request", "request_id": identifier, "request": request})
        if not wait:
            return
        deadline = time.monotonic() + 30
        while True:
            message = self.receive(deadline, closing)
            if message.get("type") == "control_response" and message.get("response", {}).get("request_id") == identifier:
                response = message["response"]
                if response.get("subtype") == "error":
                    raise app.UserError("Claude refused a local control request. Conversation saved.")
                return response.get("response", {})
            self.handle(message)

    def reply(self, identifier, response):
        self.send({"type": "control_response", "response": {
            "subtype": "success", "request_id": identifier, "response": response}})

    def respond(self, identifier, request, allow, text):
        original = request.get("input", {})
        if request.get("tool_name") == "AskUserQuestion" and text is not None:
            answers = text if isinstance(text, dict) else {q.get("question", ""): text for q in original.get("questions", [])}
            self.reply(identifier, {"behavior": "allow", "updatedInput": {**original, "answers": answers}})
        else:
            self.reply(identifier, {"behavior": "allow", "updatedInput": original} if allow else
                       {"behavior": "deny", "message": "Declined locally by the user."})

    def handle(self, message):
        kind = message.get("type")
        if kind == "control_request":
            request, identifier = message["request"], message["request_id"]
            if request.get("subtype") == "hook_callback":
                payload = request.get("input", {})
                if payload.get("hook_event_name") == "PreToolUse" and (
                        payload.get("tool_name") in ("CronCreate", "ScheduleWakeup")
                        or (payload.get("tool_input") or {}).get("run_in_background")):
                    self.reply(identifier, {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                        "permissionDecision": "deny", "permissionDecisionReason":
                        "Keep work in the foreground in ai-sub chat; retry without a background task or scheduled wakeup."}})
                    return None
                # Registry snapshots supplement SDK task lifecycle events. Never use an
                # empty snapshot to discard foreground agents not in that registry.
                for task in payload.get("background_tasks") or []:
                    if task.get("id"):
                        self.tasks.add(task["id"])
                self.reply(identifier, {})
            elif request.get("subtype") == "can_use_tool":
                if self.stopping.is_set():
                    self.respond(identifier, request, False, None)
                else:
                    self.permission(identifier, request)
            else:
                self.send({"type": "control_response", "response": {"subtype": "error",
                    "request_id": identifier, "error": "This control request is not supported by ai-sub."}})
        elif kind == "control_cancel_request":
            self.pending.pop(str(message.get("request_id")), None)
        elif kind in ("assistant", "user"):
            for entry_kind, content in claude_content(message):
                self.record(entry_kind, content)
            if message.get("error") in ("rate_limit", "rate_limit_error"):
                self.limited = True
        elif kind == "rate_limit_event":
            windows, blocked = app.probe_windows(json.dumps(message))
            if windows or blocked:
                self.store.save(self.profile, windows, "claude-chat", blocked=blocked)
            self.limited |= bool(blocked)
        elif kind == "system":
            subtype, task = message.get("subtype"), message.get("task_id")
            if subtype == "init":
                self.conversation.update(native_session=message.get("session_id"))
            elif subtype == "task_started" and task:
                self.tasks.add(task)
            elif subtype == "task_notification" and task:
                self.tasks.discard(task)
            elif subtype == "task_updated" and (message.get("patch") or {}).get("status") in ("completed", "failed", "stopped"):
                self.tasks.discard(task)
        elif kind == "result":
            if message.get("is_error"):
                errors = " ".join(str(e) for e in message.get("errors", []))
                self.limited |= any(marker in errors.lower() for marker in
                                    ("rate_limit", "rate limit", "hit your limit", "usage limit"))
            self.outcome = "limited" if self.limited and message.get("is_error") else "error" if message.get("is_error") else "complete"
            return self.outcome
        return None

    def open(self):
        self.start([app.binary("claude"), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--permission-mode", "manual", "--permission-prompt-tool", "stdio"],
            {"CLAUDE_CODE_ENTRYPOINT": "sdk-py", "CLAUDE_CODE_SDK_READS_SESSION_STATE": "1"})
        self.control({"subtype": "initialize", "hooks": {
            event: [{"hookCallbackIds": ["ai-sub-observe"]}] for event in ("PreToolUse", "Stop", "StopFailure")}})

    def run(self, prompt):
        self.open()
        if self.stopping.is_set():
            return "interrupted"
        self.send({"type": "user", "message": {"role": "user", "content": prompt},
                   "parent_tool_use_id": None, "session_id": "", "client_composed": True})
        while True:
            outcome = self.handle(self.receive())
            if outcome:
                return "interrupted" if self.stopping.is_set() else outcome

    def interrupt(self):
        super().interrupt()
        if self.process:
            self.control({"subtype": "interrupt"}, wait=False)

    def close(self):
        if self.process and self.process.poll() is None:
            if self.tasks:
                self.record("interrupted", {"stopping_native_tasks": sorted(self.tasks)})
            for task in list(self.tasks):
                try:
                    self.control({"subtype": "stop_task", "task_id": task}, closing=True)
                except app.UserError:
                    break
            deadline = time.monotonic() + 5
            while self.tasks and time.monotonic() < deadline:
                try:
                    self.handle(self.receive(deadline, closing=True))
                except app.UserError:
                    break
        return super().close()


class Codex(Transport):
    def __init__(self, *args):
        super().__init__(*args)
        self.thread_id = self.turn_id = None
        self.child_threads = set()
        self.items = {}

    def request(self, method, params, wait=True, closing=False):
        identifier = uuid.uuid4().hex
        self.send({"id": identifier, "method": method, "params": params})
        if not wait:
            return
        deadline = time.monotonic() + 30
        while True:
            message = self.receive(deadline, closing)
            if message.get("id") == identifier:
                if "error" in message:
                    raise app.UserError(f"Codex refused {method}; conversation saved locally.")
                return message.get("result", {})
            self.handle(message)

    def respond(self, identifier, request, allow, text):
        method, params = request["method"], request.get("params", {})
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            result = {"decision": "accept" if allow else "decline"}
        elif method == "item/permissions/requestApproval":
            result = {"permissions": params.get("permissions", {}) if allow else {}, "scope": "turn"}
        elif method in ("item/tool/requestUserInput", "tool/requestUserInput"):
            result = {"answers": {q["id"]: {"answers": [text.get(q["id"], "Declined by user") if isinstance(text, dict)
                                                       else text or "Declined by user"]} for q in params.get("questions", [])}}
        else:
            self.send({"id": identifier, "error": {"code": -32601, "message": "Unsupported local control request"}})
            return
        self.send({"id": identifier, "result": result})

    def handle(self, message):
        method, params = message.get("method"), message.get("params", {})
        if method and "id" in message:
            if self.stopping.is_set():
                self.respond(message["id"], message, False, None)
            else:
                review = self.items.get(params.get("itemId"))
                self.permission(message["id"], {**message, **({"review": review} if review else {})})
        elif method == "serverRequest/resolved":
            self.pending.pop(str(params.get("requestId")), None)
        elif method in ("item/started", "item/completed"):
            item = params.get("item", {})
            if item.get("id"):
                if method == "item/started":
                    self.items[item["id"]] = item
                else:
                    self.items.pop(item["id"], None)
            kind = item.get("type")
            if kind == "agentMessage" and method == "item/completed":
                self.record("assistant", item.get("text", ""))
            elif kind in ("commandExecution", "fileChange", "mcpToolCall", "webSearch", "collabAgentToolCall"):
                # Reasoning, credentials and unrelated account metadata are never logged.
                self.record("tool", {"event": method, **item})
                if kind == "collabAgentToolCall":
                    self.child_threads.update(item.get("receiverThreadIds", []))
        elif method == "turn/started":
            self.turn_id = params.get("turn", {}).get("id")
        elif method == "error":
            self.limited |= (params.get("error") or {}).get("codexErrorInfo") == "usageLimitExceeded"
        elif method == "account/rateLimits/updated":
            windows, blocked = app.codex_windows(params)
            if windows or blocked:
                self.store.save(self.profile, windows, "codex-chat", blocked=blocked)
        elif method == "turn/completed" and params.get("threadId") == self.thread_id:
            turn = params.get("turn", {})
            self.limited |= (turn.get("error") or {}).get("codexErrorInfo") == "usageLimitExceeded"
            if turn.get("status") == "failed":
                self.outcome = "limited" if self.limited else "error"
            else:
                self.outcome = "interrupted" if turn.get("status") == "interrupted" else "complete"
            return self.outcome
        return None

    def open(self):
        self.start([app.binary("codex"), "app-server", "--stdio"])
        self.request("initialize", {"clientInfo": {"name": "ai_sub_chat", "version": "1.0.0"},
                                    "capabilities": {"experimentalApi": True}})
        self.send({"method": "initialized", "params": {}})
        result = self.request("thread/start", {"cwd": self.conversation.read()["cwd"],
                             "sandbox": "workspace-write", "approvalPolicy": "on-request"})
        self.thread_id = result["thread"]["id"]
        self.conversation.update(native_session=self.thread_id)

    def run(self, prompt):
        self.open()
        if self.stopping.is_set():
            return "interrupted"
        result = self.request("turn/start", {"threadId": self.thread_id,
                              "input": [{"type": "text", "text": prompt}]})
        self.turn_id = result["turn"]["id"]
        if self.stopping.is_set():
            self.interrupt()
        if self.outcome:
            return self.outcome
        while True:
            outcome = self.handle(self.receive())
            if outcome:
                return "interrupted" if self.stopping.is_set() else outcome

    def interrupt(self):
        super().interrupt()
        if self.thread_id and self.turn_id:
            self.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id}, wait=False)

    def close(self):
        clean = True
        if self.process and self.process.poll() is None and self.thread_id:
            for thread in {self.thread_id, *self.child_threads}:
                try:
                    self.request("thread/backgroundTerminals/clean", {"threadId": thread}, closing=True)
                    terminals = self.request("thread/backgroundTerminals/list", {"threadId": thread}, closing=True)
                    if terminals.get("data") or terminals.get("nextCursor"):
                        clean = False
                except app.UserError as exc:
                    self.close_reason = str(exc)
                    clean = False
        stopped = super().close()
        self.cleanup_unresolved = self.cleanup_unresolved or not clean
        return stopped and clean


ADAPTERS = {"claude": Claude, "codex": Codex}
