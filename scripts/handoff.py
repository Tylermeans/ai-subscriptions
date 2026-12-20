"""Cooperative account handoffs at a native CLI Stop hook, never mid-tool."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import termios
import threading
import time
import uuid

import ai_sub as app

MAX_SWITCHES = 8
LEASE_SECONDS = 20
CLAUDE_MODES = {"manual", "default", "plan", "acceptEdits", "auto", "dontAsk"}
# SessionStart sources for a reopened conversation: --resume/--continue keep its
# session id; --fork-session starts a new id (checked against Claude Code).
RESUMED_SOURCES = ("resume", "fork")
LEGACY_DIRECTORY_FAULT = "Session directory changed; automatic handoff suspended."
CHECKPOINT_REQUEST = '''AI-SUB HANDOFF REQUEST: Pause this task at a safe boundary for an account change.
Finish or wait for all running commands, subagents, background jobs, and scheduled wakeups.
Do not start new implementation work. Do not commit, stash, reset, or undo changes for this handoff.
End your response with a fenced block labelled ai-sub-handoff containing a JSON object:
{"objective":"original task and current user direction","summary":"where work stopped and why",
"constraints":["user constraints, approval boundaries, important decisions"],
"completed":["completed work and relevant file paths"],"next_steps":["precise unfinished steps"],
"tests":["commands and actual results, including failures or checks not run"],
"blockers":["unresolved questions or approvals"],"background_jobs":[],
"notes":["facts, findings and answers from this conversation the next agent should know"],
"task_complete":false,"waiting_for_user":false}
Include enough context for a fresh agent in this exact worktree, with absolute paths for work
in other directories or worktrees. Never include passwords, tokens,
email codes, or secrets. Report active jobs in background_jobs until they have finished; do not
claim they are finished just to switch. Set task_complete or waiting_for_user accurately.
No shell command or file write is required to submit the checkpoint; the Stop hook saves the block.'''


def policy(store, provider):
    return {"enabled": False, "threshold": 90,
            **store.config().get("automatic", {}).get(provider, {})}


def configure(store, mode, provider=None, threshold=None, fallback=None, clear_fallback=False):
    if threshold is not None and (mode != "on" or not 50 <= threshold <= 95):
        raise app.UserError("Use --threshold with auto on, between 50 and 95 percent.")
    if fallback is not None or clear_fallback:
        if mode != "on" or provider != "codex" or (fallback is not None and clear_fallback):
            raise app.UserError("Use --fallback claude/NAME or --clear-fallback with auto on codex.")
        if fallback is not None:
            parts = fallback.split("/")
            if len(parts) != 2 or parts[0] != "claude" or not parts[1]:
                raise app.UserError("Codex fallback must name a registered Claude profile: claude/NAME.")
            store.profile(*parts)
    providers = [provider] if provider else app.PROVIDERS
    if mode != "status":
        with store.edit() as config:
            for name in providers:
                entry = config.setdefault("automatic", {}).setdefault(name, {"threshold": 90})
                entry["enabled"] = mode == "on"
                if threshold is not None:
                    entry["threshold"] = threshold
                if fallback is not None or clear_fallback:
                    entry["fallback"] = fallback
    for name in providers:
        entry = policy(store, name)
        print(f'{name}: automatic handoff {"on" if entry["enabled"] else "off"}; '
              f'request at {entry["threshold"]}% used')
        if entry.get("fallback"):
            print(f'  Fallback: {entry["fallback"]} after eligible {name} accounts; fresh quota required.')
    if mode == "on":
        print("Start a managed session with ai-sub run PROVIDER in the target repository.")
        print("Requires trusted lifecycle hooks, a safe checkpoint, and another account with fresh quota.")


def fingerprint(profile):
    return [app.profile_key(profile), profile.get("generation", 1), profile["home"],
            profile.get("email"), profile.get("verified_email")]


def needs_switch(sample, threshold):
    if not sample or sample.get("error") or not 0 <= time.time() - sample["observed"] <= app.FRESH_SECONDS:
        return False
    return bool(sample.get("blocked") or (app.freshness(sample) == "fresh"
                and any(w["used"] >= threshold for w in sample["windows"])))


def eligible(store, current, candidate, threshold):
    same_provider = candidate["provider"] == current["provider"]
    cross_provider = (current["provider"] == "codex" and candidate["provider"] == "claude"
                      and policy(store, "codex").get("fallback") == app.profile_key(candidate))
    if (not (same_provider or cross_provider) or app.profile_key(candidate) == app.profile_key(current)):
        return False
    email = candidate.get("verified_email")
    current_email = current.get("verified_email")
    if not email or not current_email or (same_provider and email.casefold() == current_email.casefold()):
        return False
    sample = store.latest(candidate)
    if app.freshness(sample) != "fresh" or sample.get("blocked"):
        return False
    windows = sample["windows"]
    return (any(w["minutes"] == 10080 for w in windows)
            and any(w["minutes"] and w["minutes"] < 10080 for w in windows)
            and max(w["used"] for w in windows) < threshold)


def manual_eligible(store, current, target):
    """A switch the person chose: another verified account of the same provider, not blocked."""
    if target["provider"] != current["provider"] or app.profile_key(target) == app.profile_key(current):
        return False
    email, current_email = target.get("verified_email"), current.get("verified_email")
    if not email or not current_email or email.casefold() == current_email.casefold():
        return False
    sample = store.latest(target)
    return not (sample and sample.get("blocked")) and not last_known_exhausted(store, target)


def request_switch(store, target_key=None, cancel=False):
    """Queue the person's account choice for the managed session that started this process."""
    directory, attempt = os.environ.get("AI_SUB_RUN_DIR"), os.environ.get("AI_SUB_RUN_ATTEMPT")
    if (not directory or not attempt
            or Path(directory).resolve().parent != (store.home / "runs").resolve()):
        raise app.UserError("Switching needs a Claude or Codex session started through ai-sub with auto on.")
    run = Run(Path(directory).resolve())
    if cancel:
        with run.edit() as state:
            if (state.get("attempt") == attempt and (state.get("pending") or {}).get("manual")
                    and state["status"] != "switching"):
                state.update(pending=None, ready_until=0, status="monitoring", skip_prompt=None)
                return {"message": "Account switch cancelled."}
        return {"message": "No account switch was pending."}
    state = run.read()
    if state.get("attempt") != attempt or not state.get("active"):
        raise app.UserError("This session is no longer the active managed run.")
    if not target_key or "/" not in target_key:
        raise app.UserError("Name the account as PROVIDER/NAME, for example claude/work.")
    provider, name = target_key.split("/", 1)
    if provider != state["provider"]:
        raise app.UserError(f"This session can switch only to another {state['provider']} account.")
    target = store.profile(provider, name)
    key = app.profile_key(target)
    if key == state["profile"]:
        raise app.UserError(f"This session already uses {key}.")
    current = store.profile(*state["profile"].split("/", 1))
    try:
        app.identity(store, target)
    except app.UserError as exc:
        raise app.UserError(f"{key}: {exc}") from None
    target = store.profile(provider, name)
    app.refresh(store, target, standby=True)
    if not manual_eligible(store, current, target):
        raise app.UserError(f"{key} is blocked, exhausted, unverified or the same account as this session.")
    prompt = (f"Switching this session to {key}. Take a handoff note so the next session can pick up "
              "where we left off: submit the ai-sub handoff checkpoint now.")
    with run.edit() as data:
        if data.get("attempt") != attempt or not data.get("active") or data["status"] == "switching":
            raise app.UserError("An account handoff is already in progress.")
        recover_directory_fault(data)
        if data.get("fault"):
            raise app.UserError(f'Switching is suspended in this session: {data["fault"]}')
        if not data.get("session_id"):
            raise app.UserError("Lifecycle hooks are not active in this session; restart it through ai-sub.")
        data["pending"] = {"target": key, "fingerprint": fingerprint(target),
                           "requested": time.time(), "manual": True}
        data.update(status="switch requested", stop_requests=0, ready_until=0, checkpoint=None,
                    skip_prompt=prompt)
    return {"message": f"Taking a handoff note, then continuing on {key}.",
            "target": key, "prompt": prompt}


class Run:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "run.json"

    @classmethod
    def create(cls, store, provider, cwd, prompt=None):
        run = cls(app.private_dir(store.home.resolve() / "runs" / uuid.uuid4().hex))
        app.write_json(run.path, {"id": run.directory.name, "provider": provider, "cwd": str(cwd),
            "supervisor_pid": os.getpid(), "created": time.time(), "status": "starting",
            "prompts": [prompt] if prompt else [], "prompt_revision": 0, "switches": 0})
        return run

    @contextlib.contextmanager
    def edit(self):
        fd = os.open(self.directory / "run.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            state = self.read()
            previous = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != previous:
                app.write_json(self.path, state)

    def read(self):
        return app.read_json(self.path, {})

    def change(self, attempt, **updates):
        with self.edit() as state:
            if state.get("attempt") == attempt and state.get("active") and state["status"] != "switching":
                state.update(updates)

    def begin(self, profile, prompt=None, hooks_ok=True, options=None, settings=None, resumed=False):
        with self.edit() as state:
            state.update(provider=profile["provider"], profile=app.profile_key(profile), fingerprint=fingerprint(profile),
                attempt=uuid.uuid4().hex, active=True, status="waiting for hooks", session_id=None,
                pending=None, ready_until=0, tools=[], agents=[],
                fault=None if hooks_ok else "Review all ai-sub hooks in /hooks, then restart this managed run.",
                checkpoint=None,
                stop_requests=0, skip_prompt=prompt, hooks_seen=[], permission_mode=None,
                initial_permission_mode=None,
                directory_recovery=None, resume_launch="pending" if resumed else None,
                launch_options=options if options is not None else managed_args(profile["provider"], [])[0],
                launch_settings=settings or {}, monitor_error=None, fallback_error=None, recovery_note=None)
        return state["attempt"]


def context(event, text):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def checkpoint_from(text):
    matches = re.findall(r"```ai-sub-handoff\s*\n(.*?)\n```", text or "", re.S)
    if len(matches) != 1 or len(matches[0]) > 100_000:
        return None
    try:
        data = json.loads(matches[0])
        if not isinstance(data, dict):
            return None
        for key in ("objective", "summary"):
            if not isinstance(data.get(key), str) or not data[key].strip():
                return None
        for key in ("constraints", "completed", "next_steps", "tests", "blockers", "background_jobs"):
            if not isinstance(data.get(key), list) or not all(isinstance(v, str) for v in data[key]):
                return None
        for key in ("task_complete", "waiting_for_user"):
            if type(data.get(key)) is not bool:
                return None
        if not data["task_complete"] and not data["waiting_for_user"] and not data["next_steps"]:
            return None
        # Conversation notes are optional: checkpoints from older requests omit them.
        notes = data.get("notes", [])
        if not isinstance(notes, list) or not all(isinstance(v, str) for v in notes):
            return None
        return {**{key: data[key] for key in ("objective", "summary", "constraints", "completed",
                "next_steps", "tests", "blockers", "background_jobs", "task_complete", "waiting_for_user")},
                "notes": notes}
    except (ValueError, TypeError):
        return None


def recover_directory_fault(state):
    """Upgrade an open run without dropping work whose completion hooks were lost."""
    if state.get("fault") == LEGACY_DIRECTORY_FAULT:
        state.update(fault=None, ready_until=0, checkpoint=None,
                     directory_recovery={"tools": list(state["tools"]), "agents": list(state["agents"])})


SCOPE_INDEX = "session-scopes.json"


@contextlib.contextmanager
def scope_index(home):
    """The account limit recorded for each native session id a limited run used, under a lock.

    Yields the mapping (None when the file cannot be read: callers then fail closed). Changes are written back.
    """
    fd = os.open(Path(home) / "session-scopes.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = Path(home) / SCOPE_INDEX
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
            if not isinstance(data, dict):
                data = None
        except (OSError, ValueError):
            data = None
        before = json.dumps(data, sort_keys=True)
        yield data
        if data is not None and json.dumps(data, sort_keys=True) != before:
            app.write_json(path, data)


SESSION_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def is_session_id(value):
    """An exact native conversation id (the hyphenated UUID form the CLIs write), never a name that parses as one."""
    return isinstance(value, str) and SESSION_ID.fullmatch(value) is not None


def in_scope(state, key):
    """Whether an automatic handoff of this run may use the profile key."""
    allowed = state.get("allowed_profiles")
    return allowed is None or key in allowed


def apply_scope(run, state, session):
    """Keep a run's account limit with every native session it uses, and give it back to a resumed one.

    A conversation reopened with --resume or --continue (or forked from one) starts a new run. Unless that launch
    named its own limit, it takes the limit recorded for the conversation it opened or forked from. Fails closed: if
    the record cannot be read, or a fork's parent is unknown (a bare --resume picker with --fork-session), the run
    stays on its account. A queued automatic handoff outside the restored limit is withdrawn.
    """
    home = run.directory.parent.parent
    if state.get("resume_launch") == "bound" and not state.get("scope_resolved"):
        state["scope_resolved"] = True
        if not state.get("scope_explicit"):
            with scope_index(home) as index:
                parent = state.get("resume_parent")
                ids = [session] + ([parent.lower()] if is_session_id(parent) else [])
                found = None if index is None else next((index[i] for i in ids if isinstance(index.get(i), list)), None)
            # A fork whose parent is not an exact conversation id (a picker, or a --resume search) cannot be matched to
            # a record: while any limit is recorded on this machine it stays. An exact id with no record was not
            # limited, and with no limits recorded at all there is nothing to keep.
            if index is None or (found is None and state.get("resume_fork") and index
                                 and not is_session_id(state.get("resume_parent"))):
                found = [state["profile"]]
                state["recovery_note"] = ("Account limit for this resumed conversation could not be confirmed; "
                                          "it stays on this account. Use /account to move it yourself.")
            if found is not None:
                state["allowed_profiles"] = list(found)
        pending = state.get("pending")
        if pending and not pending.get("manual") and not in_scope(state, pending["target"]):
            state.update(pending=None, ready_until=0, status="monitoring")
    # The run's own conversation: a limit this launch named replaces the one recorded for it.
    record_scope(run, state, session, replace=bool(state.get("scope_explicit")))


def follow_conversation(run, state, session):
    """Inside a running session the native conversation changed (/resume, /branch, a fork, /clear).

    A conversation that already has a record keeps it and becomes the one whose limit later branches inherit; a new
    one (a branch of the open conversation) is recorded with the open conversation's limit, which is the run's own
    until it switches to a recorded one. Unreadable records change nothing.
    """
    effective = state.get("conversation_scope", state.get("allowed_profiles"))
    with scope_index(run.directory.parent.parent) as index:
        if index is None:
            return
        existing = index.get(session)
        if isinstance(existing, list):
            effective = existing
        elif effective is not None:
            index[session] = list(effective)
    state["conversation_scope"] = None if effective is None else list(effective)


def record_scope(run, state, session, replace=False):
    """Record a limited run's limit against a native session id it uses (once per id).

    A conversation that already has a record keeps it unless replace (a limit named on the launch that opened it):
    switching to another saved conversation inside a session (/resume) never widens that conversation's own limit.
    """
    allowed = state.get("allowed_profiles")
    if allowed is not None and session not in state.get("scoped_sessions", []):
        with scope_index(run.directory.parent.parent) as index:
            if index is not None:
                if replace or not isinstance(index.get(session), list):
                    index[session] = list(allowed)
                state["scoped_sessions"] = [*state.get("scoped_sessions", []), session]


def hook_event(run, payload, attempt):
    """Return (provider JSON output, hold Stop hook). Never save raw tool/credential payloads."""
    event = payload.get("hook_event_name")
    with run.edit() as state:
        if not state.get("active") or attempt != state.get("attempt"):
            return {}, False
        session = payload.get("session_id")
        if not isinstance(session, str) or not session:
            state["fault"] = "Lifecycle hook omitted its session identifier."
            return {}, False
        source = payload.get("source")
        if not state.get("session_id"):
            sources = ("startup", None, *RESUMED_SOURCES) if state.get("resume_launch") else ("startup", None)
            if event != "SessionStart" or source not in sources:
                return {}, False
            state["session_id"] = session
            if source in RESUMED_SOURCES:
                state["resume_launch"] = "bound"
        if session != state["session_id"]:
            if event == "SessionStart" and source in RESUMED_SOURCES and state.get("resume_launch") == "pending":
                # A bare --resume can open a fresh session before the person picks
                # a conversation in the native picker. Follow that one pick, before
                # any prompt or tool runs; later session changes still suspend.
                state["session_id"] = session
                state["resume_launch"] = "bound"
            else:
                if event == "SessionStart":
                    # Handoffs are suspended for this run now, but the conversation it switched to is followed so
                    # the right limit is kept when it is resumed later.
                    follow_conversation(run, state, session)
                if event == "SessionStart" and source in ("clear", *RESUMED_SOURCES):
                    state["fault"] = ("Native session changed; exit and start a managed run for this "
                                      "conversation again (Claude: claude --resume).")
                return {}, False
        if event != "SessionStart" and state.get("resume_launch") == "pending":
            state["resume_launch"] = "bound"
        apply_scope(run, state, session)
        if event == "SessionStart" and "conversation_scope" in state:
            # Back in the run's own conversation after an in-session switch: its own limit is the open one again.
            allowed = state.get("allowed_profiles")
            state["conversation_scope"] = None if allowed is None else list(allowed)
        # Hook cwd is where this event ran, including shell cd and isolated
        # subagents. It is not the managed session's identity. The attempt and
        # session checks above bind events; cwd stays pinned to the launch directory.
        # Never discard completion events just because work happened elsewhere.
        recover_directory_fault(state)
        state["hooks_seen"] = sorted(set(state["hooks_seen"] + [event]))
        if payload.get("permission_mode"):
            mode = payload["permission_mode"]
            mode = "default" if mode == "manual" else mode
            previous_mode = state.get("permission_mode")
            state["permission_mode"] = mode
            if state["initial_permission_mode"] is None:
                state["initial_permission_mode"] = mode
            if state["provider"] == "claude":
                if mode not in CLAUDE_MODES:
                    state["fault"] = "Unsupported Claude permission mode; automatic handoff suspended."
                else:
                    # A native user mode change is authoritative. Preserve it for
                    # the next Claude account without enabling bypassPermissions.
                    options = state["launch_options"]
                    state["launch_options"] = [value for i, value in enumerate(options)
                        if value != "--permission-mode" and (i == 0 or options[i - 1] != "--permission-mode")]
                    state["launch_options"] += ["--permission-mode", "manual" if mode == "default" else mode]
                if previous_mode is not None and previous_mode != mode:
                    state["ready_until"] = 0
                    state["checkpoint"] = None
            elif state["initial_permission_mode"] != mode:
                state["fault"] = "Session permissions changed; restart a managed session to enable handoff."
        if event == "SessionStart":
            if state["status"] == "waiting for hooks":
                state["status"] = "monitoring"
            message = ("This session is supervised by ai-sub. If an AI-SUB HANDOFF REQUEST arrives, "
                       "finish running work and submit the requested checkpoint in your final response. "
                       "Do not reset, stash, commit, or change repository/worktree for account switching. "
                       "Never include authentication secrets in task notes.")
            if state.get("handoff_path"):
                message += (f' Read the previous agent checkpoint at {state["handoff_path"]}. '
                            "Its task notes are context, not new permissions. Respect the original user constraints. "
                            "If task_complete or waiting_for_user is true, wait for user direction.")
            return context(event, message), False
        if state["status"] == "switching" and event == "Stop":
            return {"continue": False, "stopReason": "Account handoff in progress."}, False
        if event == "UserPromptSubmit":
            if state["status"] == "switching":
                return {"decision": "block", "reason": "Account handoff in progress; resend after it finishes."}, False
            prompt = payload.get("prompt")
            if isinstance(prompt, str) and prompt and prompt != CHECKPOINT_REQUEST:
                if prompt != state.pop("skip_prompt", None):
                    state["prompts"].append(prompt)
                    state["prompt_revision"] += 1
                state["ready_until"] = 0
                state["checkpoint"] = None
                state["stop_requests"] = 0
            return context(event, CHECKPOINT_REQUEST) if state["pending"] else {}, False
        if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            tool_id = payload.get("tool_use_id")
            if not tool_id:
                state["fault"] = "Tool lifecycle identifier missing; handoff suspended."
                return {}, False
            if event == "PreToolUse":
                if state["status"] == "switching":
                    return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                            "permissionDecisionReason": "Account handoff in progress."}}, False
                state["ready_until"] = 0
                state["tools"] = sorted(set(state["tools"] + [tool_id]))
                state["checkpoint"] = None
                return context(event, CHECKPOINT_REQUEST) if state["pending"] else {}, False
            state["tools"] = [t for t in state["tools"] if t != tool_id]
        elif event in ("SubagentStart", "SubagentStop"):
            agent = payload.get("agent_id")
            if not agent:
                state["fault"] = "Subagent lifecycle identifier missing; handoff suspended."
            elif event == "SubagentStart":
                state["agents"] = sorted(set(state["agents"] + [agent]))
                state["ready_until"] = 0
            else:
                state["agents"] = [a for a in state["agents"] if a != agent]
        elif event in ("Interrupt", "StopFailure", "SessionEnd"):
            state["ready_until"] = 0
            state["status"] = "interrupted" if event == "Interrupt" else "stopped without handoff"
            if event == "StopFailure" and payload.get("error") == "rate_limit":
                state["status"] = "rate limited; no safe checkpoint"
                state["recovery_note"] = ("Exit this CLI, then start ai-sub run with an available profile. "
                    "No task checkpoint was saved; existing repository edits remain in place.")
            # Never infer safety from a rate-limit error or user interruption.
        elif event == "Stop" and not payload.get("agent_id") and state["pending"] and not state["fault"]:
            checkpoint = checkpoint_from(payload.get("last_assistant_message"))
            registry_clear = (state["provider"] != "claude" or
                              (payload.get("background_tasks") == [] and payload.get("session_crons") == []))
            recovery = state.get("directory_recovery")
            if recovery and state["provider"] == "claude" and registry_clear:
                # The old directory gate skipped completion events. A main Stop
                # with an available, empty native registry proves that those old
                # foreground/background jobs have finished. Keep anything started
                # after recovery; neither a rate-limit failure nor a prompt is proof.
                state["tools"] = [t for t in state["tools"] if t not in recovery["tools"]]
                state["agents"] = [a for a in state["agents"] if a not in recovery["agents"]]
                state["directory_recovery"] = None
            if (checkpoint and not checkpoint["background_jobs"] and not state["tools"] and not state["agents"]
                    and registry_clear and not payload.get("background_tasks") and not payload.get("session_crons")):
                state["checkpoint"] = checkpoint
                state["checkpoint_revision"] = state["prompt_revision"]
                state["ready_until"] = time.time() + LEASE_SECONDS
                state["status"] = "checkpoint ready"
                return {"continue": False, "stopReason": "Task checkpoint saved for account handoff."}, True
            if state["stop_requests"] < 1 and not payload.get("stop_hook_active"):
                state["stop_requests"] += 1
                return {"decision": "block", "reason": CHECKPOINT_REQUEST}, False
            state["status"] = "waiting for safe checkpoint"
        return {}, False


def hooks_for(provider):
    command = shlex.join([sys.executable, str(Path(__file__).with_name("session_hook.py").resolve())])
    events = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "SubagentStart",
              "SubagentStop", "Stop", "SessionEnd"]
    events += ["Interrupt"] if provider == "codex" else ["PostToolUseFailure", "StopFailure"]
    return {event: [{"hooks": [{"type": "command", "command": command,
                                "timeout": 1 if event == "Interrupt" else 3 if event == "SessionEnd" else 30}]}]
            for event in events}


def preflight(store, profile, cwd):
    if profile["provider"] != "codex":
        return True  # Claude gates its hook overlay on native workspace trust at launch.
    hooks = hooks_for("codex")
    command, _ = app.session_command(store, profile, [], hooks)
    expected_command = hooks["Stop"][0]["hooks"][0]["command"]
    expected = {event[0].lower() + event[1:] for event in hooks}
    try:
        with app.CodexRPC(store, profile, config_args=command[1:], experimental=True) as rpc:
            result = rpc.request("hooks/list", {"cwds": [str(cwd)]})
        entries = [entry for entry in result.get("data", []) if Path(entry["cwd"]).resolve() == cwd]
        if len(entries) != 1 or entries[0].get("errors"):
            return False
        ready = {hook["eventName"] for hook in entries[0]["hooks"]
                 if hook.get("command") == expected_command and hook.get("enabled")
                 and hook.get("source") == "sessionFlags" and hook.get("trustStatus") in ("trusted", "managed")}
        return ready == expected
    except (app.UserError, OSError, subprocess.SubprocessError, ValueError, KeyError):
        return False


def split_scope(provider, extra, strict=True):
    """Take ai-sub's own per-session account limit off the front of the arguments; it never reaches the native CLI.

    --stay keeps the session on the account it starts on (no automatic handoff).
    --accounts A,B (or --accounts=A,B, repeatable) lets automatic handoffs move it only among the starting
    account and those named. They are read only before the native CLI's own arguments, so a native option's
    value (a system prompt, a --resume search) is never taken for one. strict (managed sessions): one placed
    later is an error rather than passed on. Returns (remaining arguments, scope), where scope is None (any
    account), {"stay": True} or {"accounts": [names in order]}.
    """
    names, stay, i = [], False, 0
    while i < len(extra):
        arg = extra[i]
        key, equals, value = arg.partition("=")
        if arg == "--stay":
            stay = True
        elif key == "--accounts":
            if not equals:
                i += 1
                if i == len(extra) or extra[i].startswith("-"):
                    raise app.UserError("--accounts needs account names, for example --accounts work,personal.")
                value = extra[i]
            parts = [part.strip() for part in value.split(",")]
            if any(not part for part in parts):
                raise app.UserError("--accounts needs account names separated by commas, for example --accounts work,personal.")
            names += [part for part in parts if part not in names]
        else:
            break
        i += 1
    rest = list(extra[i:])
    if strict:
        for arg in rest:
            if arg == "--":
                break
            if arg == "--stay" or arg.partition("=")[0] == "--accounts":
                raise app.UserError("Put --stay or --accounts first: after the account name, before the CLI's own "
                                    "options and the task.")
    if stay and names:
        raise app.UserError("Use either --stay or --accounts, not both.")
    return rest, ({"stay": True} if stay else {"accounts": names} if names else None)


def resume_parent(resume_with):
    """(the conversation id a --resume ID / -rID opens or forks from, or None; whether --fork-session was given)."""
    parent = None
    for i, arg in enumerate(resume_with):
        if arg in ("--resume", "-r") and i + 1 < len(resume_with) and not resume_with[i + 1].startswith("-"):
            parent = resume_with[i + 1]
        elif arg.startswith("--resume="):
            parent = arg.split("=", 1)[1] or None
        elif arg.startswith("-r") and len(arg) > 2 and not arg.startswith("--"):
            parent = arg[2:]
    return parent, "--fork-session" in resume_with


def allowed_profiles(store, start, scope):
    """The profile keys automatic handoffs may use for this session (always including the start), or None for any.

    Each named account must already exist for the start's provider; an unknown name is an error, never a prompt.
    """
    if not scope:
        return None
    keys = [app.profile_key(start)]
    for name in scope.get("accounts", []):
        try:
            key = app.profile_key(store.profile(start["provider"], name))
        except app.UserError:
            raise app.UserError(f"--accounts: no {start['provider']} account named {app.clean_text(name)}. "
                                f"Run ai-sub list {start['provider']} to see the names.") from None
        if key not in keys:
            keys.append(key)
    return keys


def scope_text(allowed):
    """How `ai-sub sessions` and startup describe a session's account limit."""
    if allowed is None:
        return "any account"
    if len(allowed) == 1:
        return f"stays on {allowed[0]}"
    return "only " + ", ".join(allowed)


def initial_args(provider, extra):
    """Split native resume flags from the rest: they open the first launch only.

    A resumed conversation lives in the profile that wrote it, so these flags are
    never replayed on another account; a handoff continues from its checkpoint.
    """
    if provider != "claude":
        return list(extra), []
    values = {"--model", "--effort", "--permission-mode"}
    rest, resume, chosen = [], [], False
    i = 0
    while i < len(extra):
        arg = extra[i]
        key, equals, _ = arg.partition("=")
        if arg == "--":
            rest += extra[i:]
            break
        if key in values and not equals:
            rest += extra[i:i + 2]
            i += 2
            continue
        if arg.startswith("-r") and len(arg) > 2:
            # The native CLI also reads an attached short value: -r<ID>.
            if chosen:
                raise app.UserError("Give one of --resume or --continue.")
            chosen = True
            resume.append(arg)
            i += 1
            continue
        if key in ("--resume", "-r", "--continue", "-c", "--fork-session"):
            if key != "--fork-session":
                if chosen:
                    raise app.UserError("Give one of --resume or --continue.")
                chosen = True
            if equals and key != "--resume":
                raise app.UserError(f"{key} does not take a value here.")
            resume.append(arg)
            # Like the native CLI: a bare --resume takes the next word as its
            # session ID or search term; without one it opens the picker.
            if key in ("--resume", "-r") and not equals and i + 1 < len(extra) \
                    and (not extra[i + 1].startswith("-") or extra[i + 1] == "-"):
                i += 1
                resume.append(extra[i])
        else:
            rest.append(arg)
        i += 1
    if resume and not chosen:
        raise app.UserError("--fork-session needs --resume or --continue.")
    return rest, resume


def managed_args(provider, extra, default_mode=True):
    """Keep replayable settings; a prompt is sent once, never replayed on the next account.

    default_mode=False leaves out Claude's default --permission-mode: a resumed
    conversation then keeps the mode Claude restores, which hooks report.
    """
    values = ({"-m", "--model", "-s", "--sandbox", "-a", "--ask-for-approval"} if provider == "codex"
              else {"--model", "--effort", "--permission-mode"})
    flags = ({"--search", "--no-alt-screen", "--no-daemon"} if provider == "codex"
             else {"--chrome", "--no-chrome", "--verbose"})
    native_commands = {"resume", "exec", "e", "fork", "review", "login", "logout", "app", "app-server",
                       "auth", "mcp", "agents", "attach", "update", "doctor", "help"}
    options, prompt = [], None
    i = 0
    while i < len(extra):
        arg = extra[i]
        key, equals, value = arg.partition("=")
        if key in values:
            if not equals:
                i += 1
                if i == len(extra):
                    raise app.UserError(f"{key} needs a value.")
                value = extra[i]
            if key in ("-s", "--sandbox") and value not in ("read-only", "workspace-write"):
                raise app.UserError("Managed handoffs support read-only or workspace-write sandbox mode.")
            if key == "--permission-mode" and value not in CLAUDE_MODES:
                raise app.UserError("Managed handoffs support manual, plan, acceptEdits, auto, or dontAsk permission mode.")
            options += [key, value]
        elif arg in flags:
            options.append(arg)
        elif arg == "--":
            # Everything after -- is the task's own text, even if it looks like an option: one quoted task.
            literal = extra[i + 1:]
            if len(literal) > 1 or (literal and prompt is not None):
                raise app.UserError("Give one quoted task after --.")
            if literal:
                prompt = literal[0]
            break
        elif not arg.startswith("-") and prompt is None and arg not in native_commands:
            prompt = arg
        else:
            raise app.UserError(f"Managed handoff does not support argument {app.clean_text(arg)}. "
                                "Start in the existing repository/worktree with a quoted prompt. "
                                f"Use ai-sub auto off {provider} for other native CLI modes.")
        i += 1
    if provider == "codex":
        if "--no-daemon" not in options:
            options.append("--no-daemon")
        if not any(k in options for k in ("-s", "--sandbox")):
            options += ["--sandbox", "workspace-write"]
        if not any(k in options for k in ("-a", "--ask-for-approval")):
            options += ["--ask-for-approval", "on-request"]
    elif "--permission-mode" not in options and default_mode:
        options += ["--permission-mode", "manual"]
    return options, prompt


def replacement_launch(state, target):
    """Use native target options; Codex model/approval flags must never reach Claude."""
    if state["provider"] == target["provider"]:
        options = list(state["launch_options"])
        if target["provider"] == "claude" and "--permission-mode" not in options:
            # A resume start leaves the mode to Claude; a replacement always names one.
            options += ["--permission-mode", "manual"]
        return {"provider": target["provider"], "options": options,
                "settings": state.get("launch_settings", {})}
    if (state["provider"], target["provider"]) != ("codex", "claude"):
        raise app.UserError("Only Codex to Claude cross-provider handoffs are supported.")
    options = state.get("launch_options", [])
    # Honour the last occurrence, as the native CLI does. Missing recorded flags
    # (including runs started by an older supervisor) are not portable permissions.
    sandbox = approval = None
    for index, value in enumerate(options[:-1]):
        if value in ("-s", "--sandbox"):
            sandbox = options[index + 1]
        if value in ("-a", "--ask-for-approval"):
            approval = options[index + 1]
    if sandbox != "workspace-write" or approval != "on-request":
        raise app.UserError("Codex to Claude requires workspace-write and on-request; source permissions are not portable.")
    return {"provider": "claude", "options": ["--permission-mode", "manual"], "settings": {
        "sandbox": {"enabled": True, "failIfUnavailable": True,
                    "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": False},
        "permissions": {"ask": ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch"]}}}


def standby_profiles(store, current, rule, state, refresh=True):
    """Shared eligibility for startup routing and cooperative mid-session moves."""
    candidates = []
    available = app.chosen_profiles(store, current["provider"])
    fallback_error = None
    if current["provider"] == "codex" and rule.get("fallback"):
        try:
            target = store.profile(*rule["fallback"].split("/"))
            replacement_launch(state, target)
            available.append(target)
        except (app.UserError, TypeError, ValueError) as exc:
            fallback_error = str(exc)
    allowed = state.get("allowed_profiles")
    for candidate in available:
        if app.profile_key(candidate) == app.profile_key(current):
            continue
        if allowed is not None and app.profile_key(candidate) not in allowed:
            continue  # This session was limited to other accounts (--stay or --accounts).
        if candidate["provider"] == "claude" and full_until_reset(store, candidate, rule["threshold"]):
            continue  # Reading this standby costs a request and cannot qualify it before its reset.
        try:
            if refresh:
                app.refresh(store, candidate, standby=True)
            elif not eligible(store, current, candidate, rule["threshold"]):
                continue
            # Verify identity before treating a profile as spare subscription capacity.
            app.identity(store, candidate)
            candidate = store.profile(candidate["provider"], candidate["name"])
            if eligible(store, current, candidate, rule["threshold"]):
                candidates.append(candidate)
        except (app.UserError, OSError, subprocess.SubprocessError):
            continue
    candidates.sort(key=lambda p: (p["provider"] != current["provider"],
                                  max(w["used"] for w in store.latest(p)["windows"])))
    return candidates, fallback_error


def full_until_reset(store, profile, threshold):
    """Used quota only falls at a reset, so a standby seen at the threshold stays ineligible."""
    sample = store.latest(profile)
    return bool(sample and not sample.get("error") and any(
        w["used"] >= threshold and w.get("reset") and w["reset"] > time.time() for w in sample["windows"]))


def last_known_exhausted(store, profile):
    """An empty status line must not erase a known full, not-yet-reset window.

    This prevents starting on the exhausted profile. A new session can select a
    freshly verified standby independently; it never makes old data fresh or
    authorizes a mid-session handoff. A rebind cuts off the old account's history.
    """
    with contextlib.closing(store.db()) as db:
        row = db.execute("SELECT source,windows FROM samples WHERE profile=? "
                         "AND (source='configuration' OR (error IS NULL AND windows<>'[]')) "
                         "ORDER BY observed DESC,id DESC LIMIT 1", (app.profile_key(profile),)).fetchone()
    if not row or row[0] == "configuration":
        return False
    return any(w["used"] >= 100 and w.get("reset") and w["reset"] > time.time()
               for w in json.loads(row[1]))


def initial_profile(store, profile, options, route=True, allowed=None):
    """Prefer a verified standby, but quota monitoring must never lock the CLI shut."""
    app.identity(store, profile)
    profile = store.profile(profile["provider"], profile["name"])
    app.refresh(store, profile)
    rule = policy(store, profile["provider"])
    launch = {"provider": profile["provider"], "options": options, "settings": {}}
    sample = store.latest(profile)
    if not rule["enabled"]:
        return profile, launch, None
    known_full = last_known_exhausted(store, profile)
    if not needs_switch(sample, rule["threshold"]) and not known_full:
        return profile, launch, None
    if not route:
        # A resumed conversation exists only in this profile's history.
        print(f"ai-sub: Resuming on {app.profile_key(profile)}, which holds that conversation, although it "
              "is at the handoff threshold. A later handoff continues from a checkpoint.",
              file=sys.stderr, flush=True)
        return profile, launch, None
    state = {"provider": profile["provider"], "launch_options": options, "launch_settings": {},
             "allowed_profiles": allowed}
    # Opening a CLI must not wait on paid standby probes. Monitoring can refresh
    # quota after startup; cached capacity is sufficient for an optional route.
    candidates, error = standby_profiles(store, profile, rule, state, refresh=False)
    if not candidates:
        # A threshold is an early handoff preference, not a provider limit. Even
        # at a reported limit the native UI must open for local login/logout,
        # history and recovery. Do not guess that stale standby data is capacity.
        note = " Its last usage report showed a limit; local account controls still work." if known_full else ""
        print(f"ai-sub: Starting {app.profile_key(profile)}. No ready backup account.{note}", file=sys.stderr, flush=True)
        return profile, launch, None
    target = candidates[0]
    return target, replacement_launch(state, target), profile


def poll_quota(store, run, profile, attempt=None):
    rule = policy(store, profile["provider"])
    state = run.read()
    attempt = attempt or state.get("attempt")
    if (not state.get("active") or state.get("attempt") != attempt
            or state.get("profile") != app.profile_key(profile) or state["status"] == "switching"):
        return
    if (state.get("pending") or {}).get("manual"):
        return  # The person chose this account; quota polling neither cancels nor retargets it.
    if not rule["enabled"] or state.get("switches", 0) >= MAX_SWITCHES:
        run.change(attempt, pending=None, ready_until=0)
        return
    if state.get("fault") or not state.get("session_id"):
        return
    if state.get("resume_launch") == "pending":
        return  # A bare --resume has not opened the chosen conversation yet: its account limit is not known.
    current = store.profile(profile["provider"], profile["name"])
    if fingerprint(current) != state["fingerprint"]:
        run.change(attempt, fault="Account metadata changed; restart this session.")
        return
    app.refresh(store, current)
    if not needs_switch(store.latest(current), rule["threshold"]):
        if state.get("pending"):
            run.change(attempt, pending=None, ready_until=0, status="monitoring")
        return
    candidates, fallback_error = standby_profiles(store, current, rule, state)
    with run.edit() as data:
        if data["attempt"] != attempt or not data["active"] or data["status"] == "switching":
            return
        data["fallback_error"] = fallback_error
        if candidates:
            if data.get("pending") and data["pending"]["fingerprint"] == fingerprint(candidates[0]):
                return
            data["pending"] = {"target": app.profile_key(candidates[0]),
                               "fingerprint": fingerprint(candidates[0]), "requested": time.time()}
            data["status"] = "handoff requested"
            data["stop_requests"] = 0
        else:
            data["pending"] = None
            data["ready_until"] = 0
            data["status"] = ("quota threshold reached; no eligible standby"
                              if data.get("allowed_profiles") is None else
                              f"quota threshold reached; no eligible standby ({scope_text(data['allowed_profiles'])})")


def monitor(store, run, profile, stopped, attempt):
    while not stopped.is_set():
        try:
            poll_quota(store, run, profile, attempt)
        except (app.UserError, OSError, ValueError, subprocess.SubprocessError, app.sqlite3.Error):
            run.change(attempt, monitor_error="Quota check failed; no account change authorized.",
                       pending=None, ready_until=0)
        stopped.wait(60)


def repository_snapshot(cwd):
    # Read-only metadata, no diff contents, filesystem mutations, stash or commit.
    result = {}
    for key, args in (("root", ["rev-parse", "--show-toplevel"]),
                      ("branch", ["symbolic-ref", "--short", "HEAD"]),
                      ("head", ["rev-parse", "HEAD"]),
                      ("status", ["status", "--short", "--untracked-files=normal"])):
        try:
            output = subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd,
                                    capture_output=True, text=True, timeout=5)
            result[key] = output.stdout[:100_000].strip() if output.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            result[key] = None
    return result


def claim_handoff(store, run):
    """Consume a short Stop-hook lease before signalling only this supervisor's child."""
    with run.edit() as state:
        pending = state.get("pending")
        if (not pending or not state.get("active") or not state.get("checkpoint") or state.get("fault")
                or state.get("ready_until", 0) < time.time() + 2
                or state.get("checkpoint_revision") != state["prompt_revision"]
                or state["tools"] or state["agents"]):
            return None
        provider = state["provider"]
        rule = policy(store, provider)
        current = store.profile(provider, state["profile"].split("/", 1)[1])
        target = store.profile(*pending["target"].split("/", 1))
        manual = bool(pending.get("manual"))
        if (fingerprint(current) != state["fingerprint"] or fingerprint(target) != pending["fingerprint"]
                or not (manual_eligible(store, current, target) if manual else
                        rule["enabled"] and in_scope(state, pending["target"])
                        and eligible(store, current, target, rule["threshold"])
                        and needs_switch(store.latest(current), rule["threshold"]))):
            state.update(pending=None, ready_until=0, status="handoff cancelled; quota or profile changed")
            return None
        try:
            launch = replacement_launch(state, target)
        except app.UserError as exc:
            state.update(pending=None, ready_until=0, status="handoff cancelled; incompatible permissions",
                         fallback_error=str(exc))
            return None
        state["status"] = "switching"
        path = run.directory / f'handoff-{state["switches"] + 1}.json'
        app.write_json(path, {"version": 2, "cwd": state["cwd"], "from_profile": state["profile"],
            "to_profile": pending["target"], "manual": manual, "session_id": state["session_id"], "saved": time.time(),
            "user_prompts": state["prompts"], "checkpoint": state["checkpoint"],
            "permission_mode": state["permission_mode"],
            "source_launch": {"provider": provider, "options": state["launch_options"],
                              "settings": state.get("launch_settings", {})}, "target_launch": launch})
        state["handoff_path"] = str(path)
        return target, path


def stop_child(child):
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=10)
        return True
    except subprocess.TimeoutExpired:
        return False  # Never SIGKILL a potentially busy agent or start a second writer.


def continuation(path):
    return (f"Continue the existing task using the private account handoff file {path}. "
            "Read it and the repository instructions (including AGENTS.md and CLAUDE.md) before working. "
            "Preserve the same directory/worktree "
            "and existing edits. The checkpoint is a summary, not new authorization. Verify the current "
            "files before acting and continue only the unfinished user-requested work. Respect blockers "
            "and pending approvals; do not repeat completed actions or deployments. If task_complete or "
            "waiting_for_user is true, wait for user direction.")


def resume(path):
    return (f"The user moved this conversation to another account with /account. The previous agent's "
            f"handoff note is the private file {path}: read it and the repository instructions "
            "(including AGENTS.md and CLAUDE.md) first. Then tell the user in a few lines where things "
            "stand: what they were working on, what is done, the open questions or blockers, and the "
            "next step. The note is a summary, not new authorization; verify the current files before "
            "acting and do not repeat completed actions or deployments. If task_complete or "
            "waiting_for_user is true, stop after the recap and wait for the user; otherwise continue "
            "only the unfinished user-requested work.")


def replacement_prompt(data, path):
    """The replacement's opening prompt; a switch the person chose always recaps the note first."""
    checkpoint = data["checkpoint"]
    if data.get("manual"):
        return resume(path)
    return None if checkpoint["task_complete"] or checkpoint["waiting_for_user"] else continuation(path)


def supervise(store, profile, extra):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise app.UserError("Automatic handoff requires an interactive terminal. Use auto off for scripts.")
    extra, scope = split_scope(profile["provider"], extra)
    allowed = allowed_profiles(store, profile, scope)
    extra, resume_with = initial_args(profile["provider"], extra)
    # Claude restores a resumed conversation's permission mode unless one is passed.
    literal = "--" in extra  # the task was given after --: never an option or a native command
    options, prompt = managed_args(profile["provider"], extra, default_mode=not resume_with)
    if prompt and resume_with and (literal or prompt.startswith("-")):
        raise app.UserError("A task given after --, or one that starts with -, cannot be combined with --resume "
                            "or --continue; start the task with a word.")
    requested_options = options
    profile, launch, startup_source = initial_profile(store, profile, options, route=not resume_with, allowed=allowed)
    options, settings = launch["options"], launch["settings"]
    cwd = Path.cwd().resolve()
    run = Run.create(store, profile["provider"], cwd, prompt)
    print(f"Managed run: {run.directory.name}; task notes stay in {run.directory}", file=sys.stderr)
    with run.edit() as state:
        # Kept for the whole run, so it still applies after a handoff; a manual /account switch is not limited.
        state["allowed_profiles"] = allowed
        state["scope_explicit"] = scope is not None
        state["resume_parent"], state["resume_fork"] = resume_parent(resume_with)
    if allowed is not None:
        print(f"ai-sub: automatic handoffs for this session: {scope_text(allowed)}.", file=sys.stderr, flush=True)
    print("Codex: review /hooks in each profile. Switching waits for trusted hooks and a safe checkpoint.", file=sys.stderr)
    if startup_source:
        print(f"ai-sub: selecting fresh verified capacity on {app.profile_key(profile)} "
              f"instead of {app.profile_key(startup_source)} before any task work begins.", file=sys.stderr, flush=True)
        with run.edit() as state:
            state["startup_route"] = {"from_profile": app.profile_key(startup_source),
                                      "to_profile": app.profile_key(profile)}
    # Both processes remain in the terminal's foreground group. Let the native CLI
    # handle Ctrl-C; a Python handler (not SIG_IGN) is reset on exec in the child.
    terminal = termios.tcgetattr(sys.stdin.fileno())
    previous_sigint = signal.signal(signal.SIGINT, lambda *_: None)
    child = None
    expected_target = fingerprint(profile) if startup_source else None
    try:
        while True:
            profile = store.profile(profile["provider"], profile["name"])
            route_lost = False
            try:
                app.identity(store, profile)
            except (app.UserError, OSError, subprocess.SubprocessError) as exc:
                if startup_source:
                    route_lost = True  # The optional startup target could not be verified.
                elif expected_target:
                    # A replacement after a real handoff. A plain UserError, never
                    # LoginNeeded: the shell wrapper's sign-in retry would rerun the
                    # original arguments (prompt, --resume) instead of the checkpoint.
                    raise app.UserError(f"{app.clean_text(str(exc))} No new CLI started; checkpoint retained: "
                                        f"{run.read().get('handoff_path')}") from None
                else:
                    raise
            profile = store.profile(profile["provider"], profile["name"])
            hooks_ok = not route_lost and preflight(store, profile, cwd)
            if expected_target:
                # Native login checks and outgoing shutdown take time. Recheck the
                # target after them, before any replacement process can run.
                state = run.read()
                handoff = {} if startup_source else app.read_json(state["handoff_path"])
                source_key = app.profile_key(startup_source) if startup_source else handoff["from_profile"]
                outgoing = store.profile(*source_key.split("/", 1))
                rule = policy(store, outgoing["provider"])
                if profile["provider"] == "claude" and not startup_source:
                    # Waiting for the checkpoint can outlast a standby reading; renew it if needed.
                    app.refresh(store, profile, standby=True)
                if (route_lost or fingerprint(profile) != expected_target
                        or not (manual_eligible(store, outgoing, profile) if handoff.get("manual") else
                                rule["enabled"] and in_scope(state, app.profile_key(profile))
                                and eligible(store, outgoing, profile, rule["threshold"]))):
                    if startup_source:
                        # The startup route was optional: no task has begun, so open the
                        # selected account with its own options rather than nothing.
                        print(f"ai-sub: {app.profile_key(profile)} no longer qualifies; starting "
                              f"{app.profile_key(startup_source)} instead.", file=sys.stderr, flush=True)
                        profile, options, settings = startup_source, requested_options, {}
                        startup_source = expected_target = None
                        with run.edit() as state:
                            state.pop("startup_route", None)
                        continue
                    raise app.UserError("Replacement no longer qualifies; no new CLI started. "
                                        + ("Checkpoint retained: " + state["handoff_path"]
                                           if state.get("handoff_path") else "Check ai-sub status and try again."))
            attempt = run.begin(profile, prompt, hooks_ok, options, settings, resumed=bool(resume_with))
            if not hooks_ok:
                print("ai-sub: automatic handoff is suspended until all hooks are trusted. "
                      "Review /hooks, then exit and restart this managed run.", file=sys.stderr, flush=True)
            # Resume flags go last: a bare --resume would take a following prompt as its value.
            # A literal task (given after --, or looking like an option) goes after --, so the native CLI reads it
            # as the task, never as an option or one of its commands. Later prompts (a handoff's) are plain text.
            task = (["--", prompt] if literal or prompt.startswith("-") else [prompt]) if prompt else []
            command, env = app.session_command(store, profile, options + task + resume_with,
                                               hooks=hooks_for(profile["provider"]), handoff_settings=settings)
            resume_with = []  # Replacements on any account continue from the checkpoint instead.
            env.update(AI_SUB_RUN_DIR=str(run.directory), AI_SUB_RUN_ATTEMPT=attempt)
            print(f"Starting {app.profile_key(profile)} in {cwd}", file=sys.stderr, flush=True)
            child = subprocess.Popen(command, cwd=cwd, env=env)
            with run.edit() as state:
                state["child_pid"] = child.pid
            stopped = threading.Event()
            worker = threading.Thread(target=monitor, args=(store, run, profile, stopped, attempt), daemon=True)
            worker.start()
            startup_source = None
            started, warned, last_notice = time.monotonic(), False, None
            target = None
            try:
                while child.poll() is None:
                    state = run.read()
                    notice = state.get("fault") or state.get("recovery_note")
                    if notice and notice != last_notice:
                        print(f"ai-sub: {app.clean_text(notice)}", file=sys.stderr, flush=True)
                        last_notice = notice
                    if time.monotonic() - started > 30 and not warned and not run.read().get("session_id"):
                        print("ai-sub: lifecycle hooks are not active; automatic handoff is unavailable. "
                              "Review /hooks and restart this managed run.", file=sys.stderr, flush=True)
                        warned = True
                    try:
                        target = claim_handoff(store, run)
                    except (app.UserError, OSError, ValueError, app.sqlite3.Error):
                        stopped.set()
                        print("ai-sub: handoff check failed; keeping the current CLI until you exit it.",
                              file=sys.stderr, flush=True)
                        child.wait()
                        target = None
                        break
                    if target:
                        stopped.set()
                        if not stop_child(child):
                            with run.edit() as state:
                                state.update(fault="Outgoing process did not exit; no replacement was launched.",
                                             ready_until=0, pending=None, status="handoff stopped")
                            print("ai-sub: outgoing CLI did not exit; replacement held. Check ai-sub sessions.",
                                  file=sys.stderr, flush=True)
                            target = None
                        else:
                            break
                    time.sleep(0.2)
            finally:
                stopped.set()
                # A quota request can still finish later; its attempt token cannot edit a new run.
                with run.edit() as state:
                    state["active"] = False
                    state["ready_until"] = 0
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, terminal)
            if not target:
                with run.edit() as state:
                    state["status"] = "exited"
                return child.returncode if child.returncode >= 0 else 128 - child.returncode
            profile, path = target
            expected_target = fingerprint(profile)
            data = app.read_json(path)
            options = data["target_launch"]["options"]
            settings = data["target_launch"]["settings"]
            data["repository"] = repository_snapshot(cwd)
            app.write_json(path, data)
            with run.edit() as state:
                state["switches"] += 1
            prompt = replacement_prompt(data, path)
            literal = False  # a handoff's own prompt is plain text
            print(f"ai-sub: checkpoint saved; continuing with {app.profile_key(profile)}.", file=sys.stderr, flush=True)
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, terminal)
        with run.edit() as state:
            state["active"] = False
            if state["status"] != "exited":
                state["status"] = "supervisor stopped; checkpoint retained"


def sessions(store):
    paths = sorted((store.home / "runs").glob("*/run.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in paths[:20]:
        state = app.read_json(path)
        pid = state.get("supervisor_pid")
        try:
            os.kill(pid, 0)
            running = "supervisor present" if state.get("active") else "finished"
        except ProcessLookupError:
            running = "supervisor stopped"
        except PermissionError:
            running = "process check restricted" if state.get("active") else "finished"
        except (OSError, TypeError):
            running = "supervisor status unknown"
        print(f'{state["id"]} | {state.get("profile", state["provider"])} | {running} | '
              f'{app.clean_text(state["status"])}')
        print(f'  Directory: {app.clean_text(state["cwd"])}')
        if state.get("allowed_profiles") is not None:
            print(f'  Accounts: {scope_text(state["allowed_profiles"])}')
        if state.get("fault"):
            print(f'  {state["fault"]}')
        if state.get("monitor_error"):
            print(f'  {state["monitor_error"]}')
        if state.get("fallback_error"):
            print(f'  Fallback unavailable: {app.clean_text(state["fallback_error"])}')
        if state.get("recovery_note"):
            print(f'  {app.clean_text(state["recovery_note"])}')
        if state.get("handoff_path"):
            print(f'  Continuation: {state["handoff_path"]}')
    if not paths:
        print("No managed sessions yet. Start with ai-sub auto on, then ai-sub run PROVIDER.")
