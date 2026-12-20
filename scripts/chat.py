"""One local terminal conversation across subscription accounts and providers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading

import ai_sub as app
from chat_providers import ADAPTERS
from chat_terminal import Terminal
from conversation import (Conversation, account_candidates, conversation_choices,
                          conversation_label, resolve_conversation, save_run)

HELP = """Just type your task. Everything is saved automatically.
  accounts     Choose an account by number, name, or email
  auto         Let ai-sub choose an account
  resume       Open a saved conversation
  new          Start a new conversation in this project
  recover      Save a conversation from an older native session
  stop         Stop the current task (Ctrl-C also works)
  unblock      After a crash or unconfirmed stop: continue once nothing old still runs
  exit         Save and exit (Ctrl-D also works)
  save         Show where this conversation is saved
  help         Show these commands
Slashes are optional. Account choices and exit commands never go to a model.
When a tool needs permission, type y or n. Answer questions directly."""


def display(value):
    # Provider output is text, never terminal escape sequences or OSC commands.
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = re.sub(r"\x1b\][^\x07]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


def worker_alive(conversation):
    """The recorded worker's own process group still exists (or cannot be checked)."""
    pid = conversation.read().get("worker_pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        os.killpg(pid, 0)  # The worker starts as a session leader: its pid is its group id.
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def source_is_active(conversation):
    path = conversation.read().get("source_run")
    if not path:
        return False
    state = app.read_json(path, {})
    if not state.get("active"):
        return False
    # A killed supervisor can leave its native child running: check both.
    for key in ("supervisor_pid", "child_pid"):
        pid = state.get(key)
        if pid is None and key == "child_pid":
            continue
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            continue
        except (PermissionError, TypeError):
            return True
    return False


class Console:
    def __init__(self, store, conversation, preferred=None, output=print):
        self.store, self.conversation, self.output = store, conversation, output
        self.preferred = preferred or conversation.read().get("preferred_account")
        self.events = queue.Queue()
        self.adapter = None
        self.worker = None
        self.exit_requested = False
        self.resume_requested = False
        self.stopping = threading.Event()
        self.attempted = set()
        self.accounts = []
        self.blocked = conversation.read().get("worker_stopped") is False
        self.menu = None
        self.choices = []
        self.approvals = {}
        self.next_approval = 1
        self.lease = None
        self.explicit_account = self.preferred is not None

    @property
    def busy(self):
        return self.worker is not None

    def say(self, text):
        self.output(display(text))

    def close(self):
        if self.lease:
            self.lease.__exit__(None, None, None)
            self.lease = None

    def take_ownership(self):
        lease = self.conversation.lock()
        lease.__enter__()
        self.lease = lease

    def prompt_label(self):
        if self.menu == "accounts":
            return "Account> "
        if self.menu in ("conversations", "recover"):
            return "Choose> "
        if self.live_approvals():
            return "Reply> "
        return "you> "

    def welcome(self, recent=True):
        state = self.conversation.read()
        title = state.get("title") or ("Recovered conversation" if state.get("source_run") else "New conversation")
        self.say(f"\nai-sub · {Path(state['cwd']).name}\n{title} · saved automatically")
        self.say("Type your task.  accounts · resume · new · help · exit")
        if recent:
            self.choices = [s for s in conversation_choices(self.store, state["cwd"], state["id"])
                            if s["cwd"] == state["cwd"]][:5]
            if self.choices:
                self.menu = "home"
                self.say("\nRecent work — enter a number to reopen, or type a new task:")
                for number, choice in enumerate(self.choices, 1):
                    self.say(f"  {number}. {conversation_label(choice)}")

    def account_list(self):
        self.accounts = sorted(self.store.config()["profiles"])
        self.menu = "accounts"
        self.say("\nChoose an account:")
        for number, key in enumerate(self.accounts, 1):
            profile = self.store.profile(*key.split("/", 1))
            sample = self.store.latest(profile)
            freshness = app.freshness(sample)
            usage = "usage not current"
            if freshness == "fresh":
                windows = []
                for window in sample["windows"]:
                    minutes = window.get("minutes")
                    label = "weekly" if minutes == 10080 else f"{minutes / 60:g}h" if minutes else "usage"
                    windows.append(f"{label} {window['used']:g}% used")
                usage = ", ".join(windows)
            if (sample or {}).get("blocked"):
                usage += "; limit reported"
            elif not (profile.get("verified_email") or profile.get("email")):
                usage += "; needs sign-in"
            selected = " · selected" if key == self.preferred else ""
            self.say(f"  {number}. {profile['name']} ({profile['provider'].title()}) · "
                     f"{profile.get('email') or profile.get('verified_email') or 'not signed in'} · {usage}{selected}")
        self.say("Enter a number, account name, or email. Type auto for automatic selection, or back to cancel.")

    def resolve_account(self, value):
        profiles = self.store.config()["profiles"]
        if value.isdigit():
            keys = self.accounts or sorted(profiles)
            index = int(value) - 1
            if 0 <= index < len(keys) and keys[index] in profiles:
                return keys[index]
        matches = [key for key, p in profiles.items() if value.casefold() in
                   {key.casefold(), p["name"].casefold(), (p.get("email") or "").casefold(),
                    (p.get("verified_email") or "").casefold()}]
        if len(matches) == 1:
            return matches[0]
        raise app.UserError("Choose a number from the account list; that name is missing or ambiguous.")

    def conversation_list(self):
        self.choices = conversation_choices(self.store, self.conversation.read()["cwd"], self.conversation.directory.name)
        self.menu = "conversations"
        self.say("\nSaved conversations:")
        for number, state in enumerate(self.choices, 1):
            self.say(f"  {number}. {conversation_label(state)}")
        self.say("Enter a number to reopen, or back to cancel." if self.choices else "No other saved conversations. Type new or back.")

    def recovery_list(self):
        paths = sorted((self.store.home / "runs").glob("*/run.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        self.choices = [app.read_json(p) for p in paths[:20]]
        cwd = self.conversation.read()["cwd"]
        self.choices.sort(key=lambda s: s["cwd"] != cwd)
        self.menu = "recover"
        self.say("\nOlder native sessions — saving these uses no model tokens:")
        for number, state in enumerate(self.choices, 1):
            self.say(f"  {number}. {Path(state['cwd']).name} · {state.get('profile', state['provider'])} · {state['status']}")
        self.say("Enter a number to save and open, or back to cancel.")

    def open_conversation(self, conversation):
        if self.busy:
            raise app.UserError("Type stop before opening another conversation.")
        lease = conversation.lock()
        lease.__enter__()
        self.close()
        self.lease, self.conversation = lease, conversation
        self.preferred = conversation.read().get("preferred_account")
        self.explicit_account = self.preferred is not None
        self.blocked = conversation.read().get("worker_stopped") is False
        self.attempted.clear()
        self.menu, self.choices, self.approvals = None, [], {}
        self.welcome(recent=False)
        messages = [e for e in conversation.events() if e["kind"] == "assistant" and isinstance(e["content"], str)]
        if messages:
            self.say("\nLast response:\n" + messages[-1]["content"][:1200])
        if source_is_active(conversation):
            self.say("The original native session is still open. Its history is saved here; exit it before continuing work.")
        self.say("Type your next message, or continue to pick up unfinished work.")

    def live_approvals(self):
        if not self.adapter:
            return {}
        return {number: value for number, value in list(self.approvals.items()) if value["id"] in self.adapter.pending}

    def answer_approval(self, selection="", allow=False, text=None):
        pending = self.live_approvals()
        number = int(selection) if selection.isdigit() else next(iter(pending), None)
        if number not in pending:
            raise app.UserError("No matching permission request is waiting.")
        value = pending[number]
        if value.get("questions") and text is not None:
            question = value["questions"][len(value["answers"])]
            options = question.get("options", [])
            if text.isdigit() and 0 < int(text) <= len(options):
                text = options[int(text) - 1]["label"]
            value["answers"][question.get("id", question.get("question", ""))] = text
            if len(value["answers"]) < len(value["questions"]):
                self.show_question(value)
                return
            text = value["answers"]
        elif value.get("questions") and allow:
            raise app.UserError("Type an answer to the question.")
        self.adapter.answer(value["id"], allow, text)
        self.approvals.pop(number, None)
        self.say("Approved." if allow else "Answer sent." if text is not None else "Declined.")

    def handle_input(self, line):
        text = line.strip()
        if not text:
            if self.menu:
                self.menu = None
            return
        # Recognize controls before menus, questions and the busy check. In particular,
        # neither `exit` nor a provider/account key may ever be sent as a model task.
        word, _, argument = text.partition(" ")
        aliases = {"exit", "quit", "stop", "cancel", "help", "save", "accounts", "account", "switch",
                   "auto", "resume", "chats", "new", "recover", "back", "approve", "deny", "answer", "unblock"}
        if text.startswith("/"):
            self.command(text)
            return
        if word.lower() in aliases and (not argument or word.lower() in ("account", "switch", "resume", "approve", "deny", "answer")):
            self.command("/" + word.lower() + (" " + argument if argument else ""))
            return
        if text in self.store.config()["profiles"] or re.fullmatch(r"(?:claude|codex)/\S+", text):
            self.command("/account " + text)
            return
        if self.menu == "accounts":
            self.command("/account " + text)
            return
        if self.menu in ("conversations", "recover", "home") and text.isdigit():
            index = int(text) - 1
            if not 0 <= index < len(self.choices):
                raise app.UserError("Choose one of the numbers shown, or type back.")
            if self.busy:
                raise app.UserError("Type stop before opening another conversation.")
            choice = self.choices[index]
            saved = save_run(self.store, choice["id"]) if self.menu == "recover" else Conversation(self.store, choice["id"])
            self.open_conversation(saved)
            return
        if self.menu in ("conversations", "recover"):
            raise app.UserError("Choose a number, or type back to return to your conversation.")
        pending = self.live_approvals()
        if pending:
            active = next(iter(pending.values()))
            if active.get("question"):
                self.answer_approval(text=text)
            elif text.casefold() in ("y", "yes", "n", "no"):
                self.answer_approval(allow=text.casefold() in ("y", "yes"))
            else:
                raise app.UserError("Type y to approve, n to decline, or exit to leave.")
            return
        self.menu = None
        self.submit(line)

    def command(self, line):
        name, _, argument = line.strip().partition(" ")
        argument = argument.strip()
        name = {"/switch": "/account", "/cancel": "/stop", "/chats": "/resume"}.get(name.lower(), name.lower())
        if name in ("/exit", "/quit"):
            self.exit_requested = True
            self.resume_requested = False
            self.stop()
            self.menu = None
            self.say("Saved. Stopping the current task before exiting." if self.busy else "Saved. Goodbye.")
        elif name == "/save":
            self.say(f"Saved automatically. Reopen with ai-sub resume.\nLog: {self.conversation.journal}")
        elif name == "/accounts":
            self.account_list()
        elif name in ("/account", "/auto"):
            if name == "/auto":
                selected = None
            else:
                if not argument:
                    self.account_list()
                    return
                selected = self.resolve_account(argument)
            self.preferred = selected
            self.explicit_account = selected is not None
            self.attempted.clear()
            self.menu = None
            self.conversation.update(preferred_account=selected)
            self.say(f"Selected {selected}. Type your task when ready." if selected else "Automatic account selection enabled.")
            if self.busy:
                self.resume_requested = True
                self.stop()
        elif name == "/stop":
            self.resume_requested = False
            self.stop()
            self.menu = None
        elif name == "/unblock":
            self.unblock()
        elif name == "/back":
            self.menu = None
            self.say("Back to your conversation.")
        elif name == "/resume":
            if argument:
                identifier = resolve_conversation(self.store, argument, self.conversation.read()["cwd"])
                self.open_conversation(Conversation(self.store, identifier))
            else:
                self.conversation_list()
        elif name == "/recover":
            self.recovery_list()
        elif name == "/new":
            if self.busy:
                raise app.UserError("Type stop before starting a new conversation.")
            self.open_conversation(Conversation(self.store, cwd=self.conversation.read()["cwd"]))
        elif name in ("/approve", "/deny", "/answer"):
            identifier, _, answer = argument.partition(" ")
            if name == "/answer" and not identifier.isdigit():
                identifier, answer = "", argument
            self.answer_approval(identifier, name == "/approve", answer if name == "/answer" else None)
        elif name == "/help":
            self.say(HELP)
        else:
            raise app.UserError("Unknown local command. Use /help.")

    def unblock(self):
        """A person, not a guess, clears a worker whose shutdown was never confirmed.

        Native tasks and background terminals can outlive the worker's process
        group, so nothing clears this automatically; a still-running group refuses.
        """
        if self.busy:
            raise app.UserError("A task is running. Type stop first.")
        if not self.blocked:
            self.say("Nothing is blocked; type your task.")
            return
        if worker_alive(self.conversation):
            pid = self.conversation.read().get("worker_pid")
            raise app.UserError(f"The previous worker (process group {pid}) is still running. "
                                "Stop it, then type unblock again. The conversation is saved.")
        self.conversation.update(worker_stopped=True)
        self.conversation.append("unblocked", {"by": "user", "worker_pid": self.conversation.read().get("worker_pid")})
        self.blocked = False
        self.say("Unblocked. Type your task; the next worker will check unfinished operations before retrying.")

    def stop(self):
        self.stopping.set()
        if self.adapter:
            self.adapter.interrupt()
        if self.busy:
            self.say("Stopping the worker locally; conversation is already saved.")

    def submit(self, text):
        if self.busy:
            raise app.UserError("A task is running. Type stop to redirect it, accounts to switch, or exit to leave.")
        if not self.conversation.read().get("title"):
            self.conversation.update(title=" ".join(text.split())[:90])
        self.conversation.append("user", text)
        self.attempted.clear()
        self.begin()

    def begin(self):
        if self.blocked:
            raise app.UserError("The previous worker has not been confirmed stopped; the saved conversation is intact. "
                                "Check that nothing it started is still running, then type unblock.")
        if source_is_active(self.conversation):
            raise app.UserError("The original native session is still open. Exit it first; its transcript is already saved here.")
        self.stopping.clear()
        self.worker = threading.Thread(target=self.run_worker, daemon=True)
        self.worker.start()

    def run_worker(self):
        adapter, outcome, safe = None, "error", True
        try:
            candidates = account_candidates(self.store, self.preferred, self.attempted)
            allowed = self.conversation.read().get("allowed_accounts")
            if self.explicit_account:
                candidates = [p for p in candidates if app.profile_key(p) == self.preferred]
            elif allowed is not None:
                # A run limited with --stay / --accounts: automatic selection keeps to those accounts. Choosing an
                # account yourself (accounts, then a name) is not limited.
                candidates = [p for p in candidates if app.profile_key(p) in allowed]
            profile = None
            for candidate in candidates:
                if self.stopping.is_set():
                    outcome = "interrupted"
                    return
                key = app.profile_key(candidate)
                self.attempted.add(key)
                try:
                    app.identity(self.store, candidate)
                except (app.UserError, OSError, subprocess.SubprocessError):
                    # Auth checks use the native CLI locally; they never ask a model.
                    message = (f"{key} needs sign-in. Run ai-sub login {candidate['provider']} {candidate['name']} "
                               "in another terminal, or type accounts to choose another account."
                               if self.explicit_account else f"{key}: sign-in unavailable; trying another account.")
                    self.events.put(("notice", message))
                    continue
                profile = self.store.profile(candidate["provider"], candidate["name"])
                break
            if not profile:
                outcome = "no account available"
                if allowed is not None and not self.explicit_account:
                    self.events.put(("notice", "No account in this conversation's limit (" + ", ".join(allowed) + ") can start. "
                                     "Type accounts to choose one yourself. Your work is saved."))
                    return
                self.events.put(("notice", "No usable account could start. Type accounts to choose one or auto for automatic selection. Your work is saved."))
                return
            if self.stopping.is_set():
                outcome = "interrupted"
                return
            key = app.profile_key(profile)
            self.conversation.update(account=key, status="working")
            self.events.put(("notice", f"Using {key}."))
            adapter = ADAPTERS[profile["provider"]](self.store, profile, self.conversation,
                                                  lambda kind, value: self.events.put((kind, value)))
            self.adapter = adapter
            if self.stopping.is_set():
                adapter.interrupt()
            outcome = adapter.run(self.conversation.prompt())
        except (app.UserError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            outcome = "interrupted" if self.stopping.is_set() else "limited" if adapter and adapter.limited else "error"
            message = str(exc) if isinstance(exc, app.UserError) else "Native transport failed; conversation saved locally."
            self.conversation.append("error", message)
            self.events.put(("notice", message))
        finally:
            if adapter:
                try:
                    safe = adapter.close()
                except (OSError, app.UserError):
                    safe = False
                if not safe and adapter.close_reason:
                    self.conversation.append("error", adapter.close_reason)
                    self.events.put(("notice", adapter.close_reason))
            if outcome in ("interrupted", "limited"):
                self.conversation.append("interrupted", {"reason": outcome,
                    "worker_stopped": safe, "instruction": "Inspect unfinished operations before retrying."})
            self.conversation.update(status=outcome, worker_stopped=safe)
            self.events.put(("finished", {"outcome": outcome, "safe": safe}))

    def handle_event(self, kind, value):
        if kind in ("assistant", "notice"):
            self.say(value)
        elif kind == "tool":
            if value.get("event") == "item/completed" or "tool_use_id" in value:
                if value.get("is_error") or value.get("status") == "failed":
                    self.say("Tool failed: " + display(value.get("content") or value.get("aggregatedOutput") or "see saved log")[:500])
            else:
                self.say(tool_description(value))
        elif kind == "permission":
            request = value["request"]
            details = request.get("params", request.get("input", {}))
            questions = details.get("questions", [])
            number = self.next_approval
            self.next_approval += 1
            self.approvals[number] = {**value, "question": bool(questions), "questions": questions, "answers": {}}
            if questions:
                self.show_question(self.approvals[number])
            else:
                method = request.get("method", "tool").split("/")
                self.say(f"\nPermission {number}: {request.get('tool_name') or method[min(1, len(method) - 1)]}")
                for field in ("reason", "command", "cwd", "file_path", "content", "old_string", "new_string", "permissions", "changes", "networkApprovalContext"):
                    if details.get(field) is not None:
                        self.say(f"{field}: {display(details[field])}")
                review = request.get("review") or {}
                if review.get("changes") and not details.get("changes"):
                    self.say(display(review["changes"]))
                if not details:
                    self.say("No action details supplied by the provider.")
                elif not any(k in details for k in ("command", "file_path", "permissions", "changes")):
                    self.say(display({k: v for k, v in details.items() if k not in ("threadId", "turnId", "itemId")}))
                self.say("Type y to approve or n to decline. You can also type stop or exit.")
        elif kind == "finished":
            self.worker = self.adapter = None
            self.approvals.clear()
            self.blocked = not value["safe"]
            if self.blocked:
                self.say("Worker shutdown is unconfirmed; no replacement was started. Conversation saved. "
                         "Check that nothing it started is still running, then type unblock.")
            elif not self.exit_requested and (self.resume_requested or
                                              (value["outcome"] == "limited" and not self.stopping.is_set())):
                # A limit retries on another account, unless the person typed stop meanwhile.
                if not self.resume_requested and value["outcome"] == "limited":
                    self.explicit_account = False
                self.resume_requested = False
                self.say("Continuing from the local conversation on another account.")
                self.begin()

    def show_question(self, approval):
        question = approval["questions"][len(approval["answers"])]
        self.say("\n" + question.get("question", question.get("header", "Your answer:")))
        for index, option in enumerate(question.get("options", []), 1):
            self.say(f"  {index}. {option['label']}" + (f" — {option['description']}" if option.get("description") else ""))
        self.say("Type your answer or an option number.")

    def loop(self, mode=None):
        with Terminal(self.prompt_label) as terminal:
            self.output = terminal.write
            self.welcome(recent=mode is None)
            if mode == "resume":
                self.conversation_list()
            elif mode == "recover":
                self.recovery_list()
            while not self.exit_requested or self.busy:
                try:
                    for _ in range(20):
                        try:
                            kind, value = self.events.get_nowait()
                        except queue.Empty:
                            break
                        self.handle_event(kind, value)
                    if self.exit_requested and not self.busy:
                        break
                    if self.exit_requested:
                        try:
                            self.handle_event(*self.events.get(timeout=.1))
                        except queue.Empty:
                            pass
                        continue
                    line = terminal.poll(.1)
                    if line is not None and not self.exit_requested:
                        self.handle_input(line)
                        terminal.render()
                except KeyboardInterrupt:
                    terminal.reset()
                    if self.busy:
                        self.command("/stop")
                    elif self.menu:
                        self.command("/back")
                    else:
                        self.command("/exit")
                except app.UserError as exc:
                    self.say(str(exc))
        return 0


def tool_description(value):
    name = value.get("name") or value.get("type") or "Tool"
    details = value.get("input") or value
    if details.get("command"):
        return "Running: " + str(details["command"])[:300]
    path = details.get("file_path") or details.get("path")
    if path:
        return f"{name}: {path}"
    if value.get("changes"):
        return "Editing: " + ", ".join(c.get("path", "file") for c in value["changes"])
    return f"Using {name}"


def launch(store, identifier=None, account=None, mode=None):
    if identifier and not re.fullmatch(r"[a-f0-9]{32}", identifier):
        identifier = resolve_conversation(store, identifier, Path.cwd())
    conversation = Conversation(store, identifier)
    console = Console(store, conversation, account)
    console.take_ownership()
    try:
        return console.loop(mode)
    finally:
        console.close()
