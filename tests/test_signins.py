import datetime as dt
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
import ai_sub as app  # noqa: E402
import signins  # noqa: E402

UTC = dt.timezone.utc


def status(stdout, code=0):
    return subprocess.CompletedProcess([], code, stdout, "")


class FakeRun:
    """Answers `claude auth status` per CLAUDE_CONFIG_DIR, and `security` with a token."""

    def __init__(self, by_home, token="secret-token"):
        self.by_home, self.token, self.calls = by_home, token, []

    def __call__(self, command, env=None, **_):
        self.calls.append(command)
        if command[0] == signins.SECURITY:
            return status(self.token + "\n" if self.token else "", 0 if self.token else 44)
        answer = self.by_home.get((env or {}).get("CLAUDE_CONFIG_DIR"))
        if isinstance(answer, Exception):
            raise answer
        return status(json.dumps(answer) if answer is not None else "")


class FakeResponse:
    def __init__(self, code):
        self.status = code

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class SignInTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = app.Store(Path(tmp.name) / "private")
        self.a = self.store.add("claude", "alpha", email="a@example.com")
        self.b = self.store.add("claude", "beta", email="b@example.com")
        self.store.add("codex", "other")
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MWC_AGENT_TOKEN", None)
        which = patch.object(app.shutil, "which", return_value="/usr/local/bin/claude")
        which.start()
        self.addCleanup(which.stop)

    def run_for(self, alpha, beta):
        return FakeRun({self.a["home"]: alpha, self.b["home"]: beta})

    # parsing -------------------------------------------------------------
    def test_parse_instant_accepts_utc_and_epochs_and_refuses_naive_local_time(self):
        self.assertEqual(signins.parse_instant("2026-12-03T05:27:12.441Z"), dt.datetime(2026, 12, 3, 5, 27, 12, 441000, UTC))
        self.assertEqual(signins.parse_instant(1_764_740_000), dt.datetime.fromtimestamp(1_764_740_000, UTC))
        self.assertEqual(signins.parse_instant(1_764_740_000_000), dt.datetime.fromtimestamp(1_764_740_000, UTC))
        self.assertIsNone(signins.parse_instant("2026-11-01T01:30:00"))  # ambiguous at fall-back: never guessed
        self.assertIsNone(signins.parse_instant("soon"))
        self.assertIsNone(signins.parse_instant(None))

    def test_read_status_parses_and_never_raises(self):
        run = self.run_for({"loggedIn": True, "email": "a@example.com", "loginExpiresAt": "2026-12-03T05:27:12.441Z"},
                           subprocess.TimeoutExpired("claude", 30))
        alpha, beta = signins.collect(self.store, run)
        self.assertEqual(alpha, {"provider": "claude", "profile": "alpha", "account": "a@example.com", "loggedIn": True,
                                 "expiresAt": "2026-12-03T05:27:12Z", "fixCommand": "ai-sub login claude alpha"})
        self.assertEqual(beta["error"], "TimeoutExpired")
        self.assertFalse(beta["loggedIn"])
        # codex profiles are not read
        self.assertEqual(sum(1 for c in run.calls if c[-1] == "--json"), 2)

    def test_read_status_handles_garbage(self):
        run = self.run_for(["not", "a", "dict"], None)
        alpha, beta = signins.collect(self.store, run)
        self.assertIn("error", alpha)
        self.assertIn("error", beta)  # empty output is unreadable, never "signed out"
        run = self.run_for({"email": "a@example.com"}, {"loggedIn": False})
        alpha, beta = signins.collect(self.store, run)
        self.assertIn("error", alpha)  # no loggedIn field
        self.assertNotIn("error", beta)
        self.assertIn("status unreadable", signins.describe([alpha]))
        self.assertNotIn("SIGNED OUT", signins.describe([alpha]))

    def test_nonzero_exit_is_unreadable(self):
        def run(command, env=None, **_):
            return status(json.dumps({"loggedIn": False}), 1)
        self.assertIn("error", signins.read_status(self.store, self.a, run))

    def test_redirects_are_refused_so_the_token_never_follows(self):
        import http.server, threading as th
        hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append((self.path, self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        th.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        code = signins.post(f"http://127.0.0.1:{server.server_port}", "SECRET", {})
        self.assertEqual(code, 302)
        self.assertEqual([h[0] for h in hits], ["/api/agent/sign-ins"])  # never followed

    def test_post_has_an_overall_deadline(self):
        def stuck(request, timeout):
            time.sleep(5)
        with patch.object(signins, "POST_TIMEOUT", -9.8):  # deadline = 0.2 s
            with self.assertRaises(TimeoutError):
                signins.post("https://example.com", "SECRET", {}, opener=stuck)

    def test_disable_during_a_report_is_not_undone(self):
        signins.setup(self.store, url="https://example.com")

        def opener(request, timeout):
            signins.setup(self.store, disable=True)  # Tyler disables while the POST is in flight
            return FakeResponse(200)

        signins.report(self.store, run=self.run_for({"loggedIn": True}, {"loggedIn": True}), opener=opener)
        self.assertNotIn("url", signins.settings(self.store))

    def test_failed_attempts_are_throttled_too(self):
        signins.setup(self.store, url="https://example.com")
        signins.report(self.store, run=FakeRun({}, token=None))
        self.assertIn("last_attempt", signins.settings(self.store))
        self.assertIsNone(signins.report_if_due(self.store, now=time.time() + 60, run=FakeRun({}, token=None)))

    # display across clock changes -----------------------------------------
    def _describe_at(self, tz, expires, now):
        original = os.environ.get("TZ")
        os.environ["TZ"] = tz
        time.tzset()
        try:
            return signins.describe([{"provider": "claude", "profile": "alpha", "account": "a@example.com",
                                      "loggedIn": True, "expiresAt": expires, "fixCommand": "ai-sub login claude alpha"}], now)
        finally:
            if original is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original
            time.tzset()

    def test_describe_fall_back_second_one_thirty_is_est_under_both_zones(self):
        # 2026-11-01 06:30Z is the second 01:30 (EST); 05:30Z was the first (EDT).
        now = dt.datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
        for tz in ("UTC", "America/New_York"):
            self.assertIn("Sun Nov 1, 1:30 AM EST", self._describe_at(tz, "2026-11-01T06:30:00Z", now))
            self.assertIn("Sun Nov 1, 1:30 AM EDT", self._describe_at(tz, "2026-11-01T05:30:00Z", now))

    def test_describe_spring_forward_window_counts_real_hours(self):
        # From 2027-03-13 12:00 EST to 2027-03-14 12:00 EDT is 23 real hours, not 24.
        now = dt.datetime(2027, 3, 13, 17, 0, tzinfo=UTC)
        for tz in ("UTC", "America/New_York"):
            text = self._describe_at(tz, "2027-03-14T16:00:00Z", now)
            self.assertIn("Sun Mar 14, 12:00 PM EDT", text)
            self.assertIn("(in 23 h)", text)
            self.assertIn("fix: ai-sub login claude alpha", text)

    def test_describe_far_future_has_no_fix_line_and_signed_out_does(self):
        now = dt.datetime(2026, 11, 30, tzinfo=UTC)
        far = signins.describe([{"profile": "a", "account": None, "loggedIn": True, "expiresAt": "2026-12-20T00:00:00Z",
                                 "fixCommand": "ai-sub login claude a"}], now)
        self.assertNotIn("fix:", far)
        out = signins.describe([{"profile": "a", "account": None, "loggedIn": False, "expiresAt": None,
                                 "fixCommand": "ai-sub login claude a"}], now)
        self.assertIn("SIGNED OUT", out)
        self.assertIn("fix: ai-sub login claude a", out)

    # setup and reporting ---------------------------------------------------
    def test_setup_requires_https_base_url(self):
        with self.assertRaises(app.UserError):
            signins.setup(self.store, url="http://example.com")
        with self.assertRaises(app.UserError):
            signins.setup(self.store, url="https://example.com/api")
        signins.setup(self.store, url="https://example.com/")
        self.assertEqual(signins.settings(self.store)["url"], "https://example.com")

    def test_report_is_off_until_configured(self):
        self.assertTrue(signins.report(self.store, run=self.run_for({}, {})).startswith("not configured"))
        self.assertIsNone(signins.report_if_due(self.store))

    def test_report_without_token_sends_nothing(self):
        signins.setup(self.store, url="https://example.com")
        run = FakeRun({}, token=None)
        opener = unittest.mock.Mock()
        self.assertIn("no machine token", signins.report(self.store, run=run, opener=opener))
        opener.assert_not_called()

    def test_report_posts_contract_body_and_skips_unreadable_and_ignored(self):
        self.store.add("claude", "gamma")
        signins.setup(self.store, url="https://example.com", ignore=["gamma"])
        run = self.run_for({"loggedIn": True, "email": "a@example.com", "loginExpiresAt": "2026-12-03T05:27:12Z"},
                           OSError("boom"))
        sent = []

        def opener(request, timeout):
            sent.append(request)
            return FakeResponse(200)

        self.assertEqual(signins.report(self.store, run=run, opener=opener), "reported")
        request = sent[0]
        self.assertEqual(request.full_url, "https://example.com/api/agent/sign-ins")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")
        body = json.loads(request.data)
        self.assertEqual([e["profile"] for e in body["signIns"]], ["alpha"])
        self.assertEqual(set(body["signIns"][0]), {"provider", "profile", "account", "loggedIn", "expiresAt", "fixCommand"})
        self.assertTrue(body["checkedAt"].endswith("Z"))
        saved = json.dumps(signins.settings(self.store))
        self.assertNotIn("secret-token", saved)

    def test_report_all_unreadable_posts_nothing(self):
        signins.setup(self.store, url="https://example.com")
        opener = unittest.mock.Mock()
        out = signins.report(self.store, run=self.run_for(OSError("x"), OSError("y")), opener=opener)
        self.assertTrue(out.startswith("skipped"))
        opener.assert_not_called()

    def test_server_errors_and_network_failures_are_outcomes(self):
        signins.setup(self.store, url="https://example.com")
        run = self.run_for({"loggedIn": True}, {"loggedIn": True})
        err = signins.urllib.error.HTTPError("u", 401, "no", {}, None)

        def deny(request, timeout):
            raise err

        self.assertEqual(signins.report(self.store, run=run, opener=deny), "server answered 401")

        def down(request, timeout):
            raise signins.urllib.error.URLError("offline")

        self.assertEqual(signins.report(self.store, run=run, opener=down), "unreachable (URLError)")
        self.assertNotIn("last_reported", signins.settings(self.store))

    def test_report_if_due_is_hourly_and_retries_failures_after_15_minutes(self):
        signins.setup(self.store, url="https://example.com")
        run = self.run_for({"loggedIn": True}, {"loggedIn": True})
        ok = lambda request, timeout: FakeResponse(200)  # noqa: E731
        t0 = 1_000_000.0
        with patch.object(signins.time, "time", return_value=t0):
            self.assertEqual(signins.report_if_due(self.store, now=t0, run=run, opener=ok), "reported")
        self.assertIsNone(signins.report_if_due(self.store, now=t0 + 3599, run=run, opener=ok))
        with patch.object(signins.time, "time", return_value=t0 + 3600):
            self.assertEqual(signins.report_if_due(self.store, now=t0 + 3600, run=run, opener=ok), "reported")
        cfg = signins.settings(self.store)
        cfg["last_reported"], cfg["last_attempt"] = 0, t0 + 3600
        signins.save_settings(self.store, cfg)
        self.assertIsNone(signins.report_if_due(self.store, now=t0 + 3600 + 899, run=run, opener=ok))
        self.assertIsNotNone(signins.report_if_due(self.store, now=t0 + 3600 + 900, run=run, opener=ok))


if __name__ == "__main__":
    unittest.main()
