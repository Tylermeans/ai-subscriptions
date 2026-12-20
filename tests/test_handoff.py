import contextlib
import io
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ai_sub as app
import handoff as h


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = Path(self.tmp.name).resolve()
        self.store = app.Store(self.cwd / "private")
        self.one = self.profile("one")
        self.two = self.profile("two")
        with contextlib.redirect_stdout(io.StringIO()):
            h.configure(self.store, "on")
        self.run = h.Run.create(self.store, "codex", self.cwd, "Fix the current bug; do not deploy.")
        self.attempt = self.run.begin(self.one)
        self.event("SessionStart", source="startup")
        self.save(self.one, 91)
        self.save(self.two, 10)

    def profile(self, name, provider="codex"):
        profile = self.store.add(provider, name, email=f"{name}@example.com")
        with self.store.edit() as config:
            config["profiles"][app.profile_key(profile)]["verified_email"] = profile["email"]
        return self.store.profile(provider, name)

    def save(self, profile, used, observed=None, blocked=False):
        if observed is not None:
            with contextlib.closing(self.store.db()) as db, db:
                db.execute("DELETE FROM samples WHERE profile=?", (app.profile_key(profile),))
        self.store.save(profile, [app.window("short", used, time.time() + 7200, 300),
                                  app.window("week", used, time.time() + 86400, 10080)],
                        "fixture", blocked=blocked, observed=observed)

    def event(self, event, **extra):
        return h.hook_event(self.run, {"hook_event_name": event, "session_id": "main-session",
                           "cwd": str(self.cwd), "permission_mode": "default", **extra}, self.attempt)

    def request(self):
        with patch.object(app, "refresh"), patch.object(app, "identity"):
            h.poll_quota(self.store, self.run, self.one)

    def checkpoint(self, **extra):
        data = {"objective": "Fix the bug", "summary": "Implementation done; regression check remains.",
                "constraints": ["Do not deploy"], "completed": ["Edited app.py"],
                "next_steps": ["Run the targeted regression check"], "tests": ["Not run"],
                "blockers": [], "background_jobs": [], "task_complete": False, "waiting_for_user": False,
                **extra}
        return "Checkpoint:\n```ai-sub-handoff\n" + json.dumps(data) + "\n```"

    def ready(self):
        self.request()
        return self.event("Stop", last_assistant_message=self.checkpoint())

    def cross_fallback(self):
        claude = self.profile("two", "claude")
        self.save(claude, 10)
        self.save(self.two, 91)
        with contextlib.redirect_stdout(io.StringIO()):
            h.configure(self.store, "on", "codex", fallback="claude/two")
        return claude

    def test_fallback_requires_explicit_codex_to_registered_claude_policy(self):
        self.profile("two", "claude")
        original = self.store.config()
        for mode, provider, fallback in (("on", None, "claude/two"), ("off", "codex", "claude/two"),
                ("on", "claude", "codex/two"), ("on", "codex", "codex/two"),
                ("on", "codex", "claude/missing"), ("on", "codex", "claude/")):
            with self.subTest(mode=mode, provider=provider, fallback=fallback), self.assertRaises(app.UserError):
                h.configure(self.store, mode, provider, fallback=fallback)
            self.assertEqual(self.store.config(), original)
        args = app.parser().parse_args(["auto", "on", "codex", "--fallback", "claude/two"])
        self.assertEqual(args.fallback, "claude/two")

    def test_fallback_prefers_codex_then_only_the_named_claude_profile(self):
        target = self.cross_fallback()
        other = self.profile("unused", "claude")
        self.save(other, 1)
        self.save(self.two, 20)
        self.request()
        self.assertEqual(self.run.read()["pending"]["target"], "codex/two")
        self.save(self.two, 91)
        self.request()
        self.assertEqual(self.run.read()["pending"]["target"], "claude/two")
        self.assertFalse(h.eligible(self.store, self.one, other, 90))
        self.assertTrue(h.eligible(self.store, self.one, {**target, "verified_email": self.one["email"]}, 90))
        self.assertFalse(h.eligible(self.store, target, self.one, 90))

    def test_fallback_requires_fresh_complete_unblocked_quota_below_threshold(self):
        target = self.cross_fallback()
        samples = [
            (10, time.time() - 301, False), (90, time.time(), False), (1, time.time(), True)]
        for used, observed, blocked in samples:
            with self.subTest(used=used, observed=observed, blocked=blocked):
                self.save(target, used, observed=observed, blocked=blocked)
                self.request()
                self.assertIsNone(self.run.read()["pending"])
        self.store.save(target, [app.window("week", 1, time.time() + 3600, 10080)], "fixture")
        self.request()
        self.assertIsNone(self.run.read()["pending"])

    def test_weekly_only_source_can_request_claude_fallback(self):
        self.cross_fallback()
        self.store.save(self.one, [app.window("week", 91, time.time() + 3600, 10080)], "fixture")
        self.request()
        self.assertEqual(self.run.read()["pending"]["target"], "claude/two")

    def test_initial_routing_avoids_exhausted_claude_before_starting_a_session(self):
        current = self.profile("current", "claude")
        standby = self.profile("midwest", "claude")
        self.save(current, 100)
        self.save(standby, 1)
        options, _ = h.managed_args("claude", ["--permission-mode", "auto"])
        with patch.object(app, "identity"), patch.object(app, "refresh"):
            target, launch, source = h.initial_profile(self.store, current, options)
        self.assertEqual(target, standby)
        self.assertEqual(source, current)
        self.assertEqual(launch["options"], ["--permission-mode", "auto"])

    def test_initial_routing_requires_verified_fresh_standby(self):
        self.save(self.one, 100)
        options, _ = h.managed_args("codex", [])
        with patch.object(app, "identity"), patch.object(app, "refresh"):
            self.save(self.two, 10, observed=time.time() - 301)
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.one)
            self.save(self.two, 10)
            with patch.object(app, "identity", side_effect=app.UserError("Cannot verify identity")):
                with self.assertRaises(app.UserError):
                    h.initial_profile(self.store, self.one, options)

    def test_threshold_without_standby_still_opens_claude_without_paid_probe(self):
        current = self.profile("midwest", "claude")
        standby = self.profile("refractors", "claude")
        self.save(current, 93)
        self.save(standby, 3, observed=time.time() - 301)
        options, _ = h.managed_args("claude", [])
        with patch.object(app, "identity") as identity, patch.object(app, "refresh") as refresh, \
                contextlib.redirect_stderr(io.StringIO()) as output:
            selected, launch, source = h.initial_profile(self.store, current, options)
        self.assertEqual(selected, current)
        self.assertIsNone(source)
        self.assertEqual(launch["options"], options)
        self.assertEqual(identity.call_count, 1)
        refresh.assert_called_once_with(self.store, current)
        self.assertIn("Starting claude/midwest", output.getvalue())

    def test_initial_routing_keeps_healthy_account_and_requires_cross_provider_opt_in(self):
        target = self.cross_fallback()
        options, _ = h.managed_args("codex", ["--model", "codex-model"])
        with patch.object(app, "identity"), patch.object(app, "refresh"):
            self.save(self.one, 20)
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.one)
            self.save(self.one, 100)
            selected, launch, _ = h.initial_profile(self.store, self.one, options)
            self.assertEqual(selected, target)
            self.assertEqual(launch["options"], ["--permission-mode", "manual"])
            with contextlib.redirect_stdout(io.StringIO()):
                h.configure(self.store, "on", "codex", clear_fallback=True)
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.one)

    def test_stale_exhausted_source_routes_new_session_only_to_fresh_verified_standby(self):
        options, _ = h.managed_args("codex", [])
        self.save(self.one, 100, observed=time.time() - 301)
        with patch.object(app, "identity"), patch.object(app, "refresh"):
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.two)
            self.save(self.two, 10, observed=time.time() - 301)
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.one)
        self.request()
        self.assertIsNone(self.run.read()["pending"])

    def test_missing_usage_does_not_erase_exhaustion_but_new_identity_does(self):
        options, _ = h.managed_args("codex", [])
        self.save(self.one, 100)
        self.store.save(self.one, [], "claude-statusline", error="No subscription quota")
        with patch.object(app, "identity"), patch.object(app, "refresh"):
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.two)
            self.save(self.two, 10, observed=time.time() - 301)
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.one)
            self.store.save(self.one, [], "configuration", error="Account email changed")
            self.assertFalse(h.last_known_exhausted(self.store, self.one))
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.one)

    def test_new_healthy_usage_or_elapsed_reset_clears_known_exhaustion(self):
        self.save(self.one, 100)
        self.save(self.one, 10)
        self.assertFalse(h.last_known_exhausted(self.store, self.one))
        self.store.save(self.one, [app.window("week", 100, time.time() - 1, 10080)], "fixture")
        self.assertFalse(h.last_known_exhausted(self.store, self.one))

    def test_cross_provider_auth_failure_keeps_outgoing_agent(self):
        self.cross_fallback()
        def identity(store, profile):
            if profile["provider"] == "claude":
                raise app.UserError("Sign in required")
        with patch.object(app, "refresh"), patch.object(app, "identity", side_effect=identity):
            h.poll_quota(self.store, self.run, self.one)
        self.assertIsNone(self.run.read()["pending"])
        self.assertIsNone(h.claim_handoff(self.store, self.run))

    def test_removing_fallback_after_checkpoint_cancels_cross_provider_switch(self):
        self.cross_fallback()
        self.ready()
        with contextlib.redirect_stdout(io.StringIO()):
            h.configure(self.store, "on", "codex", clear_fallback=True)
        self.assertIsNone(h.claim_handoff(self.store, self.run))
        self.assertIsNone(h.policy(self.store, "codex")["fallback"])

    def test_cross_provider_source_permissions_must_be_portable(self):
        target = self.cross_fallback()
        for extra in (["-s", "read-only"], ["-a", "never"], ["-a", "untrusted"],
                      ["--sandbox", "workspace-write", "-s", "read-only"]):
            with self.subTest(extra=extra):
                options, _ = h.managed_args("codex", extra)
                self.attempt = self.run.begin(self.one, options=options)
                self.event("SessionStart", source="startup")
                self.request()
                self.assertIsNone(self.run.read()["pending"])
                self.assertIn("source permissions are not portable", self.run.read()["fallback_error"])
        with self.run.edit() as state:
            state.pop("launch_options")  # A run started by an older installed supervisor.
        with self.assertRaises(app.UserError):
            h.replacement_launch(self.run.read(), target)

    def test_cross_checkpoint_records_both_native_launches(self):
        self.cross_fallback()
        options, _ = h.managed_args("codex", ["--model", "codex-model", "--search"])
        self.attempt = self.run.begin(self.one, options=options)
        self.event("SessionStart", source="startup")
        self.ready()
        target, path = h.claim_handoff(self.store, self.run)
        saved = app.read_json(path)
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["from_profile"], "codex/one")
        self.assertEqual(saved["to_profile"], "claude/two")
        self.assertEqual(saved["source_launch"]["options"], options)
        self.assertEqual(saved["target_launch"]["options"], ["--permission-mode", "manual"])
        self.assertEqual(saved["target_launch"]["provider"], "claude")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_cross_provider_run_rebinds_hooks_and_background_checks(self):
        target = self.cross_fallback()
        old_attempt = self.attempt
        self.attempt = self.run.begin(target)
        self.event("SessionStart", source="startup")
        before = self.run.read()
        self.assertEqual(before["provider"], "claude")
        h.hook_event(self.run, {"hook_event_name": "Interrupt", "session_id": "main-session"}, old_attempt)
        self.assertEqual(self.run.read(), before)
        with self.run.edit() as state:
            state["pending"] = {"target": "claude/another"}
        _, hold = self.event("Stop", last_assistant_message=self.checkpoint())
        self.assertFalse(hold, "Claude must report empty background_tasks and session_crons")
        _, hold = self.event("Stop", last_assistant_message=self.checkpoint(), background_tasks=[], session_crons=[])
        self.assertTrue(hold)

    def test_requires_threshold_and_distinct_same_provider_account(self):
        self.save(self.one, 89)
        self.request()
        self.assertIsNone(self.run.read()["pending"])
        self.save(self.one, 91)
        self.request()
        self.assertEqual(self.run.read()["pending"]["target"], "codex/two")
        self.assertFalse(h.eligible(self.store, self.one, self.one, 90))
        self.assertFalse(h.eligible(self.store, self.one, {**self.two, "provider": "claude"}, 90))
        self.assertFalse(h.eligible(self.store, self.one, {**self.two, "verified_email": self.one["email"].upper()}, 90))

    def test_stale_missing_weekly_expired_blocked_and_unverified_not_candidates(self):
        self.save(self.two, 10, observed=time.time() - 301)
        self.assertFalse(h.eligible(self.store, self.one, self.two, 90))
        self.save(self.two, 10, blocked=True)
        self.assertFalse(h.eligible(self.store, self.one, self.two, 90))
        self.store.save(self.two, [app.window("short", 10, time.time() + 300, 300)], "fixture")
        self.assertFalse(h.eligible(self.store, self.one, self.two, 90))
        self.store.save(self.two, [app.window("short", 10, time.time() - 1, 300),
                                  app.window("week", 10, time.time() + 300, 10080)], "fixture")
        self.assertFalse(h.eligible(self.store, self.one, self.two, 90))
        self.save(self.two, 10)
        self.assertFalse(h.eligible(self.store, self.one, {**self.two, "verified_email": None}, 90))

    def test_failed_identity_never_requests_switch(self):
        with patch.object(app, "refresh"), patch.object(app, "identity", side_effect=app.UserError("No auth")):
            h.poll_quota(self.store, self.run, self.one)
        self.assertIsNone(self.run.read()["pending"])
        self.assertIn("no eligible standby", self.run.read()["status"])

    def test_provider_block_triggers_even_at_low_percent_but_not_stale(self):
        self.save(self.one, 5, blocked=True)
        self.assertTrue(h.needs_switch(self.store.latest(self.one), 90))
        self.save(self.one, 5, blocked=True, observed=time.time() - 301)
        self.assertFalse(h.needs_switch(self.store.latest(self.one), 90))

    def test_missing_checkpoint_gets_one_request_without_looping(self):
        self.request()
        first, hold = self.event("Stop", last_assistant_message="All done")
        self.assertEqual(first["decision"], "block")
        self.assertFalse(hold)
        second, hold = self.event("Stop", last_assistant_message="All done")
        self.assertEqual(second, {})
        self.assertFalse(hold)
        self.assertIsNone(h.claim_handoff(self.store, self.run))

    def test_stop_hook_active_does_not_loop(self):
        self.request()
        output, hold = self.event("Stop", last_assistant_message="Done", stop_hook_active=True)
        self.assertEqual(output, {})
        self.assertFalse(hold)

    def test_active_tools_agents_background_jobs_prevent_handoff(self):
        self.request()
        self.event("PreToolUse", tool_use_id="tool1")
        self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint())[1])
        self.event("PostToolUse", tool_use_id="tool1")
        self.event("SubagentStart", agent_id="agent1")
        self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint())[1])
        self.event("SubagentStop", agent_id="agent1")
        self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint(background_jobs=["test process"]))[1])
        self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint(), background_tasks=[{"id": "t"}])[1])
        self.assertTrue(self.event("Stop", last_assistant_message=self.checkpoint())[1])

    def test_claude_requires_empty_native_background_registry(self):
        with self.run.edit() as state:
            state["provider"] = "claude"
        self.request()
        self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint())[1])
        self.assertTrue(self.event("Stop", last_assistant_message=self.checkpoint(),
                                   background_tasks=[], session_crons=[])[1])

    def test_new_prompt_or_tool_invalidates_stop_lease(self):
        self.ready()
        self.event("UserPromptSubmit", prompt="Actually do not make more edits")
        self.assertIsNone(h.claim_handoff(self.store, self.run))
        self.assertIn("Actually do not make more edits", self.run.read()["prompts"])
        self.ready()
        self.event("PreToolUse", tool_use_id="new-tool")
        self.assertIsNone(h.claim_handoff(self.store, self.run))

    def test_user_interrupt_never_triggers_switch(self):
        self.ready()
        self.event("Interrupt")
        self.assertIsNone(h.claim_handoff(self.store, self.run))

    def test_failure_does_not_use_old_checkpoint(self):
        self.ready()
        self.event("StopFailure", error="rate_limit")
        self.assertIsNone(h.claim_handoff(self.store, self.run))
        self.assertEqual(self.run.read()["status"], "rate limited; no safe checkpoint")
        self.assertIn("No task checkpoint was saved", self.run.read()["recovery_note"])

    def test_expired_lease_and_disabled_policy_prevent_switch(self):
        self.ready()
        with self.run.edit() as state:
            state["ready_until"] = time.time() - 1
        self.assertIsNone(h.claim_handoff(self.store, self.run))
        self.ready()
        with contextlib.redirect_stdout(io.StringIO()):
            h.configure(self.store, "off", "codex")
        self.assertIsNone(h.claim_handoff(self.store, self.run))

    def test_changed_target_identity_invalidates_checkpoint(self):
        self.ready()
        with self.store.edit() as config:
            config["profiles"]["codex/two"]["generation"] = 2
        self.assertIsNone(h.claim_handoff(self.store, self.run))

    def test_changed_codex_permissions_suspend_switch(self):
        self.request()
        self.event("Stop", permission_mode="plan", last_assistant_message=self.checkpoint())
        self.assertIn("permissions changed", self.run.read()["fault"])

    def test_work_in_other_directories_preserves_tracking_and_launch_directory(self):
        self.request()
        for folder in (self.cwd / "scripts", self.cwd / ".claude/worktrees/agent-one",
                       self.cwd.parent / "another-repo"):
            with self.subTest(folder=folder):
                self.event("PreToolUse", tool_use_id="t")
                self.event("SubagentStart", agent_id="worker", cwd=str(folder))
                self.assertEqual(self.run.read()["agents"], ["worker"])
                self.assertFalse(self.event("Stop", cwd=str(folder), last_assistant_message=self.checkpoint())[1])
                self.event("PostToolUse", tool_use_id="t", cwd=str(folder))
                self.assertEqual(self.run.read()["tools"], [])
                self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint())[1])
                self.event("SubagentStop", agent_id="worker", cwd=str(folder))
                self.assertEqual(self.run.read()["agents"], [])
                self.assertIsNone(self.run.read()["fault"])
                self.assertTrue(self.event("Stop", cwd=str(folder), last_assistant_message=self.checkpoint())[1])
        _, path = h.claim_handoff(self.store, self.run)
        self.assertEqual(app.read_json(path)["cwd"], str(self.cwd))
        self.assertEqual(self.run.read()["cwd"], str(self.cwd))

    def test_directory_change_revokes_lease_and_records_failed_tool_completion(self):
        self.ready()
        self.event("PreToolUse", tool_use_id="t", cwd="/another-worktree")
        self.assertEqual(self.run.read()["ready_until"], 0)
        self.assertIsNone(h.claim_handoff(self.store, self.run))
        self.event("PostToolUseFailure", tool_use_id="t", cwd="/another-worktree")
        self.assertEqual(self.run.read()["tools"], [])
        self.assertTrue(self.event("Stop", last_assistant_message=self.checkpoint())[1])

    def test_other_session_or_attempt_cannot_clear_directory_fault_or_tracked_work(self):
        with self.run.edit() as state:
            state.update(fault=h.LEGACY_DIRECTORY_FAULT, tools=["t"], agents=["a"])
        original = self.run.read()
        self.event("PostToolUse", tool_use_id="t", session_id="another-session", cwd="/elsewhere")
        h.hook_event(self.run, {"hook_event_name": "SubagentStop", "session_id": "main-session",
                               "agent_id": "a", "cwd": "/elsewhere"}, "old-attempt")
        self.assertEqual(self.run.read(), original)

    def legacy_directory_fixture(self, provider="claude"):
        if provider == "claude":
            self.one, self.two = self.profile("one", "claude"), self.profile("two", "claude")
            self.attempt = self.run.begin(self.one)
            self.event("SessionStart", source="startup")
            self.save(self.one, 91)
            self.save(self.two, 10)
        with self.run.edit() as state:
            state.update(fault=h.LEGACY_DIRECTORY_FAULT, tools=["old-tool"], agents=["old-agent"],
                         checkpoint={"summary": "stale checkpoint"}, ready_until=time.time() + 20)

    def test_manual_switch_recovers_legacy_fault_without_a_restart_or_discarding_work(self):
        self.legacy_directory_fixture()
        with self.managed_env(), patch.object(app, "identity"), patch.object(app, "refresh"):
            h.request_switch(self.store, "claude/two")
        state = self.run.read()
        self.assertIsNone(state["fault"])
        self.assertIsNone(state["checkpoint"])
        self.assertEqual(state["ready_until"], 0)
        self.assertEqual(state["tools"], ["old-tool"])
        self.assertEqual(state["agents"], ["old-agent"])
        # A rate-limit failure cannot prove that orphaned lifecycle entries finished.
        self.event("StopFailure", error="rate_limit", background_tasks=[], session_crons=[])
        self.assertEqual(self.run.read()["tools"], ["old-tool"])
        self.assertEqual(self.run.read()["agents"], ["old-agent"])
        self.assertIsNone(h.claim_handoff(self.store, self.run))
        for extra in ({}, {"background_tasks": [], "session_crons": [{}]},
                      {"background_tasks": [{"id": "old-agent"}], "session_crons": []},
                      {"agent_id": "old-agent", "background_tasks": [], "session_crons": []}):
            with self.subTest(extra=extra):
                self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint(), **extra)[1])
                self.assertEqual(self.run.read()["tools"], ["old-tool"])
                self.assertEqual(self.run.read()["agents"], ["old-agent"])
        self.assertTrue(self.event("Stop", last_assistant_message=self.checkpoint(),
                                   background_tasks=[], session_crons=[])[1])
        self.assertEqual(self.run.read()["tools"], [])
        self.assertEqual(self.run.read()["agents"], [])
        self.assertEqual(app.profile_key(h.claim_handoff(self.store, self.run)[0]), "claude/two")

    def test_legacy_recovery_keeps_new_tools_and_subagents_until_their_completion(self):
        self.legacy_directory_fixture()
        self.event("PreToolUse", tool_use_id="new-tool", cwd="/another-worktree")
        self.event("SubagentStart", agent_id="new-agent", cwd="/another-worktree")
        self.request()
        self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint(),
                                    background_tasks=[], session_crons=[])[1])
        self.assertEqual(self.run.read()["tools"], ["new-tool"])
        self.assertEqual(self.run.read()["agents"], ["new-agent"])
        self.event("PostToolUse", tool_use_id="new-tool", cwd="/another-worktree")
        self.event("SubagentStop", agent_id="new-agent", cwd="/another-worktree")
        self.assertTrue(self.event("Stop", last_assistant_message=self.checkpoint(),
                                   background_tasks=[], session_crons=[])[1])

    def test_codex_legacy_recovery_requires_lifecycle_completion(self):
        self.legacy_directory_fixture("codex")
        self.event("UserPromptSubmit", prompt="Continue")
        self.request()
        self.assertFalse(self.event("Stop", last_assistant_message=self.checkpoint())[1])
        self.event("PostToolUse", tool_use_id="old-tool", cwd="/another-worktree")
        self.event("SubagentStop", agent_id="old-agent", cwd="/another-worktree")
        self.assertTrue(self.event("Stop", last_assistant_message=self.checkpoint())[1])

    def test_legacy_fault_recovers_on_next_hook_and_allows_automatic_request(self):
        self.legacy_directory_fixture()
        self.event("PostToolUse", tool_use_id="old-tool", cwd="/another-worktree")
        self.event("SubagentStop", agent_id="old-agent", cwd="/another-worktree")
        self.request()
        self.assertIsNone(self.run.read()["fault"])
        self.assertEqual(self.run.read()["pending"]["target"], "claude/two")
        self.assertTrue(self.event("Stop", last_assistant_message=self.checkpoint(),
                                   background_tasks=[], session_crons=[])[1])

    def claude_switch_fixture(self, standby_week):
        source, standby = self.profile("refractors", "claude"), self.profile("midwest", "claude")
        self.attempt = self.run.begin(source)
        self.event("SessionStart", source="startup")
        self.save(source, 91)
        self.save(standby, 5, observed=time.time() - 86400 * 18)
        reading = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed",
            "unifiedWindows": {"five_hour": {"utilization": 0.04, "resetsAt": time.time() + 3600},
                               "seven_day": {"utilization": standby_week, "resetsAt": time.time() + 86400}}}})
        return source, standby, subprocess.CompletedProcess([], 0, reading, "")

    def test_claude_at_threshold_reads_idle_claude_standby_once_and_requests_handoff(self):
        source, standby, reading = self.claude_switch_fixture(0.3)
        with patch.object(app, "identity"), patch.object(app, "binary", return_value="claude"), \
                patch.object(app.subprocess, "run", return_value=reading) as run:
            h.poll_quota(self.store, self.run, source)
            h.poll_quota(self.store, self.run, source)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.run.read()["pending"]["target"], "claude/midwest")
        self.assertEqual(self.store.latest(standby)["source"], "claude-probe")

    def test_claude_standby_seen_over_threshold_is_not_read_again_before_reset(self):
        source, standby, reading = self.claude_switch_fixture(0.95)
        with patch.object(app, "identity"), patch.object(app, "binary", return_value="claude"), \
                patch.object(app.subprocess, "run", return_value=reading) as run:
            h.poll_quota(self.store, self.run, source)
            with contextlib.closing(self.store.db()) as db, db:
                db.execute("UPDATE samples SET observed=observed-600 WHERE profile='claude/midwest'")
            h.poll_quota(self.store, self.run, source)
        self.assertEqual(run.call_count, 1)
        self.assertIsNone(self.run.read()["pending"])
        self.assertEqual(self.run.read()["status"], "quota threshold reached; no eligible standby")

    def managed_env(self):
        return patch.dict(os.environ, {"AI_SUB_RUN_DIR": str(self.run.directory),
                                       "AI_SUB_RUN_ATTEMPT": self.attempt})

    def test_manual_switch_hands_off_below_threshold_after_a_checkpoint(self):
        self.save(self.one, 10)
        with self.managed_env(), patch.object(app, "identity"), patch.object(app, "refresh") as refresh:
            result = h.request_switch(self.store, "codex/two")
        refresh.assert_called_once()
        self.assertTrue(refresh.call_args.kwargs["standby"])
        self.assertEqual(self.run.read()["pending"]["target"], "codex/two")
        self.assertTrue(self.run.read()["pending"]["manual"])
        self.request()
        self.assertEqual(self.run.read()["pending"]["target"], "codex/two")
        prompts = list(self.run.read()["prompts"])
        output, _ = self.event("UserPromptSubmit", prompt=result["prompt"])
        self.assertEqual(output["hookSpecificOutput"]["additionalContext"], h.CHECKPOINT_REQUEST)
        self.assertEqual(self.run.read()["prompts"], prompts)
        note = self.checkpoint(waiting_for_user=True, notes=["midwest is signed in to the right account"])
        self.assertTrue(self.event("Stop", last_assistant_message=note)[1])
        with patch.object(app, "identity"):
            target, path = h.claim_handoff(self.store, self.run)
        self.assertEqual(app.profile_key(target), "codex/two")
        data = app.read_json(path)
        self.assertTrue(data["manual"])
        self.assertEqual(data["checkpoint"]["notes"], ["midwest is signed in to the right account"])
        # Waiting for the user still opens with a recap of the note after a chosen switch.
        self.assertEqual(h.replacement_prompt(data, path), h.resume(path))
        self.assertIn(str(path), h.resume(path))

    def test_automatic_handoff_opening_prompt_is_unchanged(self):
        path = self.cwd / "handoff-1.json"
        for waiting, expected in ((True, None), (False, h.continuation(path))):
            checkpoint = h.checkpoint_from(self.checkpoint(waiting_for_user=waiting))
            self.assertEqual(h.replacement_prompt({"checkpoint": checkpoint}, path), expected)

    def test_manual_switch_refuses_unmanaged_same_mismatched_blocked_or_faulted(self):
        with self.assertRaisesRegex(app.UserError, "started through ai-sub"):
            h.request_switch(self.store, "codex/two")
        claude = self.profile("other", "claude")
        with self.managed_env(), patch.object(app, "refresh"):
            for target, identity, message in (
                    ("codex/one", None, "already uses"), (app.profile_key(claude), None, "another codex"),
                    ("codex/two", app.UserError("The signed-in email does not match this profile."),
                     "codex/two: The signed-in email")):
                with self.subTest(target=target), patch.object(app, "identity", side_effect=identity), \
                        self.assertRaisesRegex(app.UserError, message):
                    h.request_switch(self.store, target)
            with patch.object(app, "identity"):
                self.save(self.two, 10, blocked=True)
                with self.assertRaisesRegex(app.UserError, "blocked"):
                    h.request_switch(self.store, "codex/two")
                self.save(self.two, 10)
                with self.run.edit() as state:
                    state["fault"] = "Tool lifecycle identifier missing; handoff suspended."
                with self.assertRaisesRegex(app.UserError, "suspended"):
                    h.request_switch(self.store, "codex/two")
                with self.run.edit() as state:
                    state["fault"] = None
                h.request_switch(self.store, "codex/two")
                self.assertEqual(h.request_switch(self.store, cancel=True)["message"], "Account switch cancelled.")
        self.assertIsNone(self.run.read()["pending"])

    def test_claude_supported_mode_changes_are_preserved_without_bypassing_permissions(self):
        profile = self.profile("claude1", "claude")
        for mode in ("auto", "plan", "acceptEdits", "dontAsk", "manual", "default"):
            with self.subTest(mode=mode):
                self.attempt = self.run.begin(profile)
                self.event("SessionStart", permission_mode="default")
                with self.run.edit() as state:
                    state["ready_until"] = time.time() + 20
                    state["checkpoint"] = {"summary": "Previous mode"}
                self.event("UserPromptSubmit", permission_mode=mode, prompt="Continue the task")
                state = self.run.read()
                self.assertIsNone(state["fault"])
                self.assertEqual(state["ready_until"], 0)
                self.assertIsNone(state["checkpoint"])
                expected = "manual" if mode == "default" else mode
                self.assertEqual(h.replacement_launch(state, profile)["options"], ["--permission-mode", expected])
        self.event("UserPromptSubmit", permission_mode="bypassPermissions", prompt="Continue")
        self.assertIn("Unsupported Claude permission mode", self.run.read()["fault"])
        self.assertNotIn("bypassPermissions", self.run.read()["launch_options"])

    def test_claude_mode_change_revokes_stop_lease_before_claim(self):
        profile = self.profile("claude1", "claude")
        self.attempt = self.run.begin(profile)
        self.event("SessionStart", permission_mode="default")
        with self.run.edit() as state:
            state["ready_until"] = time.time() + 20
            state["checkpoint"] = {"summary": "Previous mode"}
        self.event("SubagentStop", agent_id="completed", permission_mode="auto")
        self.assertEqual(self.run.read()["ready_until"], 0)
        self.assertIsNone(self.run.read()["checkpoint"])

    def test_old_hooks_and_old_monitor_cannot_modify_replacement(self):
        old = self.attempt
        self.attempt = self.run.begin(self.two)
        before = self.run.read()
        h.hook_event(self.run, {"hook_event_name": "SessionEnd", "session_id": "main-session"}, old)
        with patch.object(app, "refresh") as refresh:
            h.poll_quota(self.store, self.run, self.one, old)
            refresh.assert_not_called()
        self.assertEqual(self.run.read(), before)

    def test_checkpoint_retains_context_in_private_file(self):
        self.ready()
        target, path = h.claim_handoff(self.store, self.run)
        self.assertEqual(target["name"], "two")
        data = app.read_json(path)
        self.assertEqual(data["cwd"], str(self.cwd))
        self.assertEqual(data["checkpoint"]["constraints"], ["Do not deploy"])
        self.assertEqual(data["user_prompts"], ["Fix the current bug; do not deploy."])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        denied, _ = self.event("PreToolUse", tool_use_id="late")
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_distinct_runs_do_not_share_task_notes(self):
        other = h.Run.create(self.store, "codex", self.cwd, "Different task")
        other.begin(self.two)
        self.ready()
        h.claim_handoff(self.store, self.run)
        self.assertEqual(other.read()["prompts"], ["Different task"])
        self.assertIsNone(other.read()["pending"])

    def test_session_status_does_not_report_restricted_process_as_stopped(self):
        for error, expected in ((PermissionError(), "process check restricted"),
                                (ProcessLookupError(), "supervisor stopped"),
                                (OSError(), "supervisor status unknown")):
            with self.subTest(error=type(error).__name__):
                output = io.StringIO()
                with patch.object(h.os, "kill", side_effect=error), contextlib.redirect_stdout(output):
                    h.sessions(self.store)
                self.assertIn(expected, output.getvalue())
                if not isinstance(error, ProcessLookupError):
                    self.assertNotIn("supervisor stopped", output.getvalue())

    def test_synthetic_checkpoint_request_not_saved_as_user_instruction(self):
        self.request()
        self.event("UserPromptSubmit", prompt=h.CHECKPOINT_REQUEST)
        self.assertEqual(len(self.run.read()["prompts"]), 1)

    def test_malformed_checkpoint_is_not_trusted(self):
        for text in ("not json", "```ai-sub-handoff\n{}\n```", self.checkpoint(task_complete="false"),
                     self.checkpoint(next_steps=[], task_complete=False, waiting_for_user=False),
                     self.checkpoint(notes="not a list"), self.checkpoint(notes=[3])):
            self.assertIsNone(h.checkpoint_from(text))
        self.assertEqual(h.checkpoint_from(self.checkpoint())["notes"], [])

    def test_managed_arguments_keep_options_but_do_not_replay_prompt(self):
        options, prompt = h.managed_args("codex", ["--model=m1", "--sandbox", "read-only", "Fix bug"])
        self.assertEqual(prompt, "Fix bug")
        self.assertNotIn(prompt, options)
        self.assertIn("--no-daemon", options)
        self.assertIn("read-only", options)
        for args in (["resume", "--last"], ["--worktree"], ["-C", "/tmp"], ["--remote", "ws://host"],
                     ["--dangerously-bypass-hook-trust"], ["--config", "hooks=false"]):
            with self.assertRaises(app.UserError):
                h.managed_args("codex", args)
        for args in (["--print"], ["--resume", "id"], ["--bare"], ["--worktree"], ["--settings", "{}"]):
            with self.assertRaises(app.UserError):
                h.managed_args("claude", args)
        self.assertIn("--chrome", h.managed_args("claude", ["--chrome"])[0])

    def test_claude_resume_flags_open_the_first_launch_only(self):
        cases = {
            ("--resume",): ([], ["--resume"]),
            ("--chrome", "--resume"): (["--chrome"], ["--resume"]),
            ("--resume", "abc", "--chrome"): (["--chrome"], ["--resume", "abc"]),
            ("-r", "abc"): ([], ["-r", "abc"]),
            ("-rabc", "Fix bug"): (["Fix bug"], ["-rabc"]),
            ("-r-incident",): ([], ["-r-incident"]),
            ("-r=incident",): ([], ["-r=incident"]),
            ("--resume", "-"): ([], ["--resume", "-"]),
            ("--resume=abc", "Fix bug"): (["Fix bug"], ["--resume=abc"]),
            ("Fix bug", "--resume"): (["Fix bug"], ["--resume"]),
            ("--chrome", "-c"): (["--chrome"], ["-c"]),
            ("--continue", "--fork-session"): ([], ["--continue", "--fork-session"]),
            ("--resume", "abc", "--fork-session"): ([], ["--resume", "abc", "--fork-session"]),
            # A value option's value is never read as a resume flag or its ID.
            ("--permission-mode", "auto", "-r", "abc"): (["--permission-mode", "auto"], ["-r", "abc"]),
            ("--model", "opus", "--resume"): (["--model", "opus"], ["--resume"]),
        }
        for args, expected in cases.items():
            with self.subTest(args=args):
                rest, resume = h.initial_args("claude", list(args))
                self.assertEqual((rest, resume), expected)
                options, _ = h.managed_args("claude", rest)
                self.assertFalse(set(options) & {"--resume", "-r", "--continue", "-c", "--fork-session"})
        for args in (["--resume", "--continue"], ["-c", "-r"], ["-rabc", "-c"], ["--fork-session"], ["--continue=x"]):
            with self.subTest(args=args), self.assertRaises(app.UserError):
                h.initial_args("claude", args)
        # A resume start leaves the permission mode to Claude unless one is given.
        self.assertNotIn("--permission-mode", h.managed_args("claude", [], default_mode=False)[0])
        self.assertEqual(h.managed_args("claude", ["--permission-mode", "plan"], default_mode=False)[0],
                         ["--permission-mode", "plan"])
        launch = h.replacement_launch({"provider": "claude", "launch_options": ["--chrome"]}, {"provider": "claude"})
        self.assertEqual(launch["options"], ["--chrome", "--permission-mode", "manual"])
        # Codex resume is a native subcommand; managed mode still rejects it.
        self.assertEqual(h.initial_args("codex", ["resume", "--last"]), (["resume", "--last"], []))
        with self.assertRaises(app.UserError):
            h.managed_args("codex", h.initial_args("codex", ["resume", "--last"])[0])

    def resumed_run(self):
        run = h.Run.create(self.store, "claude", self.cwd)
        profile = self.store.profile("claude", "claude1") if "claude/claude1" in self.store.config()["profiles"] \
            else self.profile("claude1", "claude")
        attempt = run.begin(profile, resumed=True)
        def event(name, session, **extra):
            return h.hook_event(run, {"hook_event_name": name, "session_id": session, "cwd": str(self.cwd),
                                      "permission_mode": "default", **extra}, attempt)
        return run, event

    def test_resumed_launch_binds_the_resumed_session(self):
        run, event = self.resumed_run()
        output, _ = event("SessionStart", "old-session", source="resume")
        self.assertIn("supervised by ai-sub", json.dumps(output))
        state = run.read()
        self.assertEqual((state["session_id"], state["status"], state["fault"]), ("old-session", "monitoring", None))
        event("SessionStart", "other-session", source="resume")
        self.assertEqual(run.read()["session_id"], "old-session")
        self.assertIn("claude --resume", run.read()["fault"])

    def test_forked_resume_binds_the_new_fork_session(self):
        run, event = self.resumed_run()
        event("SessionStart", "fork-session", source="fork")
        state = run.read()
        self.assertEqual((state["session_id"], state["status"], state["fault"]), ("fork-session", "monitoring", None))
        # The picker path: a fresh session first, then the forked pick.
        run, event = self.resumed_run()
        event("SessionStart", "picker-session", source="startup")
        event("SessionStart", "fork-session", source="fork")
        self.assertEqual((run.read()["session_id"], run.read()["fault"]), ("fork-session", None))
        event("SessionStart", "another-fork", source="fork")
        self.assertEqual(run.read()["session_id"], "fork-session")
        self.assertIsNotNone(run.read()["fault"])

    def test_resume_picker_follows_one_pick_before_any_work(self):
        run, event = self.resumed_run()
        event("SessionStart", "picker-session", source="startup")
        event("SessionStart", "picked-session", source="resume")
        state = run.read()
        self.assertEqual((state["session_id"], state["fault"]), ("picked-session", None))
        event("UserPromptSubmit", "picked-session", prompt="Continue the import")
        self.assertEqual(run.read()["prompts"], ["Continue the import"])
        event("SessionStart", "third-session", source="resume")
        self.assertEqual(run.read()["session_id"], "picked-session")
        self.assertIsNotNone(run.read()["fault"])

    def test_resume_picker_cannot_rebind_after_work_starts(self):
        run, event = self.resumed_run()
        event("SessionStart", "first-session", source="startup")
        event("UserPromptSubmit", "first-session", prompt="Start something new")
        event("SessionStart", "later-session", source="resume")
        state = run.read()
        self.assertEqual(state["session_id"], "first-session")
        self.assertIsNotNone(state["fault"])

    def test_plain_launch_still_ignores_a_resumed_first_session(self):
        run = h.Run.create(self.store, "claude", self.cwd)
        attempt = run.begin(self.profile("claude1", "claude"))
        h.hook_event(run, {"hook_event_name": "SessionStart", "session_id": "old-session", "source": "resume",
                           "cwd": str(self.cwd)}, attempt)
        self.assertIsNone(run.read()["session_id"])

    def test_resume_stays_on_the_profile_that_holds_the_conversation(self):
        current = self.profile("current", "claude")
        standby = self.profile("midwest", "claude")
        self.save(current, 100)
        self.save(standby, 1)
        options, _ = h.managed_args("claude", [])
        with patch.object(app, "identity"), patch.object(app, "refresh"), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            target, launch, source = h.initial_profile(self.store, current, options, route=False)
        self.assertEqual((target, source), (current, None))
        self.assertEqual(launch["options"], options)
        self.assertIn("Resuming on claude/current", output.getvalue())

    def test_hook_overlay_does_not_bypass_native_trust_and_keeps_statusline(self):
        profile = self.profile("claude1", "claude")
        with patch.object(app, "binary", return_value="claude"):
            command, env = app.session_command(self.store, profile, [], h.hooks_for("claude"))
        settings = json.loads(command[2])
        self.assertIn("statusLine", settings)
        self.assertIn("Stop", settings["hooks"])
        self.assertNotIn("disableAllHooks", settings)
        plugin = Path(command[command.index("--plugin-dir") + 1])
        self.assertTrue((plugin / ".claude-plugin" / "plugin.json").is_file())
        self.assertEqual(env["AI_SUB_EXECUTABLE"], str(Path(app.__file__).resolve()))
        with patch.object(app, "binary", return_value="claude"):
            self.assertNotIn("--plugin-dir", app.session_command(self.store, profile, [])[0])
        with patch.object(app, "binary", return_value="codex"):
            command, env = app.session_command(self.store, self.one, [], h.hooks_for("codex"))
        self.assertNotIn("--dangerously-bypass-hook-trust", command)
        try:
            import tomllib
        except ImportError:
            return  # Native TOML parsing is also checked separately; Python 3.10 has no tomllib.
        for setting in command[2::2]:
            parsed = tomllib.loads(setting)
            self.assertTrue(parsed)

    def test_stop_timeout_never_uses_sigkill(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired("agent", 10)
        self.assertFalse(h.stop_child(process))
        process.terminate.assert_called_once()
        process.kill.assert_not_called()

    def test_partial_codex_hook_trust_fails_closed(self):
        hooks = h.hooks_for("codex")
        command = hooks["Stop"][0]["hooks"][0]["command"]
        metadata = [{"eventName": name[0].lower() + name[1:], "command": command,
                     "enabled": True, "source": "sessionFlags", "trustStatus": "trusted"} for name in hooks]
        rpc = Mock()
        rpc.__enter__ = Mock(return_value=rpc)
        rpc.__exit__ = Mock(return_value=False)
        rpc.request.return_value = {"data": [{"cwd": str(self.cwd), "errors": [], "hooks": metadata}]}
        with patch.object(app, "CodexRPC", return_value=rpc), patch.object(app, "binary", return_value="codex"):
            self.assertTrue(h.preflight(self.store, self.one, self.cwd))
            metadata[0]["trustStatus"] = "untrusted"
            self.assertFalse(h.preflight(self.store, self.one, self.cwd))
            metadata[0]["trustStatus"] = "trusted"
            metadata[0]["enabled"] = False
            self.assertFalse(h.preflight(self.store, self.one, self.cwd))

    def test_untrusted_hooks_and_switch_limit_cannot_request_handoff(self):
        self.attempt = self.run.begin(self.one, hooks_ok=False)
        self.event("SessionStart", source="startup")
        self.request()
        self.assertIsNone(self.run.read()["pending"])
        self.attempt = self.run.begin(self.one)
        self.event("SessionStart", source="startup")
        with self.run.edit() as state:
            state["switches"] = h.MAX_SWITCHES
        self.request()
        self.assertIsNone(self.run.read()["pending"])

    def test_completed_and_waiting_tasks_are_not_replayed(self):
        self.exercise_supervisor(task_complete=True)

    def test_waiting_for_user_is_not_automatically_continued(self):
        self.exercise_supervisor(waiting_for_user=True)

    def test_stop_hook_entrypoint_and_lease_with_real_subprocess(self):
        self.request()
        env = {**os.environ, "AI_SUB_HOME": str(self.store.home), "AI_SUB_RUN_DIR": str(self.run.directory),
               "AI_SUB_RUN_ATTEMPT": self.attempt}
        script = app.ROOT / "scripts" / "session_hook.py"
        child = subprocess.Popen([sys.executable, str(script)], env=env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        child.stdin.write(json.dumps({"hook_event_name": "Stop", "session_id": "main-session",
                                     "cwd": str(self.cwd), "last_assistant_message": self.checkpoint()}))
        child.stdin.close()
        deadline = time.monotonic() + 5
        while self.run.read().get("status") != "checkpoint ready" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(child.poll(), "Synchronous hook must hold the native CLI until the handoff is claimed")
        self.assertIsNotNone(h.claim_handoff(self.store, self.run))
        with self.run.edit() as state:
            state["active"] = False
        self.assertEqual(child.wait(timeout=5), 0)
        self.assertFalse(json.loads(child.stdout.read())["continue"])
        child.stdout.close()
        child.stderr.close()

    def test_supervisor_continues_codex_in_same_worktree_only_after_outgoing_exit(self):
        self.exercise_supervisor()

    def test_supervisor_continues_claude_in_same_worktree_only_after_outgoing_exit(self):
        self.one, self.two = self.profile("one", "claude"), self.profile("two", "claude")
        self.save(self.one, 91)
        self.save(self.two, 10)
        self.exercise_supervisor()

    def test_supervisor_resumes_claude_once_and_hands_off_without_resume(self):
        for resume in (["--resume", "old-session"], ["--resume"], ["--resume", "old-session", "--fork-session"]):
            with self.subTest(resume=resume):
                self.tmp = tempfile.TemporaryDirectory()
                self.addCleanup(self.tmp.cleanup)
                self.cwd = Path(self.tmp.name).resolve()
                self.store = app.Store(self.cwd / "private")
                with contextlib.redirect_stdout(io.StringIO()):
                    h.configure(self.store, "on")
                self.one, self.two = self.profile("one", "claude"), self.profile("two", "claude")
                self.save(self.two, 10)
                self.exercise_supervisor(resume=resume)

    def test_supervisor_allows_claude_worktree_tools_and_restarts_in_launch_directory(self):
        self.one, self.two = self.profile("one", "claude"), self.profile("two", "claude")
        self.save(self.one, 91)
        self.save(self.two, 10)
        self.exercise_supervisor(work_elsewhere=True)

    def test_supervisor_moves_codex_to_claude_with_native_options_and_preserved_edits(self):
        self.cross_fallback()
        self.exercise_supervisor(cross=True)

    def test_cross_provider_completed_task_starts_idle(self):
        self.cross_fallback()
        self.exercise_supervisor(cross=True, task_complete=True)

    def test_cross_provider_waiting_for_user_starts_idle(self):
        self.cross_fallback()
        self.exercise_supervisor(cross=True, waiting_for_user=True)

    def test_target_becomes_stale_during_exit_does_not_launch_claude(self):
        self.cross_fallback()
        self.exercise_supervisor(cross=True, stale_on_exit=True)

    def test_supervisor_skips_exhausted_claude_after_an_empty_usage_update(self):
        current = self.profile("current", "claude")
        standby = self.profile("midwest", "claude")
        self.save(current, 100)
        self.store.save(current, [], "claude-statusline", error="No subscription quota")
        self.save(standby, 1)
        fake = self.cwd / "claude"
        fake.write_text("#!" + sys.executable + "\n" + '''
import json, os, pathlib, sys
root = pathlib.Path.cwd()
assert os.environ['AI_SUB_PROFILE'] == 'claude/midwest'
assert sys.argv[-1] == 'Finish the authorized Foreman work'
assert sys.argv[sys.argv.index('--permission-mode') + 1] == 'auto'
state = json.loads((pathlib.Path(os.environ['AI_SUB_RUN_DIR']) / 'run.json').read_text())
assert state['startup_route'] == {'from_profile': 'claude/current', 'to_profile': 'claude/midwest'}
assert state['prompts'] == ['Finish the authorized Foreman work']
assert state.get('handoff_path') is None
(root / 'started-profile.txt').write_text(os.environ['AI_SUB_PROFILE'])
''')
        fake.chmod(0o700)
        with patch.object(app, "binary", return_value=str(fake)), patch.object(app, "identity"), \
                patch.object(app, "refresh"), patch.object(h, "monitor"), \
                patch.object(h.Path, "cwd", return_value=self.cwd), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(h.termios, "tcgetattr", return_value=[]), patch.object(h.termios, "tcsetattr"), \
                contextlib.redirect_stderr(io.StringIO()):
            result = h.supervise(self.store, current, ["--permission-mode", "auto", "Finish the authorized Foreman work"])
        self.assertEqual(result, 0)
        self.assertEqual((self.cwd / "started-profile.txt").read_text(), "claude/midwest")

    def test_split_scope_reads_the_limit_only_at_the_front(self):
        self.assertEqual(h.split_scope("claude", ["--stay", "--permission-mode", "auto", "Fix it"]),
                         (["--permission-mode", "auto", "Fix it"], {"stay": True}))
        self.assertEqual(h.split_scope("claude", ["--accounts", "tjm,midwest", "--accounts=work", "Fix it"]),
                         (["Fix it"], {"accounts": ["tjm", "midwest", "work"]}))
        self.assertEqual(h.split_scope("claude", ["--model", "opus", "Fix it"]), (["--model", "opus", "Fix it"], None))
        # Managed: one placed after the CLI's own options is an error, never silently moved (a bare --resume
        # would otherwise take the task as its search).
        for late in (["--resume", "--stay", "Continue"], ["--model", "opus", "--accounts=two", "Fix"]):
            with self.assertRaisesRegex(app.UserError, "Put --stay or --accounts first", msg=late):
                h.split_scope("claude", late)
        # After -- it is the task's text, and unmanaged launches leave a later one alone (a system prompt's value).
        self.assertEqual(h.split_scope("claude", ["--stay", "--", "--stay"]), (["--", "--stay"], {"stay": True}))
        self.assertEqual(h.split_scope("claude", ["--append-system-prompt", "--stay", "Task"], strict=False),
                         (["--append-system-prompt", "--stay", "Task"], None))
        for bad in (["--accounts"], ["--accounts", "--stay"], ["--accounts", "a,,b"], ["--stay", "--accounts", "a"]):
            with self.assertRaises(app.UserError, msg=bad):
                h.split_scope("claude", bad)

    def limited(self, allowed):
        """Limit the fixture run and let a hook record it against its native session (main-session)."""
        with self.run.edit() as state:
            state.update(allowed_profiles=allowed, scope_explicit=True)
        self.event("UserPromptSubmit")

    def reopen(self, session, source="resume", parent=None, fork=False, explicit=None):
        run = h.Run.create(self.store, "codex", self.cwd)
        attempt = run.begin(self.one, resumed=True)
        with run.edit() as state:
            state.update(allowed_profiles=explicit, scope_explicit=explicit is not None,
                         resume_parent=parent, resume_fork=fork)
        h.hook_event(run, {"hook_event_name": "SessionStart", "session_id": session, "source": source,
                           "cwd": str(self.cwd), "permission_mode": "default"}, attempt)
        return run, attempt

    def test_a_resumed_conversation_keeps_its_earlier_limit(self):
        self.limited(["codex/one"])
        self.assertEqual(self.reopen("main-session")[0].read()["allowed_profiles"], ["codex/one"])
        # A limit given on the resuming launch itself wins; an unrelated conversation has none.
        self.assertEqual(self.reopen("main-session", explicit=["codex/one", "codex/two"])[0].read()["allowed_profiles"],
                         ["codex/one", "codex/two"])
        self.assertIsNone(self.reopen("another-session")[0].read()["allowed_profiles"])

    def test_a_fork_takes_its_parents_limit_and_an_unknown_parent_fails_closed(self):
        self.limited(["codex/one"])
        forked, _ = self.reopen("fork-1", source="fork", parent="main-session", fork=True)
        self.assertEqual(forked.read()["allowed_profiles"], ["codex/one"])
        # Its own id is recorded too, so resuming the fork later keeps the limit.
        self.assertEqual(self.reopen("fork-1")[0].read()["allowed_profiles"], ["codex/one"])
        picked, _ = self.reopen("fork-2", source="fork", parent=None, fork=True)
        self.assertEqual(picked.read()["allowed_profiles"], ["codex/one"])  # stays on its own account
        self.assertIn("could not be confirmed", picked.read()["recovery_note"])
        # A fork opened by a --resume search (not an exact id) cannot be matched either: it stays.
        searched, _ = self.reopen("fork-3", source="fork", parent="Cardex report", fork=True)
        self.assertEqual(searched.read()["allowed_profiles"], ["codex/one"])
        # An exact id with no record was not a limited conversation: its fork is not limited.
        free, _ = self.reopen("fork-4", source="fork", parent="02024e0b-cc94-4dc4-8b67-f9b389f15e05", fork=True)
        self.assertIsNone(free.read()["allowed_profiles"])

    def test_resuming_the_outgoing_conversation_after_a_handoff_keeps_the_limit(self):
        self.limited(["codex/one", "codex/two"])
        attempt = self.run.begin(self.two)  # the replacement on two opens a new native session
        h.hook_event(self.run, {"hook_event_name": "SessionStart", "session_id": "replacement-session",
                                "source": "startup", "cwd": str(self.cwd), "permission_mode": "default"}, attempt)
        for session in ("main-session", "replacement-session"):
            self.assertEqual(self.reopen(session)[0].read()["allowed_profiles"], ["codex/one", "codex/two"], session)

    def test_an_unreadable_limit_record_keeps_a_resumed_session_on_its_account(self):
        (self.store.home / h.SCOPE_INDEX).write_text("{not json")
        run, _ = self.reopen("main-session")
        self.assertEqual(run.read()["allowed_profiles"], ["codex/one"])

    def test_no_handoff_is_queued_before_a_resume_picker_opens_the_conversation(self):
        self.limited(["codex/one"])
        run = h.Run.create(self.store, "codex", self.cwd)
        attempt = run.begin(self.one, resumed=True)
        with run.edit() as state:
            state.update(allowed_profiles=None, scope_explicit=False, resume_parent=None, resume_fork=False)
        # The picker's own temporary session starts first (source startup): the resume is still pending.
        h.hook_event(run, {"hook_event_name": "SessionStart", "session_id": "picker-temp", "source": "startup",
                           "cwd": str(self.cwd), "permission_mode": "default"}, attempt)
        with patch.object(app, "refresh"), patch.object(app, "identity"):
            h.poll_quota(self.store, run, self.one, attempt)
        self.assertIsNone(run.read()["pending"])
        # A handoff queued anyway (an older supervisor) is withdrawn once the limited conversation opens.
        with run.edit() as state:
            state["pending"] = {"target": "codex/two", "fingerprint": h.fingerprint(self.two), "requested": time.time()}
        h.hook_event(run, {"hook_event_name": "SessionStart", "session_id": "main-session", "source": "resume",
                           "cwd": str(self.cwd), "permission_mode": "default"}, attempt)
        self.assertEqual(run.read()["allowed_profiles"], ["codex/one"])
        self.assertIsNone(run.read()["pending"])

    def test_claiming_a_handoff_rechecks_the_limit(self):
        self.ready()
        self.assertEqual(self.run.read()["pending"]["target"], "codex/two")
        with self.run.edit() as state:
            state["allowed_profiles"] = ["codex/one"]
        with patch.object(app, "refresh"), patch.object(app, "identity"):
            self.assertIsNone(h.claim_handoff(self.store, self.run))
        self.assertIsNone(self.run.read()["pending"])

    def test_an_in_session_branch_of_a_limited_run_keeps_the_limit_when_resumed(self):
        self.limited(["codex/one"])
        # A native /branch inside the running session starts a new conversation id.
        self.event("SessionStart", session_id="branch-1", source="resume")
        self.assertEqual(self.reopen("branch-1")[0].read()["allowed_profiles"], ["codex/one"])

    def test_an_in_session_resume_never_widens_another_conversations_limit(self):
        with h.scope_index(self.store.home) as index:
            index["conversation-y"] = ["codex/one"]
        self.limited(["codex/one", "codex/two"])  # conversation X (main-session) allows one and two
        self.event("SessionStart", session_id="conversation-y", source="resume")  # /resume Y inside X's session
        self.assertEqual(self.reopen("conversation-y")[0].read()["allowed_profiles"], ["codex/one"])
        # A limit named on a launch that opens Y does replace Y's record.
        self.reopen("conversation-y", explicit=["codex/one", "codex/two"])
        self.assertEqual(self.reopen("conversation-y")[0].read()["allowed_profiles"], ["codex/one", "codex/two"])

    def test_a_branch_after_an_in_session_resume_takes_the_resumed_conversations_limit(self):
        for run_limit in (["codex/one", "codex/two"], None):
            with self.subTest(run_limit=run_limit):
                with h.scope_index(self.store.home) as index:
                    index.clear()
                    index["conversation-y"] = ["codex/one"]
                with self.run.edit() as state:
                    state.update(allowed_profiles=run_limit, scope_explicit=run_limit is not None,
                                 scoped_sessions=[], conversation_scope=run_limit)
                    state.pop("conversation_scope")
                self.event("UserPromptSubmit")
                self.event("SessionStart", session_id="conversation-y", source="resume")  # /resume Y
                self.event("SessionStart", session_id="branch-z", source="resume")        # /branch Y into Z
                reopened, attempt = self.reopen("branch-z")
                self.assertEqual(reopened.read()["allowed_profiles"], ["codex/one"])
                with reopened.edit() as state:
                    state.update(session_id="branch-z", resume_launch="bound")
                with patch.object(app, "refresh"), patch.object(app, "identity"):
                    h.poll_quota(self.store, reopened, self.one, attempt)
                self.assertIsNone(reopened.read()["pending"])

    def test_returning_to_the_runs_own_conversation_restores_its_limit_for_later_branches(self):
        with h.scope_index(self.store.home) as index:
            index["conversation-y"] = ["codex/one", "codex/two"]
        self.limited(["codex/one"])                                                   # X: --stay
        self.event("SessionStart", session_id="conversation-y", source="resume")      # /resume Y (wider)
        self.event("SessionStart", session_id="main-session", source="resume")        # back to X
        self.event("SessionStart", session_id="branch-z", source="resume")            # /branch X into Z
        self.assertEqual(self.reopen("branch-z")[0].read()["allowed_profiles"], ["codex/one"])

    def test_only_the_exact_hyphenated_id_counts_as_a_conversation_id(self):
        canonical = "02024e0b-cc94-4dc4-8b67-f9b389f15e05"
        self.assertTrue(h.is_session_id(canonical) and h.is_session_id(canonical.upper()))
        for name in ("a" * 32, "{" + canonical + "}", "urn:uuid:" + canonical, "Cardex report", None):
            self.assertFalse(h.is_session_id(name), name)
        self.limited(["codex/one"])
        named, _ = self.reopen("fork-5", source="fork", parent="a" * 32, fork=True)
        self.assertEqual(named.read()["allowed_profiles"], ["codex/one"])  # a name, not an id: stays
        # A differently cased real id still finds its record.
        with h.scope_index(self.store.home) as index:
            index[canonical] = ["codex/one", "codex/two"]
        cased, _ = self.reopen("fork-6", source="fork", parent=canonical.upper(), fork=True)
        self.assertEqual(cased.read()["allowed_profiles"], ["codex/one", "codex/two"])

    def test_resume_parent_reads_every_resume_spelling(self):
        self.assertEqual(h.resume_parent(["--resume", "abc", "--fork-session"]), ("abc", True))
        self.assertEqual(h.resume_parent(["-rabc"]), ("abc", False))
        self.assertEqual(h.resume_parent(["--resume=abc"]), ("abc", False))
        self.assertEqual(h.resume_parent(["--resume", "--fork-session"]), (None, True))
        self.assertEqual(h.resume_parent(["--continue"]), (None, False))

    def test_managed_args_take_one_literal_task_after_the_separator(self):
        rest, _ = h.split_scope("claude", ["--stay", "--", "--looks-like-an-option"])
        self.assertEqual(h.managed_args("claude", rest), (["--permission-mode", "manual"], "--looks-like-an-option"))
        with self.assertRaises(app.UserError):
            h.managed_args("claude", ["--", "one", "two"])

    def test_allowed_profiles_always_include_the_start_and_refuse_unknown_names(self):
        self.assertIsNone(h.allowed_profiles(self.store, self.one, None))
        self.assertEqual(h.allowed_profiles(self.store, self.one, {"stay": True}), ["codex/one"])
        self.assertEqual(h.allowed_profiles(self.store, self.one, {"accounts": ["two", "one"]}), ["codex/one", "codex/two"])
        with self.assertRaises(app.UserError) as caught:
            h.allowed_profiles(self.store, self.one, {"accounts": ["nobody"]})
        self.assertIn("no codex account named nobody", str(caught.exception))

    def test_a_session_that_stays_never_requests_a_handoff(self):
        with self.run.edit() as state:
            state["allowed_profiles"] = ["codex/one"]
        self.request()
        state = self.run.read()
        self.assertIsNone(state["pending"])
        self.assertEqual(state["status"], "quota threshold reached; no eligible standby (stays on codex/one)")

    def test_a_limited_session_hands_off_only_to_a_named_account(self):
        three = self.profile("three")
        self.save(three, 30)  # two (10% used) would win, but this session may use only three.
        with self.run.edit() as state:
            state["allowed_profiles"] = ["codex/one", "codex/three"]
        self.request()
        self.assertEqual(self.run.read()["pending"]["target"], "codex/three")
        # The limit belongs to the run: a new attempt (after a handoff) keeps it.
        self.run.begin(three)
        self.assertEqual(self.run.read()["allowed_profiles"], ["codex/one", "codex/three"])

    def test_startup_routing_respects_the_session_limit(self):
        options, _ = h.managed_args("codex", [])
        self.save(self.one, 100)
        with patch.object(app, "identity"), patch.object(app, "refresh"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(h.initial_profile(self.store, self.one, options)[0], self.two)
            self.assertEqual(h.initial_profile(self.store, self.one, options, allowed=["codex/one"])[0], self.one)

    def test_supervisor_keeps_the_limit_out_of_the_native_cli_and_on_the_run(self):
        current = self.profile("current", "claude")
        self.profile("midwest", "claude")
        self.save(current, 10)
        fake = self.cwd / "claude"
        fake.write_text("#!" + sys.executable + "\n" + '''
import json, os, pathlib, sys, time
assert '--accounts' not in sys.argv and 'midwest' not in sys.argv, sys.argv
run_json = pathlib.Path(os.environ['AI_SUB_RUN_DIR']) / 'run.json'
deadline = time.time() + 5
while json.loads(run_json.read_text()).get('child_pid') != os.getpid() and time.time() < deadline:
    time.sleep(.02)
state = json.loads(run_json.read_text())
(pathlib.Path.cwd() / 'allowed.json').write_text(json.dumps(state['allowed_profiles']))
''')
        fake.chmod(0o700)
        with patch.object(app, "binary", return_value=str(fake)), patch.object(app, "identity"), \
                patch.object(app, "refresh"), patch.object(h, "monitor"), \
                patch.object(h.Path, "cwd", return_value=self.cwd), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(h.termios, "tcgetattr", return_value=[]), patch.object(h.termios, "tcsetattr"), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            result = h.supervise(self.store, current, ["--accounts", "midwest", "--permission-mode", "auto", "Fix it"])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads((self.cwd / "allowed.json").read_text()), ["claude/current", "claude/midwest"])
        self.assertIn("automatic handoffs for this session: only claude/current, claude/midwest", output.getvalue())

    def test_a_task_that_looks_like_an_option_reaches_the_native_cli_as_the_task(self):
        current = self.profile("current", "claude")
        self.save(current, 10)
        fake = self.cwd / "claude"
        fake.write_text("#!" + sys.executable + "\n" + '''
import json, os, pathlib, sys, time
run_json = pathlib.Path(os.environ['AI_SUB_RUN_DIR']) / 'run.json'
deadline = time.time() + 5
while json.loads(run_json.read_text()).get('child_pid') != os.getpid() and time.time() < deadline:
    time.sleep(.02)
(pathlib.Path.cwd() / 'argv.json').write_text(json.dumps(sys.argv[1:]))
''')
        fake.chmod(0o700)
        with patch.object(app, "binary", return_value=str(fake)), patch.object(app, "identity"), \
                patch.object(app, "refresh"), patch.object(h, "monitor"), \
                patch.object(h.Path, "cwd", return_value=self.cwd), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(h.termios, "tcgetattr", return_value=[]), patch.object(h.termios, "tcsetattr"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(h.supervise(self.store, current, ["--stay", "--", "--help"]), 0)
            self.assertEqual(json.loads((self.cwd / "argv.json").read_text())[-2:], ["--", "--help"])
            # A literal task shaped like a native command is still the task.
            self.assertEqual(h.supervise(self.store, current, ["--stay", "--", "mcp"]), 0)
            self.assertEqual(json.loads((self.cwd / "argv.json").read_text())[-2:], ["--", "mcp"])
            for literal in ("--settings", "--settings={}"):
                self.assertEqual(h.supervise(self.store, current, ["--stay", "--", literal]), 0)
                self.assertEqual(json.loads((self.cwd / "argv.json").read_text())[-2:], ["--", literal])
        for literal in ("--help", "login"):
            with self.assertRaisesRegex(app.UserError, "cannot be combined with --resume"):
                with patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True):
                    h.supervise(self.store, current, ["--resume", "abc", "--", literal])

    def test_supervisor_resumes_on_the_account_that_holds_the_conversation(self):
        current = self.profile("current", "claude")
        standby = self.profile("midwest", "claude")
        self.save(current, 100)
        self.save(standby, 1)
        fake = self.cwd / "claude"
        fake.write_text("#!" + sys.executable + "\n" + '''
import json, os, pathlib, sys
state = json.loads((pathlib.Path(os.environ['AI_SUB_RUN_DIR']) / 'run.json').read_text())
assert sys.argv[-2:] == ['--resume', 'old-session'], sys.argv
assert 'startup_route' not in state
assert state['resume_launch'] == 'pending'
import time
run_json = pathlib.Path(os.environ['AI_SUB_RUN_DIR']) / 'run.json'
deadline = time.time() + 5  # The supervisor records the child right after starting it.
while json.loads(run_json.read_text()).get('child_pid') != os.getpid() and time.time() < deadline:
    time.sleep(.02)
assert json.loads(run_json.read_text()).get('child_pid') == os.getpid(), 'child_pid not recorded'
(pathlib.Path.cwd() / 'started-profile.txt').write_text(os.environ['AI_SUB_PROFILE'])
''')
        fake.chmod(0o700)
        with patch.object(app, "binary", return_value=str(fake)), patch.object(app, "identity"), \
                patch.object(app, "refresh"), patch.object(h, "monitor"), \
                patch.object(h.Path, "cwd", return_value=self.cwd), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(h.termios, "tcgetattr", return_value=[]), patch.object(h.termios, "tcsetattr"), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            result = h.supervise(self.store, current, ["--chrome", "--resume", "old-session"])
        self.assertEqual(result, 0)
        self.assertEqual((self.cwd / "started-profile.txt").read_text(), "claude/current")
        self.assertIn("Resuming on claude/current", output.getvalue())

    def test_startup_route_that_goes_stale_opens_the_selected_account(self):
        def expire(standby):
            # The cached standby reading expires during the final identity check.
            self.save(standby, 1, observed=time.time() - 301)
        self.startup_route_falls_back(expire)

    def test_startup_route_whose_final_identity_check_fails_opens_the_selected_account(self):
        def fail(standby):
            raise app.LoginNeeded("claude/midwest is signed out", standby)
        self.startup_route_falls_back(fail)

    def startup_route_falls_back(self, final_check):
        current = self.profile("current", "claude")
        standby = self.profile("midwest", "claude")
        self.save(current, 100)
        self.save(standby, 1)
        checks = []
        def identity(store, profile):
            checks.append(app.profile_key(profile))
            if checks[-1] == "claude/midwest" and checks.count("claude/midwest") == 2:
                final_check(standby)
        fake = self.cwd / "claude"
        fake.write_text("#!" + sys.executable + "\n" + '''
import json, os, pathlib, sys
state = json.loads((pathlib.Path(os.environ['AI_SUB_RUN_DIR']) / 'run.json').read_text())
assert sys.argv[-1] == 'Finish the authorized work', sys.argv
assert sys.argv[sys.argv.index('--permission-mode') + 1] == 'auto', sys.argv
assert 'startup_route' not in state
(pathlib.Path.cwd() / 'started-profile.txt').write_text(os.environ['AI_SUB_PROFILE'])
''')
        fake.chmod(0o700)
        with patch.object(app, "binary", return_value=str(fake)), patch.object(app, "identity", side_effect=identity), \
                patch.object(app, "refresh"), patch.object(h, "monitor"), \
                patch.object(h.Path, "cwd", return_value=self.cwd), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(h.termios, "tcgetattr", return_value=[]), patch.object(h.termios, "tcsetattr"), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            result = h.supervise(self.store, current, ["--permission-mode", "auto", "Finish the authorized work"])
        self.assertEqual(result, 0)
        self.assertEqual((self.cwd / "started-profile.txt").read_text(), "claude/current")
        self.assertIn("claude/midwest no longer qualifies; starting claude/current instead", output.getvalue())

    def test_replacement_sign_in_failure_keeps_the_checkpoint_and_is_not_retried(self):
        self.one, self.two = self.profile("one", "claude"), self.profile("two", "claude")
        self.save(self.two, 10)
        self.exercise_supervisor(resume=["--resume", "old-session"], login_fails_on_exit=True)

    def exercise_supervisor(self, cross=False, stale_on_exit=False, work_elsewhere=False, resume=None,
                            login_fails_on_exit=False, **checkpoint_options):
        # This fixture exercises a limit reached during work, after startup routing.
        self.save(self.one, 10)
        fake = self.cwd / "fake-cli"
        fake.write_text("#!" + sys.executable + "\n" + '''
import json, os, pathlib, signal, subprocess, sys, time
root = pathlib.Path.cwd()
state_path = pathlib.Path(os.environ["AI_SUB_RUN_DIR"]) / "run.json"
def state(): return json.loads(state_path.read_text())
assert pathlib.Path(sys.argv[0]).name == state()["provider"]
def record(text):
    with (root / "order.txt").open("a") as f: f.write(text + "\\n")
MODE = "plan" if RESUME_ARGS else "default"  # A resumed conversation restored in plan mode.
def hook(event, **extra):
    data = {"hook_event_name": event, "session_id": os.environ["AI_SUB_PROFILE"],
            "cwd": str(pathlib.Path.cwd()), "source": "startup", "permission_mode": MODE, **extra}
    return subprocess.run([sys.executable, HOOK], input=json.dumps(data), text=True,
                          capture_output=True, timeout=30)
def shutdown(*args):
    record("outgoing exited")
    sys.exit(0)
if os.environ["AI_SUB_PROFILE"].endswith("/one"):
    signal.signal(signal.SIGTERM, shutdown)
    record("outgoing started")
    if RESUME_ARGS:
        # Resume flags come last, so a bare --resume cannot swallow the prompt.
        assert sys.argv[-len(RESUME_ARGS):] == RESUME_ARGS, sys.argv
        assert sys.argv[-len(RESUME_ARGS) - 1] == "Fix bug without deploying", sys.argv
        assert "--permission-mode" not in sys.argv, sys.argv  # Claude restores the saved mode.
        hook("SessionStart", source="fork" if "--fork-session" in RESUME_ARGS else "resume")
    else:
        hook("SessionStart")
    deadline = time.time() + 8
    while not state().get("pending") and time.time() < deadline: time.sleep(.02)
    assert state().get("pending"), "No handoff request"
    hook("PreToolUse", tool_use_id="edit")
    if WORK_ELSEWHERE:
        worktree = root / ".claude" / "worktrees" / "agent-one"
        worktree.mkdir(parents=True)
        os.chdir(worktree)
        hook("SubagentStart", agent_id="worker")
        hook("PreToolUse", tool_use_id="worker-edit", agent_id="worker")
        (worktree / "worktree-edit.txt").write_text("Keep this worktree edit")
        hook("PostToolUse", tool_use_id="worker-edit", agent_id="worker")
        hook("SubagentStop", agent_id="worker")
    (root / "unfinished.txt").write_text("Keep this edit")
    hook("PostToolUse", tool_use_id="edit")
    hook("Stop", last_assistant_message=CHECKPOINT, background_tasks=[], session_crons=[])
    # The supervisor must stop this process before creating its replacement.
    time.sleep(10)
    sys.exit(3)
else:
    record("replacement started")
    assert "outgoing exited" in (root / "order.txt").read_text()
    assert (root / "unfinished.txt").read_text() == "Keep this edit"
    assert str(root) == state()["cwd"]
    if WORK_ELSEWHERE:
        assert (root / ".claude/worktrees/agent-one/worktree-edit.txt").read_text() == "Keep this worktree edit"
    saved = json.loads(pathlib.Path(state()["handoff_path"]).read_text())
    assert saved["checkpoint"]["constraints"] == ["Do not deploy"]
    assert saved["user_prompts"] == ["Fix bug without deploying"]
    assert "Fix bug without deploying" not in sys.argv
    if RESUME_ARGS:  # The mode the resumed session reported carries to the next account.
        assert sys.argv[sys.argv.index("--permission-mode") + 1] == "plan", sys.argv
    if state()["provider"] == "claude":  # Codex uses -c for its own config overrides.
        assert not set(sys.argv) & {"--resume", "-r", "--continue", "-c", "--fork-session", "old-session"}, sys.argv
    assert any("Continue the existing task" in arg for arg in sys.argv) == SHOULD_CONTINUE
    assert saved["to_profile"] == os.environ["AI_SUB_PROFILE"]
    if saved["from_profile"].startswith("codex/") and state()["provider"] == "claude":
        assert not any(a in sys.argv for a in ("--sandbox", "--ask-for-approval", "--no-daemon", "--model", "--search"))
        assert sys.argv[sys.argv.index("--permission-mode") + 1] == "manual"
        settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
        assert settings["sandbox"]["enabled"] is True
        assert settings["sandbox"]["failIfUnavailable"] is True
        assert settings["sandbox"]["allowUnsandboxedCommands"] is False
        assert settings["sandbox"]["autoAllowBashIfSandboxed"] is False
        assert "Bash" in settings["permissions"]["ask"]
        assert "statusLine" in settings and "StopFailure" in settings["hooks"]
        assert "Interrupt" not in settings["hooks"]
        assert os.environ["CLAUDE_CONFIG_DIR"] == CLAUDE_HOME
    hook("SessionStart")
    (root / "continued.txt").write_text(saved["checkpoint"]["next_steps"][0])
    sys.exit(0)
'''.replace("HOOK", repr(str(app.ROOT / "scripts" / "session_hook.py")))
             .replace("CHECKPOINT", repr(self.checkpoint(**checkpoint_options)))
             .replace("CLAUDE_HOME", repr(str(self.store.profile("claude", "two")["home"]) if cross else ""))
             .replace("WORK_ELSEWHERE", repr(work_elsewhere))
             .replace("RESUME_ARGS", repr(resume))
             .replace("SHOULD_CONTINUE", repr(not any(checkpoint_options.values()))))
        fake.chmod(0o700)
        for provider in app.PROVIDERS:
            (self.cwd / provider).symlink_to(fake)

        def fast_monitor(store, run, profile, stopped, attempt):
            if app.profile_key(profile) == app.profile_key(self.one):
                self.save(self.one, 91)
            while not stopped.is_set():
                h.poll_quota(store, run, profile, attempt)
                stopped.wait(.02)

        def identity(store, profile):
            exited = (self.cwd / "order.txt").exists() and "outgoing exited" in (self.cwd / "order.txt").read_text()
            if stale_on_exit and exited:
                self.save(profile, 10, observed=time.time() - 301)
            if login_fails_on_exit and exited:
                raise app.LoginNeeded(f"{app.profile_key(profile)} is signed out.", profile)

        with patch.object(app, "binary", side_effect=lambda provider: str(self.cwd / provider)), \
                patch.object(app, "identity", side_effect=identity), \
                patch.object(app, "refresh"), patch.object(h, "monitor", side_effect=fast_monitor), \
                patch.object(h, "preflight", return_value=True), \
                patch.object(h.Path, "cwd", return_value=self.cwd), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(h.termios, "tcgetattr", return_value=[]), patch.object(h.termios, "tcsetattr"), \
                contextlib.redirect_stderr(io.StringIO()):
            extra = ["--model", "codex-model", "--search"] if cross else []
            if login_fails_on_exit:
                # The shell wrapper retries LoginNeeded by rerunning the original
                # arguments; after a handoff that would replay the prompt and --resume.
                with self.assertRaisesRegex(app.UserError, "checkpoint retained") as raised:
                    h.supervise(self.store, self.one, ["Fix bug without deploying"] + (resume or []))
                self.assertNotIsInstance(raised.exception, app.LoginNeeded)
                self.assertEqual((self.cwd / "order.txt").read_text().splitlines(), ["outgoing started", "outgoing exited"])
                return
            if stale_on_exit:
                with self.assertRaisesRegex(app.UserError, "Replacement no longer qualifies"):
                    h.supervise(self.store, self.one, extra + ["Fix bug without deploying"])
                self.assertEqual((self.cwd / "order.txt").read_text().splitlines(), ["outgoing started", "outgoing exited"])
                self.assertFalse((self.cwd / "continued.txt").exists())
                self.assertEqual(len(list((self.store.home / "runs").glob("*/handoff-1.json"))), 1)
                return
            result = h.supervise(self.store, self.one, extra + ["Fix bug without deploying"] + (resume or []))
        self.assertEqual(result, 0)
        self.assertEqual((self.cwd / "order.txt").read_text().splitlines(),
                         ["outgoing started", "outgoing exited", "replacement started"])
        self.assertEqual((self.cwd / "continued.txt").read_text(), "Run the targeted regression check")


if __name__ == "__main__":
    unittest.main()
