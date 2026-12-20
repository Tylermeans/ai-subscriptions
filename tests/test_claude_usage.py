import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ai_sub as app
import handoff as h


class ClaudeUsageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = app.Store(Path(temporary.name) / "state")
        self.source = self.store.add("claude", "source", email="source@example.com")
        self.target = self.store.add("claude", "target", email="target@example.com")
        with self.store.edit() as config:
            for profile in config["profiles"].values():
                profile["verified_email"] = profile["email"]
        self.source = self.store.profile("claude", "source")
        self.target = self.store.profile("claude", "target")

    def report(self, used=76.1, scoped=None):
        reset = time.time() + 86400
        limits = {"five_hour": None, "seven_day": {"utilization": 77,
                  "utilization_precise": used, "resets_at": reset}, "limits": []}
        if scoped is not None:
            limits["limits"] = [{"kind": "weekly_scoped", "group": "weekly",
                "percent": scoped, "resets_at": reset,
                "scope": {"model": {"display_name": "Example model"}}}]
        return {"rate_limits_available": True, "rate_limits": limits}

    def save(self, profile, report):
        windows, blocked = app.usage_windows(report)
        self.store.save(profile, windows, "claude-usage", blocked=blocked)

    def test_explicit_absent_short_window_qualifies_but_missing_keys_do_not(self):
        self.save(self.target, self.report())
        sample = self.store.latest(self.target)
        self.assertEqual(sample["windows"][0]["used"], 76.1)
        self.assertTrue(h.eligible(self.store, self.source, self.target, 95))
        self.store.save(self.target, sample["windows"], "claude-probe")
        self.assertFalse(h.eligible(self.store, self.source, self.target, 95))
        report = self.report()
        del report["rate_limits"]["five_hour"]
        with self.assertRaises(app.UserError):
            app.usage_windows(report)
        report["rate_limits"] = None
        with self.assertRaises(app.UserError):
            app.usage_windows(report)

    def test_scoped_limits_and_provider_blocks_remain_ineligible(self):
        for scoped in (95, 100):
            with self.subTest(scoped=scoped):
                self.save(self.target, self.report(scoped=scoped))
                self.assertFalse(h.eligible(self.store, self.source, self.target, 95))
        report = self.report()
        report["rate_limits"]["extra_usage"] = {"spend_limit_reached": True}
        self.save(self.target, report)
        self.assertFalse(h.eligible(self.store, self.source, self.target, 95))

    def test_malformed_expired_and_unknown_scoped_values_never_qualify(self):
        for change in ({"percent": None}, {"percent": True}, {"resets_at": "invalid"}):
            report = self.report(scoped=50)
            report["rate_limits"]["limits"][0].update(change)
            with self.subTest(change=change), self.assertRaises(app.UserError):
                app.usage_windows(report)
        report = self.report()
        report["rate_limits"]["seven_day"]["resets_at"] = time.time() - 1
        self.save(self.target, report)
        self.assertFalse(h.eligible(self.store, self.source, self.target, 95))

    def test_model_scoped_is_read_even_when_limits_only_has_the_global_row(self):
        report = self.report()
        reset = "2099-12-11T11:59:59.895235-05:00"
        report["rate_limits"]["limits"] = [{"kind": "weekly_all", "group": "weekly",
            "percent": 77, "resets_at": reset}]
        report["rate_limits"]["model_scoped"] = [{"display_name": "Another model",
            "utilization": 100, "resets_at": reset}]
        self.save(self.target, report)
        sample = self.store.latest(self.target)
        self.assertEqual(sample["windows"][-1]["used"], 100)
        self.assertFalse(h.eligible(self.store, self.source, self.target, 95))
        report["rate_limits"]["model_scoped"][0]["resets_at"] = "2099-12-11T11:59:59"
        with self.assertRaises(app.UserError):
            app.usage_windows(report)

    def test_95_percent_requests_checkpoint_with_weekly_only_standby(self):
        with contextlib.redirect_stdout(io.StringIO()):
            h.configure(self.store, "on", "claude", threshold=95)
        run = h.Run.create(self.store, "claude", self.store.home)
        attempt = run.begin(self.source)
        h.hook_event(run, {"hook_event_name": "SessionStart", "session_id": "session",
                          "source": "startup"}, attempt)
        self.save(self.target, self.report(30))
        with patch.object(app, "identity"), patch.object(app, "refresh"):
            self.save(self.source, self.report(94.99))
            h.poll_quota(self.store, run, self.source)
            self.assertIsNone(run.read()["pending"])
            self.save(self.source, self.report(95))
            h.poll_quota(self.store, run, self.source)
            self.assertEqual(run.read()["pending"]["target"], "claude/target")
            self.save(self.target, self.report(30, scoped=100))
            h.poll_quota(self.store, run, self.source)
            self.assertIsNone(run.read()["pending"])

    def test_statusline_keeps_scoped_data_without_refreshing_its_age_or_block(self):
        self.save(self.source, self.report(76, scoped=100))
        before = self.store.latest(self.source)
        with patch.dict(os.environ, {"AI_SUB_PROFILE_GENERATION": "1"}):
            app.statusline(self.store, self.source, json.dumps({"rate_limits": {
                "seven_day": {"used_percentage": 80, "resets_at": time.time() + 86400}}}))
        after = self.store.latest(self.source)
        self.assertEqual(after["observed"], before["observed"])
        self.assertEqual(after["windows"][0]["used"], 80)
        self.assertEqual(after["windows"][1]["used"], 100)
        self.assertFalse(h.eligible(self.store, self.target, self.source, 95))

    def test_native_protocol_reads_usage_without_sending_any_model_message(self):
        executable = self.store.home / "fake-claude"
        record = self.store.home / "requests.jsonl"
        executable.write_text(f'''#!{sys.executable}
import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    with open({str(record)!r}, 'a') as log:
        log.write(json.dumps({{'request':request, 'args':sys.argv[1:],
            'config':os.environ.get('CLAUDE_CONFIG_DIR'),
            'nested':os.environ.get('CLAUDECODE')}}) + '\\n')
    response = {self.report()!r} if request['request']['subtype'] == 'get_usage' else {{}}
    print(json.dumps({{'type':'control_response', 'response':{{'subtype':'success',
        'request_id':request['request_id'], 'response':response}}}}), flush=True)
''')
        executable.chmod(0o700)
        with patch.object(app, "binary", return_value=str(executable)), patch.object(app, "identity"), \
                patch.dict(os.environ, {"CLAUDECODE": "1"}):
            app.refresh(self.store, self.target)
        records = [json.loads(line) for line in record.read_text().splitlines()]
        self.assertEqual([r["request"]["request"]["subtype"] for r in records], ["initialize", "get_usage"])
        self.assertTrue(records[-1]["request"]["request"]["skip_behaviors"])
        self.assertTrue(all(r["request"]["type"] == "control_request" for r in records))
        self.assertEqual(records[0]["config"], self.target["home"])
        self.assertIsNone(records[0]["nested"])
        self.assertNotIn("--model", records[0]["args"])
        self.assertTrue(h.eligible(self.store, self.source, self.target, 95))

    def test_explicit_logout_works_without_quota_or_identity_and_invalidates_only_on_success(self):
        self.save(self.target, self.report(100))
        for code in (1, 0):
            with self.subTest(code=code), patch.dict(os.environ, {"AI_SUB_HOME": str(self.store.home)}), \
                    patch.object(app, "binary", return_value="/native/claude"), \
                    patch.object(app, "identity", side_effect=AssertionError("Logout cannot require login")), \
                    patch.object(app.subprocess, "run", return_value=subprocess.CompletedProcess([], code)) as run:
                self.assertEqual(app.main(["claude", "logout", "target"]), code)
            self.assertEqual(run.call_args.args[0], ["/native/claude", "auth", "logout"])
            self.assertEqual(run.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], self.target["home"])
            self.assertEqual(self.store.latest(self.target)["source"], "configuration" if code == 0 else "claude-usage")
        self.assertIsNone(self.store.profile("claude", "target")["verified_email"])
        self.assertEqual(self.store.profile("claude", "source")["verified_email"], "source@example.com")
