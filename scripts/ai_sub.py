#!/usr/bin/env python3
"""Subscription profiles and quota observations. Python standard library only."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
PROVIDERS = ("codex", "claude")
FRESH_SECONDS = 300
SAMPLE_SECONDS = 240
AUTH_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN",
            "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR")
ROUTING_ENV = ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "CLAUDE_CODE_USE_BEDROCK",
               "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
SESSION_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT",
               "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
               "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_PID")
# Claude's control protocol can read subscription usage without a model turn.
PROBE_ARGS = ("-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
              "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence")
PROBE_REFRESH_SECONDS = 60


class UserError(Exception):
    pass


class LoginNeeded(UserError):
    """The profile is signed out or signed into another account; a login repairs it."""
    def __init__(self, message, profile):
        super().__init__(message)
        self.profile = profile


def private_dir(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def write_json(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def safe_label(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", value):
        raise UserError("Names must be 1–40 lowercase letters, digits, underscores or hyphens.")
    return value


def safe_url(value):
    url = urlparse(value)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or any(ord(c) < 32 for c in value)):
        raise UserError("Use an HTTPS URL without embedded credentials.")
    return value


def clean_text(value):
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", str(value))[:250]


def validate_metadata(email=None, inbox=None, chrome=None):
    if email and (not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
                  or any(ord(c) < 32 for c in email)):
        raise UserError("Enter an email address, not a password or token.")
    if inbox:
        safe_url(inbox)
        if urlparse(inbox).query or urlparse(inbox).fragment:
            raise UserError("Store the inbox landing page, without query parameters or fragments.")
    if chrome and not re.fullmatch(r"[A-Za-z0-9 _-]{1,80}", chrome):
        raise UserError("Use a Chrome profile directory such as Default or Profile 1.")


class Store:
    def __init__(self, home=None):
        self.home = private_dir(home or os.environ.get("AI_SUB_HOME", ROOT / ".state"))
        self.config_path = self.home / "accounts.json"

    @contextlib.contextmanager
    def edit(self):
        lock = os.open(self.home / "accounts.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock, "w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            config = self.config()
            yield config
            write_json(self.config_path, config)

    def config(self):
        return read_json(self.config_path, {"version": 1, "profiles": {}, "defaults": {}})

    def profile(self, provider, name=None):
        config = self.config()
        name = name or config["defaults"].get(provider)
        if not name or f"{provider}/{name}" not in config["profiles"]:
            raise UserError(f"No such profile. Run: ai-sub add {provider} NAME --email ADDRESS")
        return config["profiles"][f"{provider}/{name}"]

    def add(self, provider, name, email=None, inbox=None, chrome=None, current=False):
        safe_label(name)
        validate_metadata(email, inbox, chrome)
        key = f"{provider}/{name}"
        with self.edit() as config:
            if key in config["profiles"]:
                raise UserError("Profile already exists; use configure to change its metadata.")
            if current:
                env_key = "CODEX_HOME" if provider == "codex" else "CLAUDE_CONFIG_DIR"
                home = Path(os.environ.get(env_key, Path.home() / f".{provider}")).expanduser().resolve()
                if not home.is_dir():
                    raise UserError("The current CLI configuration directory does not exist.")
            else:
                home = (self.home / "profiles" / provider / name).resolve()
            if any(Path(p["home"]).resolve() == home for p in config["profiles"].values()):
                raise UserError("This CLI home is already registered; use that profile.")
            if not current:
                private_dir(home)
                skills = private_dir(home / "skills")
                (skills / "ai-subscriptions").symlink_to(ROOT, target_is_directory=True)
                if provider == "codex":
                    (home / "config.toml").write_text(
                        'cli_auth_credentials_store = "keyring"\nforced_login_method = "chatgpt"\n')
                    (home / "config.toml").chmod(0o600)
            profile = {"provider": provider, "name": name, "home": str(home),
                       "current": current, "email": email, "inbox": inbox,
                       "chrome_profile": chrome, "verified_email": None, "generation": 1,
                       "explicit_home": (env_key in os.environ) if current else True}
            config["profiles"][key] = profile
            config["defaults"].setdefault(provider, name)
        return profile

    def db(self):
        path = self.home / "usage.sqlite3"
        db = sqlite3.connect(path, timeout=10)
        path.chmod(0o600)
        db.execute("CREATE TABLE IF NOT EXISTS samples (id INTEGER PRIMARY KEY, "
                   "profile TEXT NOT NULL, observed REAL NOT NULL, source TEXT NOT NULL, "
                   "windows TEXT NOT NULL, blocked INTEGER, error TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS by_profile_time ON samples(profile, observed)")
        return db

    def save(self, profile, windows, source, blocked=None, error=None, observed=None):
        # Only normalized quota measurements go to disk. Never save raw CLI/statusline payloads.
        with contextlib.closing(self.db()) as db, db:
            db.execute("INSERT INTO samples(profile,observed,source,windows,blocked,error) "
                       "VALUES (?,?,?,?,?,?)", (profile_key(profile), observed or time.time(),
                       source, json.dumps(windows), blocked, error))
            db.execute("DELETE FROM samples WHERE observed < ?", (time.time() - 90 * 86400,))

    def latest(self, profile):
        with contextlib.closing(self.db()) as db:
            row = db.execute("SELECT observed,source,windows,blocked,error FROM samples "
                             "WHERE profile=? ORDER BY observed DESC,id DESC LIMIT 1",
                             (profile_key(profile),)).fetchone()
        if row is None:
            return None
        return dict(zip(("observed", "source", "windows", "blocked", "error"),
                        (row[0], row[1], json.loads(row[2]), row[3], row[4])))


def profile_key(profile):
    return f'{profile["provider"]}/{profile["name"]}'


def cli_env(store, profile):
    env = dict(os.environ)
    for key in AUTH_ENV + ROUTING_ENV:
        env.pop(key, None)
    for key in ("AI_SUB_RUN_DIR", "AI_SUB_RUN_ATTEMPT"):
        env.pop(key, None)
    env["AI_SUB_HOME"] = str(store.home.resolve())
    env["AI_SUB_EXECUTABLE"] = str(Path(__file__).resolve())
    env["AI_SUB_PROFILE"] = profile_key(profile)
    env["AI_SUB_PROFILE_GENERATION"] = str(profile.get("generation", 1))
    if profile["provider"] == "codex":
        env["CODEX_HOME"] = profile["home"]
    elif (profile["current"] and not profile.get("explicit_home")
          and Path(profile["home"]) == Path.home() / ".claude"):
        # Unset uses Claude's existing default Keychain entry; explicitly setting even
        # ~/.claude may select a different, directory-keyed credential entry.
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = profile["home"]
    env["BROWSER"] = str(ROOT / "scripts" / "chrome_browser.py")
    if profile.get("chrome_profile"):
        env["AI_SUB_CHROME_PROFILE"] = profile["chrome_profile"]
    else:
        env.pop("AI_SUB_CHROME_PROFILE", None)
    return env


def binary(provider):
    path = shutil.which(provider)
    if not path:
        raise UserError(f"{provider} is not installed or is missing from PATH.")
    return path


class CodexRPC:
    """A short-lived app-server connection; never starts a model turn."""
    def __init__(self, store, profile, config_args=(), experimental=False):
        self.experimental = experimental
        self.messages = queue.Queue()
        self.counter = 0
        self.process = subprocess.Popen([binary("codex"), *config_args, "app-server", "--stdio"],
            env=cli_env(store, profile), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            try:
                self.messages.put(json.loads(line))
            except ValueError:
                continue
        self.messages.put(None)

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, method, params=None, timeout=25):
        self.counter += 1
        identifier = self.counter
        self.send({"id": identifier, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                message = self.messages.get(timeout=max(.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if message is None:
                raise UserError("Codex app-server stopped. Check CLI login and filesystem access.")
            if message.get("method") and "id" in message:
                self.send({"id": message["id"], "error": {"code": -32601,
                           "message": "This usage reader does not support interactive requests."}})
                continue
            if message.get("id") == identifier:
                if "error" in message:
                    # Provider error strings can contain account/session material.
                    code = message["error"].get("code", "unknown")
                    raise UserError(f"Codex {method} failed (code {clean_text(code)}). Check login/network.")
                return message.get("result", {})
        raise UserError("Codex usage request timed out; no quota estimate was recorded.")

    def __enter__(self):
        try:
            params = {"clientInfo": {"name": "ai_subscriptions", "version": "1.0.0"}}
            if self.experimental:
                params["capabilities"] = {"experimentalApi": True}
            self.request("initialize", params)
            self.send({"method": "initialized", "params": {}})
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()


class ClaudeUsageRPC(CodexRPC):
    """Native get_usage control requests only; never send a user/model message."""
    def __init__(self, store, profile):
        self.messages = queue.Queue()
        self.counter = 0
        env = cli_env(store, profile)
        for key in SESSION_ENV:
            env.pop(key, None)
        self.process = subprocess.Popen([binary("claude"), *PROBE_ARGS],
            cwd=private_dir(store.home / "probe"), env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        threading.Thread(target=self._read, daemon=True).start()

    def request(self, method, params=None, timeout=25):
        self.counter += 1
        identifier = str(self.counter)
        self.send({"type": "control_request", "request_id": identifier,
                   "request": {"subtype": method, **(params or {})}})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                message = self.messages.get(timeout=max(.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if message is None:
                raise UserError("Claude usage reader stopped. Check CLI login and filesystem access.")
            if not isinstance(message, dict):
                continue
            if message.get("type") == "control_request":
                self.send({"type": "control_response", "response": {"subtype": "error",
                    "request_id": message.get("request_id"), "error": "Usage reader does not run tools or hooks."}})
            response = message.get("response") or {}
            if message.get("type") == "control_response" and response.get("request_id") == identifier:
                if response.get("subtype") != "success" or not isinstance(response.get("response"), dict):
                    raise UserError("Claude usage read unavailable. Update Claude Code and check sign-in.")
                return response["response"]
        raise UserError("Claude usage request timed out; no quota estimate was recorded.")

    def __enter__(self):
        try:
            self.request("initialize")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise


def identity(store, profile, rpc=None):
    login_command = f'ai-sub login {profile["provider"]} {profile["name"]}'
    if profile["provider"] == "codex":
        if rpc is None:
            with CodexRPC(store, profile) as connection:
                return identity(store, profile, connection)
        account = rpc.request("account/read", {"refreshToken": False}).get("account") or {}
        if account.get("type") != "chatgpt":
            raise LoginNeeded(f'This profile needs a ChatGPT subscription login. Run: {login_command}', profile)
        result = {"email": account.get("email"), "plan": account.get("planType")}
    else:
        proc = subprocess.run([binary("claude"), "auth", "status", "--json"],
            env=cli_env(store, profile), capture_output=True, text=True, timeout=25)
        try:
            account = json.loads(proc.stdout)
        except ValueError:
            raise LoginNeeded(f'Claude auth status is unavailable. Run: {login_command}', profile) from None
        if (proc.returncode or not account.get("loggedIn") or account.get("authMethod") != "claude.ai"
                or not account.get("subscriptionType")
                or account.get("apiProvider", "firstParty") != "firstParty"):
            raise LoginNeeded(f'This profile needs a Claude subscription login. Run: {login_command}', profile)
        result = {"email": account.get("email"), "plan": account.get("subscriptionType")}
        if not result["email"]:
            # Some releases expose email only in the human-readable status.
            status = subprocess.run([binary("claude"), "auth", "status", "--text"],
                env=cli_env(store, profile), capture_output=True, text=True, timeout=25)
            found = re.search(r"(?im)^\s*(?:Email|Account):\s*([^\s@]+@[^\s@]+\.[^\s@]+)\s*$", status.stdout)
            if status.returncode == 0 and found:
                result["email"] = found.group(1)
    expected = profile.get("email") or profile.get("verified_email")
    if expected and not result["email"]:
        raise UserError("The CLI did not report its account email, so the selected identity could not be verified.")
    if expected and (result["email"] or "").casefold() != expected.casefold():
        raise LoginNeeded("The signed-in email does not match this profile. "
            f'{profile_key(profile)} expects {clean_text(expected)}; the CLI reports '
            f'{clean_text(result["email"] or "no email")}. Run: {login_command}', profile)
    with store.edit() as config:
        p = config["profiles"][profile_key(profile)]
        p["verified_email"] = result["email"]
        p["verified_at"] = time.time()
    return result


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def window(label, used, reset, minutes):
    if not number(used) or not 0 <= used <= 100:
        return None
    return {"label": clean_text(label), "used": float(used),
            "reset": float(reset) if number(reset) and reset > 0 else None,
            "minutes": float(minutes) if number(minutes) and minutes > 0 else None}


def codex_windows(payload):
    buckets = payload.get("rateLimitsByLimitId")
    if not buckets:
        fallback = payload.get("rateLimits") or {}
        buckets = {fallback.get("limitId") or "codex": fallback}
    windows = []
    blocked = payload.get("ordinaryUsageAllowed") is False
    for bucket, limits in buckets.items():
        if not isinstance(limits, dict):
            continue
        blocked |= bool(limits.get("rateLimitReachedType") or limits.get("spendControlReached"))
        for label in ("primary", "secondary"):
            value = limits.get(label) or {}
            normalized = window(f"{bucket}/{label}", value.get("usedPercent"),
                                value.get("resetsAt"), value.get("windowDurationMins"))
            if normalized:
                windows.append(normalized)
        spend = limits.get("individualLimit") or {}
        if number(spend.get("remainingPercent")):
            normalized = window(f"{bucket}/spend", 100 - spend["remainingPercent"],
                                spend.get("resetsAt"), None)
            if normalized:
                windows.append(normalized)
    # Missing backend permission is unknown, not affirmative recovery from a block.
    return windows, True if blocked else (False if payload.get("ordinaryUsageAllowed") is True else None)


def claude_windows(payload):
    windows = []
    for label, minutes in (("five_hour", 300), ("seven_day", 10080), ("spend_limit", None)):
        value = (payload.get("rate_limits") or {}).get(label) or {}
        normalized = window(label, value.get("used_percentage"), value.get("resets_at"), minutes)
        if normalized:
            windows.append(normalized)
    return windows


def probe_windows(stream):
    """Normalize the last rate_limit_event of a headless run; discard all other output."""
    windows, blocked = [], None
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info")
        if not isinstance(info, dict):
            continue
        found, unified = [], info.get("unifiedWindows")
        for label, minutes in (("five_hour", 300), ("seven_day", 10080)):
            value = unified.get(label) if isinstance(unified, dict) else None
            if not isinstance(value, dict) or not number(value.get("utilization")):
                continue
            normalized = window(label, min(round(value["utilization"] * 100, 2), 100.0),
                                value.get("resetsAt"), minutes)
            if normalized:
                found.append(normalized)
        if found:
            windows = found
            blocked = None if not info.get("status") else info["status"] == "rejected"
    return windows, blocked


def usage_windows(payload):
    """Normalize a full native usage snapshot, including explicitly absent windows.

    Unlike stream/status-line updates, an explicit null five_hour in get_usage
    is a plan without that window. Missing keys are still incomplete data.
    """
    limits = payload.get("rate_limits")
    if (payload.get("rate_limits_available") is not True or not isinstance(limits, dict)
            or not {"five_hour", "seven_day"} <= limits.keys()):
        raise UserError("Claude returned incomplete subscription usage.")
    windows, blocked = [], False

    def append(label, value, minutes, percent="utilization", precise="utilization_precise"):
        if not isinstance(value, dict):
            raise UserError("Claude returned an invalid usage window.")
        reset = value.get("resets_at")
        if isinstance(reset, str):
            try:
                parsed = dt.datetime.fromisoformat(reset.replace("Z", "+00:00"))
                reset = parsed.timestamp() if parsed.tzinfo else None
            except ValueError:
                reset = None
        used = value.get(precise)
        normalized = window(label, used if number(used) else value.get(percent), reset, minutes)
        if not normalized or normalized["reset"] is None:
            raise UserError("Claude returned an incomplete usage window.")
        windows.append(normalized)

    for label, value in limits.items():
        if (label in ("five_hour", "seven_day")
                or label.startswith("seven_day_") and label != "seven_day_breakdown"):
            if value is not None:
                append(label, value, 300 if label == "five_hour" else 10080)
                blocked |= bool(value.get("locked_reason"))
    # Newer plans put model-specific limits only in limits[] / model_scoped.
    rows = limits.get("limits", [])
    if not isinstance(rows, list):
        raise UserError("Claude returned invalid scoped usage.")
    for index, value in enumerate(rows):
        if not isinstance(value, dict):
            raise UserError("Claude returned invalid scoped usage.")
        if value.get("kind") == "weekly_all" and limits.get("seven_day") is not None:
            continue
        scope = value.get("scope") or {}
        name = (scope.get("model") or {}).get("display_name") if isinstance(scope, dict) else None
        append(f'{value.get("kind", "limit")}/{name or index}', value,
               10080 if value.get("group") == "weekly" else None, "percent", "percent_precise")
    scoped = limits.get("model_scoped", [])
    if not isinstance(scoped, list):
        raise UserError("Claude returned invalid scoped usage.")
    for index, value in enumerate(scoped):
        name = value.get("display_name") if isinstance(value, dict) else None
        append(f'seven_day/{name or "model-" + str(index)}', value, 10080)
        # Some releases expose the same model window in both arrays.
        if any(all(w[key] == windows[-1][key] for key in ("used", "reset", "minutes"))
               for w in windows[:-1]):
            windows.pop()
    extra = limits.get("extra_usage") or {}
    if isinstance(extra, dict):
        blocked |= extra.get("spend_limit_reached") is True
    if not windows or not any(w["minutes"] == 10080 for w in windows):
        raise UserError("Claude returned no weekly subscription usage.")
    return windows, True if blocked else None


def complete_quota(sample):
    windows = (sample or {}).get("windows", [])
    return bool(windows and (sample.get("source") == "claude-usage" or (
        any(w["minutes"] == 10080 for w in windows)
        and any(w["minutes"] and w["minutes"] < 10080 for w in windows))))


def probe(store, profile):
    folder = private_dir(store.home / "probe")
    lock = os.open(folder / f'{profile["provider"]}-{profile["name"]}.lock', os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock, "w") as stream:
        # Concurrent sessions share one native usage read per minute per account.
        fcntl.flock(stream, fcntl.LOCK_EX)
        previous = store.latest(profile)
        if (previous and 0 <= time.time() - previous["observed"] < PROBE_REFRESH_SECONDS
                and previous["source"] == "claude-usage"):
            return  # A recent reading, or a failed request that is not retried yet.
        try:
            identity(store, profile)
            with ClaudeUsageRPC(store, profile) as rpc:
                windows, blocked = usage_windows(rpc.request("get_usage", {"skip_behaviors": True}))
            error = None
        except (UserError, OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
            windows, blocked = [], None
            error = str(exc) if isinstance(exc, UserError) else "Claude CLI quota check failed."
        if blocked is None and previous and previous.get("blocked"):
            blocked = True
        store.save(profile, windows, "claude-usage", blocked, error)


def refresh(store, profile, standby=False):
    if profile["provider"] == "claude":
        probe(store, profile)
        return
    try:
        with CodexRPC(store, profile) as rpc:
            identity(store, profile, rpc)
            windows, blocked = codex_windows(rpc.request("account/rateLimits/read"))
        previous = store.latest(profile)
        if blocked is None and previous and previous.get("blocked"):
            blocked = True
        store.save(profile, windows, "codex-app-server", blocked,
                   None if windows else "Provider returned no quota windows.")
    except (UserError, OSError, subprocess.SubprocessError) as error:
        message = str(error) if isinstance(error, UserError) else "CLI/network/filesystem check failed."
        previous = store.latest(profile)
        store.save(profile, [], "codex-app-server", blocked=previous.get("blocked") if previous else None,
                   error=message)


STATUSLINE_LABELS = {"five_hour": "5h", "seven_day": "7d", "spend_limit": "spend"}


def statusline_window(w):
    text = f'{STATUSLINE_LABELS.get(w["label"], w["label"])} {w["used"]:g}%'
    if w.get("reset"):
        text += time.strftime(" ↻%H:%M" if w["reset"] - time.time() < 86400 else " ↻%a", time.localtime(w["reset"]))
    return text


def statusline(store, profile, raw):
    account = clean_text(profile.get("email") or profile.get("verified_email") or "")
    head = profile_key(profile) + (f" · {account}" if account else "")
    generation = os.environ.get("AI_SUB_PROFILE_GENERATION")
    if generation is not None and generation != str(profile.get("generation", 1)):
        return head + " | profile changed; restart this session to collect quota"
    try:
        payload = json.loads(raw)
        windows = claude_windows(payload)
        previous = store.latest(profile)
        if previous and previous["source"] == "claude-usage" and freshness(previous) == "fresh":
            # Keep full-plan/scoped coverage without pretending its observation is
            # newer. Live percentages can rise while the next native read is due.
            merged = {w["label"]: w for w in previous["windows"]}
            merged.update({w["label"]: w for w in windows})
            if list(merged.values()) != previous["windows"]:
                store.save(profile, list(merged.values()), "claude-usage", previous["blocked"],
                           observed=previous["observed"])
            return " | ".join([head] + [statusline_window(w) for w in merged.values()])
        # Limit log frequency while retaining changes, including windows disappearing.
        if not previous or windows != previous["windows"] or time.time() - previous["observed"] >= 60:
            store.save(profile, windows, "claude-statusline",
                       error=None if windows else "No subscription quota in latest Claude status-line event.")
        parts = [statusline_window(w) for w in windows]
        return " | ".join([head] + parts) if parts else head + " | quota unavailable"
    except (ValueError, TypeError, AttributeError):
        return head + " | invalid status-line input"


def freshness(sample, now=None):
    now = now or time.time()
    if not sample or sample.get("error") or not sample.get("windows"):
        return "unknown"
    if now - sample["observed"] > FRESH_SECONDS or sample["observed"] > now + 60:
        return "stale"
    if any(w["reset"] is None or w["reset"] <= now for w in sample["windows"]):
        return "refresh needed"
    return "fresh"


def reset_text(timestamp):
    if timestamp is None:
        return "unknown"
    return dt.datetime.fromtimestamp(timestamp).astimezone().strftime("%a %b %d %H:%M %Z")


def duration_text(minutes):
    if minutes is None:
        return "window"
    if minutes % 1440 == 0:
        return f"{minutes / 1440:g}d"
    if minutes % 60 == 0:
        return f"{minutes / 60:g}h"
    return f"{minutes:g}m"


def report(store, profiles, as_json=False):
    rows = []
    for profile in profiles:
        sample = store.latest(profile)
        rows.append({"profile": profile_key(profile), "email": profile.get("email") or profile.get("verified_email"),
                     "freshness": freshness(sample), "sample": sample})
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    for row in rows:
        sample = row["sample"]
        print(f'{row["profile"]}: {row["freshness"]}')
        if sample:
            print(f'  observed {reset_text(sample["observed"])} via {sample["source"]}')
            if sample.get("error"):
                print("  " + sample["error"])
            if sample.get("blocked"):
                print("  Provider reports a quota or spending block.")
            for w in sample["windows"]:
                print(f'  {w["label"]} ({duration_text(w["minutes"])}): {w["used"]:g}% used; resets {reset_text(w["reset"])}')
        elif row["profile"].startswith("claude/"):
            print("  Launch through ai-sub run; Claude reports quotas after the first response.")
        else:
            print("  Run ai-sub status --refresh after login.")
    if not rows:
        print("No profiles. Run ai-sub add codex personal --email you@example.com")


def recommend(store, profiles):
    candidates = []
    for profile in profiles:
        sample = store.latest(profile)
        if freshness(sample) != "fresh" or sample.get("blocked"):
            continue
        windows = sample["windows"]
        if not complete_quota(sample):
            continue
        available = min(100 - w["used"] for w in windows)
        if available > 0:
            candidates.append((available, profile_key(profile), profile))
    if not candidates:
        raise UserError("No account has fresh, complete short-window and weekly quota data.")
    return max(candidates, key=lambda entry: (entry[0], entry[1]))


def chrome_open(url, chrome_profile=None):
    safe_url(url)
    validate_metadata(chrome=chrome_profile)
    command = ["/usr/bin/open", "-a", "Google Chrome", url]
    if chrome_profile:
        # Launch the Chrome binary so --profile-directory also works with a running browser.
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if not chrome.exists():
            raise UserError("Google Chrome is not installed in /Applications.")
        command = [str(chrome), f"--profile-directory={chrome_profile}", url]
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    else:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def login_profile(store, provider, name=None, email=None):
    """Choose a login locally before starting OAuth; names never fall back to the default."""
    if name is not None:
        return store.profile(provider, name)
    profiles = chosen_profiles(store, provider)
    if email:
        matches = [p for p in profiles if email.casefold() == (
            p.get("email") or p.get("verified_email") or "").casefold()]
        if len(matches) != 1:
            raise UserError("That email does not identify one registered profile. "
                            f"Use ai-sub list, then ai-sub login {provider} NAME.")
        return matches[0]
    if not profiles:
        raise UserError(f"No registered {provider} accounts. Run ai-sub add {provider} NAME --email ADDRESS.")
    if len(profiles) == 1:
        return profiles[0]
    if not sys.stdin.isatty():
        raise UserError(f"Choose an account explicitly: ai-sub login {provider} NAME")
    default = store.config()["defaults"].get(provider)
    default_number = next((i for i, p in enumerate(profiles, 1) if p["name"] == default), 1)
    print("Choose the account to sign in (number, name, or email):", flush=True)
    for i, profile in enumerate(profiles, 1):
        email = profile.get("email") or profile.get("verified_email") or "email not set"
        print(f'{i}. {profile["name"]} — {clean_text(email)}', flush=True)
    try:
        choice = input(f"Account [{default_number}], or q to cancel: ").strip()
    except (EOFError, KeyboardInterrupt):
        raise UserError("Login cancelled; no account changed.") from None
    if choice.casefold() in ("q", "quit", "cancel"):
        raise UserError("Login cancelled; no account changed.")
    if not choice:
        return profiles[default_number - 1]
    if choice.isdigit() and 1 <= int(choice) <= len(profiles):
        return profiles[int(choice) - 1]
    matches = [p for p in profiles if choice.casefold() in (
        p["name"].casefold(), profile_key(p).casefold(),
        (p.get("email") or p.get("verified_email") or "").casefold())]
    if len(matches) != 1:
        raise UserError("Account choice was not recognized; no login started.")
    return matches[0]


def select_profile(store, profile):
    with store.edit() as config:
        config["defaults"][profile["provider"]] = profile["name"]
    print(f'Next {profile["provider"]} session uses {profile["name"]}.', flush=True)


def login(store, profile, extra=()):
    provider = profile["provider"]
    command = [binary(provider)]
    if provider == "codex":
        command += ["login"]
    else:
        options = argparse.ArgumentParser(prog="claude auth login")
        options.add_argument("--email")
        options.add_argument("--claudeai", action="store_true")
        options.add_argument("--sso", action="store_true")
        options.add_argument("--console", action="store_true")
        args = options.parse_args(extra)
        if args.console:
            raise UserError("ai-sub profiles use Claude subscriptions. For native Console login, "
                            "run: command claude auth login --console")
        expected = profile.get("email") or profile.get("verified_email")
        validate_metadata(email=args.email)
        if args.email and expected and args.email.casefold() != expected.casefold():
            raise UserError(f'{profile_key(profile)} expects {clean_text(expected)}. '
                            'For another account, run ai-sub add claude NAME --email ADDRESS, '
                            'then ai-sub login claude NAME and ai-sub use claude NAME.')
        if args.email:
            profile = {**profile, "email": args.email}
        command += ["auth", "login", "--claudeai"]
        if args.email or expected:
            command += ["--email", args.email or expected]
        if args.sso:
            command += ["--sso"]
    pending = private_dir(store.home / "pending") / (profile_key(profile).replace("/", "-") + ".json")
    write_json(pending, {"profile": profile_key(profile), "started": time.time(),
                         "email": profile.get("email"), "inbox": profile.get("inbox")})
    expected = profile.get("email") or profile.get("verified_email")
    who = f" ({clean_text(expected)})" if expected else ""
    print(f"Signing in {profile_key(profile)}{who}. Choose this account in the browser.", flush=True)
    print("Chrome opens through BROWSER when the CLI honors it; otherwise open the CLI link in Chrome.", flush=True)
    try:
        result = subprocess.run(command, env=cli_env(store, profile))
        if result.returncode:
            raise UserError("Login did not complete. Existing sessions were not logged out.")
        account = identity(store, profile)
        store.save(profile, [], "configuration", error="Sign-in verified; refresh usage for this account.")
        print(f'Verified {clean_text(account.get("email") or "subscription account")}.')
    finally:
        pending.unlink(missing_ok=True)


def session_command(store, profile, extra, hooks=None, handoff_settings=None):
    command = [binary(profile["provider"])]
    env = cli_env(store, profile)
    if profile["provider"] == "claude":
        if any(a == "--settings" or a.startswith("--settings=") for a in extra):
            raise UserError("ai-sub supplies --settings for quota collection; place other settings in the profile home.")
        settings = read_json(Path(profile["home"]) / "settings.json", {})
        previous = settings.get("statusLine") or {}
        # Preserve the existing user status-line command without persisting its inputs.
        if previous.get("command"):
            env["AI_SUB_PREVIOUS_STATUSLINE"] = previous["command"]
        else:
            env.pop("AI_SUB_PREVIOUS_STATUSLINE", None)
        hook = shlex.join([sys.executable, str(Path(__file__).resolve()), "statusline", profile["name"]])
        overlay = {"statusLine": {"type": "command", "command": hook}}
        if handoff_settings:
            overlay.update(handoff_settings)
        if hooks:
            overlay["hooks"] = hooks
        command += ["--settings", json.dumps(overlay, separators=(",", ":"))]
        if hooks:
            # The account band and /account picker request manual handoffs in managed sessions.
            command += ["--plugin-dir", str(ROOT / "claude-plugin" / "ai-sub-accounts")]
    else:
        command += ["-c", 'forced_login_method="chatgpt"']
        if hooks:
            for event, groups in hooks.items():
                handler = groups[0]["hooks"][0]
                value = ('[{hooks=[{type="command",command=' + json.dumps(handler["command"])
                         + ',timeout=' + str(handler["timeout"]) + '}]}]')
                command += ["-c", f"hooks.{event}={value}"]
    return command + extra, env


EXTENSIONS = {"claude": "Claude in Chrome", "codex": "ChatGPT/Codex Chrome extension"}
# Account settings page of each extension; None until an official extension's page is identified.
EXTENSION_PAGES = {"claude": "chrome-extension://fcoeoabgfenejglbffodgkkbkcdhcgfn/options.html", "codex": None}


def extension_slot(profile):
    # Each Chrome profile has its own extension sign-in, so track one per provider and Chrome profile.
    return f'{profile["provider"]}@{profile.get("chrome_profile") or "Default"}'


def extension_state(store, provider=None):
    config = store.config()
    defaults = config["defaults"]
    rows = []
    for key in PROVIDERS if provider is None else (provider,):
        if not defaults.get(key) or f"{key}/{defaults[key]}" not in config["profiles"]:
            continue
        profile = config["profiles"][f"{key}/{defaults[key]}"]
        record = config.get("extensions", {}).get(extension_slot(profile), {})
        rows.append({"extension": EXTENSIONS[key], "chrome_profile": profile.get("chrome_profile") or "Default",
                     "selected_profile": profile_key(profile),
                     "expected_email": profile.get("email") or profile.get("verified_email"),
                     "recorded_profile": record.get("profile"),
                     "recorded_at": reset_text(record["recorded"]) if record.get("recorded") else None,
                     "needs_switch": record.get("profile") != profile_key(profile)})
    return rows


def chosen_profiles(store, provider=None, name=None):
    if name:
        if not provider:
            raise UserError("Specify a provider with the account name.")
        return [store.profile(provider, name)]
    return [p for p in store.config()["profiles"].values() if not provider or p["provider"] == provider]


COMMAND_HELP = {
    "add": "Register another subscription account",
    "configure": "Change a saved account's email, inbox or Chrome profile",
    "list": "List saved accounts; * marks the one new sessions use",
    "use": "Choose the account new sessions use",
    "login": "Sign in to an account with the official CLI login",
    "logout": "Sign out locally with the official CLI; no model quota needed",
    "verify": "Check an account's sign-in and expected email",
    "inbox": "Open the account's saved inbox in Chrome",
    "usage-page": "Open the provider's usage page in the account's Chrome profile",
    "reauth-info": "Print an account's email, inbox, Chrome profile and pending login",
    "run": "Start claude or codex on the selected (or a named) account",
    "status": "Show each account's latest usage and how fresh it is",
    "recommend": "Rank accounts by remaining quota; changes nothing",
    "watch": "Keep sampling usage in this terminal",
    "history": "Show recorded usage for recent days",
    "doctor": "Check that the CLIs and Chrome are installed and where state lives",
}


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("chat", help="One local conversation across all subscription accounts; controls need no model")
    s.add_argument("--resume", metavar="CONVERSATION_ID")
    s.add_argument("--account", metavar="PROVIDER/NAME", help="Optional first account; automatic by default")
    sub.add_parser("chats", help="List locally saved conversations")
    s = sub.add_parser("resume", help="Choose saved work by number or project name")
    s.add_argument("selection", nargs="?")
    sub.add_parser("recover", help="Choose an older native session to save locally; no model needed")
    s = sub.add_parser("save", help="Save an existing managed run locally without calling its exhausted model")
    s.add_argument("run_id", metavar="RUN_ID")
    for action in ("add", "configure"):
        s = sub.add_parser(action, help=COMMAND_HELP[action])
        s.add_argument("provider", choices=PROVIDERS)
        s.add_argument("name")
        s.add_argument("--email")
        s.add_argument("--inbox")
        s.add_argument("--chrome-profile")
        if action == "add":
            s.add_argument("--current", action="store_true", help="Register current login without copying credentials")
    sub.add_parser("list", help=COMMAND_HELP["list"])
    for action in ("use", "login", "logout", "verify", "inbox", "usage-page", "reauth-info"):
        s = sub.add_parser(action, help=COMMAND_HELP[action])
        s.add_argument("provider", choices=PROVIDERS)
        s.add_argument("name", nargs="?")
    s = sub.add_parser("extension", help="Track which account each Chrome extension is signed into")
    s.add_argument("mode", choices=("status", "open", "done"))
    s.add_argument("provider", choices=PROVIDERS, nargs="?")
    s.add_argument("name", nargs="?")
    s = sub.add_parser("run", help=COMMAND_HELP["run"])
    s.add_argument("provider", choices=PROVIDERS)
    s.add_argument("args", nargs=argparse.REMAINDER)
    s = sub.add_parser("native", help="Internal dispatcher for optional native.zsh shell integration")
    s.add_argument("provider", choices=PROVIDERS)
    s.add_argument("args", nargs=argparse.REMAINDER)
    s = sub.add_parser("auto", help="Configure cooperative mid-session account handoffs")
    s.add_argument("mode", choices=("on", "off", "status"))
    s.add_argument("provider", choices=PROVIDERS, nargs="?")
    s.add_argument("--threshold", type=int, default=None, help="Used percent that requests a handoff (50–95; default 90)")
    fallback = s.add_mutually_exclusive_group()
    fallback.add_argument("--fallback", metavar="claude/NAME", help="For auto on codex: use this Claude profile when no Codex standby qualifies")
    fallback.add_argument("--clear-fallback", action="store_true", help="For auto on codex: return to Codex-only handoffs")
    sub.add_parser("sessions", help="List managed runs and private continuation files")
    s = sub.add_parser("switch", help="Move the managed session that runs this command to another account")
    s.add_argument("target", nargs="?", metavar="PROVIDER/NAME")
    s.add_argument("--cancel", action="store_true", help="Withdraw a pending manual switch")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("dashboard", help="Open the local usage chart or return its data")
    s.add_argument("--json", action="store_true", help="Read normalized chart data without fetching provider usage")
    s.add_argument("--once", action="store_true", help="Write a snapshot and exit instead of updating the chart")
    s.add_argument("--no-open", action="store_true", help="Print the chart path without opening a browser")
    s.add_argument("--refresh", action="store_true", help="Fetch Codex usage once before opening the chart")
    for action in ("status", "recommend", "watch", "history"):
        s = sub.add_parser(action, help=COMMAND_HELP[action])
        s.add_argument("provider", choices=PROVIDERS, nargs="?")
        s.add_argument("name", nargs="?")
        if action in ("status", "recommend"):
            s.add_argument("--refresh", action="store_true")
        if action == "status":
            s.add_argument("--json", action="store_true")
        if action == "watch":
            s.add_argument("--interval", type=int, default=SAMPLE_SECONDS)
            s.add_argument("--once", action="store_true")
        if action == "history":
            s.add_argument("--days", type=int, default=7)
    s = sub.add_parser("statusline", help="Internal Claude quota collector (JSON on stdin)")
    s.add_argument("name")
    sub.add_parser("doctor", help=COMMAND_HELP["doctor"])
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        argv = ["chat"]
    if argv and argv[0] in PROVIDERS:
        # Provider shortcuts accept a profile name. Never silently turn a name
        # (or typo) into a prompt on the default account. -- explicitly starts a
        # prompt; ordinary native shell commands keep their native semantics.
        if argv[1:2] in (["login"], ["logout"]) and not any(arg.startswith("-") for arg in argv[2:]):
            argv = [argv[1], argv[0], *argv[2:]]
        else:
            from native_shell import COMMANDS, launch
            first = argv[1] if len(argv) > 1 else ""
            if (first and not first.startswith("-") and not any(c.isspace() for c in first)
                    and first not in COMMANDS[argv[0]] | {"login", "logout"}):
                profile = Store().profile(argv[0], first)
                return launch(argv[0], argv[2:], name=profile["name"])
            argv = ["native", argv[0], "--", *argv[1:]]
    args = parser().parse_args(argv)
    if args.command in ("run", "native"):
        # argparse removes a leading -- from REMAINDER. Preserve it so a quoted
        # task following `run PROVIDER --` cannot be mistaken for an account name.
        args.args = argv[2:]
    if args.command == "native":
        from native_shell import launch
        extra = args.args[1:] if args.args[:1] == ["--"] else args.args
        return launch(args.provider, extra)
    os.umask(0o077)
    store = Store()
    action = args.command
    if action == "chat":
        from chat import launch
        if args.account:
            if "/" not in args.account:
                raise UserError("Use the account key from ai-sub list, such as claude/midwest.")
            store.profile(*args.account.split("/", 1))
        return launch(store, args.resume, args.account)
    elif action in ("resume", "recover"):
        from chat import launch
        selection = getattr(args, "selection", None)
        return launch(store, selection, mode=None if selection else action)
    elif action == "chats":
        from conversation import list_conversations
        list_conversations(store)
    elif action == "save":
        from conversation import save_run
        conversation = save_run(store, args.run_id)
        print(f"Saved locally without a model call: {conversation.directory.name}")
        print(f"Native transcript records recovered: {conversation.read()['imported_events']}")
        print(f"Conversation log: {conversation.journal}")
        print(f"After exiting the original session: ai-sub chat --resume {conversation.directory.name}")
    elif action == "add":
        profile = store.add(args.provider, args.name, args.email, args.inbox, args.chrome_profile, args.current)
        print(f'Registered {profile_key(profile)}. Home: {profile["home"]}')
        print(f'Next: ai-sub verify {args.provider} {args.name}' if args.current else
              f'Next: ai-sub login {args.provider} {args.name}')
    elif action == "configure":
        profile = store.profile(args.provider, args.name)
        validate_metadata(args.email, args.inbox, args.chrome_profile)
        email_changed = args.email is not None and args.email != profile.get("email")
        with store.edit() as config:
            profile = config["profiles"][profile_key(profile)]
            for argument, key in ((args.email, "email"), (args.inbox, "inbox"), (args.chrome_profile, "chrome_profile")):
                if argument is not None:
                    profile[key] = argument
            if email_changed:
                profile["verified_email"] = None
                profile.pop("verified_at", None)
                profile["generation"] = profile.get("generation", 1) + 1
        if email_changed:
            store.save(profile, [], "configuration", error="Account email changed; verify and refresh usage.")
        print("Profile metadata updated.")
    elif action == "list":
        config = store.config()
        for key, profile in config["profiles"].items():
            default = " *" if config["defaults"].get(profile["provider"]) == profile["name"] else ""
            print(f'{key}{default}  {clean_text(profile.get("email") or profile.get("verified_email") or "email not set")}')
    elif action == "use":
        profile = store.profile(args.provider, args.name)
        with store.edit() as config:
            config["defaults"][args.provider] = profile["name"]
        print(f'Next ai-sub run {args.provider} uses {profile["name"]}. Running sessions keep their account.')
        for row in extension_state(store, args.provider):
            if row["needs_switch"]:
                print(f'{row["extension"]} (Chrome profile {row["chrome_profile"]}) is not recorded as '
                      f'{clean_text(row["expected_email"] or row["selected_profile"])}. '
                      f'Run ai-sub extension open {args.provider} and switch its sign-in, '
                      f'then run: ai-sub extension done {args.provider}')
    elif action == "extension":
        if args.mode == "status":
            if args.name:
                raise UserError("extension status reports the selected profiles; omit the account name.")
            print(json.dumps(extension_state(store, args.provider), indent=2))
        elif args.mode == "open":
            if not args.provider:
                raise UserError("Specify the provider: ai-sub extension open PROVIDER [NAME]")
            profile = store.profile(args.provider, args.name)
            if not EXTENSION_PAGES[args.provider]:
                raise UserError(f"No settings page is known for the {EXTENSIONS[args.provider]}; "
                                "open it from Chrome's toolbar.")
            # Always pass a profile directory: `open -a` does not load extension pages in a chosen profile.
            chrome_open(EXTENSION_PAGES[args.provider], profile.get("chrome_profile") or "Default")
            print(f'Opened {EXTENSIONS[args.provider]} settings in Chrome profile '
                  f'{profile.get("chrome_profile") or "Default"}. Sign in as '
                  f'{clean_text(profile.get("email") or profile.get("verified_email") or profile_key(profile))}, '
                  f'then run: ai-sub extension done {args.provider}')
        else:
            if not args.provider:
                raise UserError("Specify the provider: ai-sub extension done PROVIDER [NAME]")
            profile = store.profile(args.provider, args.name)
            with store.edit() as config:
                config.setdefault("extensions", {})[extension_slot(profile)] = {
                    "profile": profile_key(profile), "recorded": time.time()}
            print(f'Recorded {EXTENSIONS[args.provider]} in Chrome profile '
                  f'{profile.get("chrome_profile") or "Default"} as {profile_key(profile)}.')
    elif action == "login":
        profile = login_profile(store, args.provider, args.name)
        login(store, profile)
        select_profile(store, profile)
    elif action == "logout":
        profile = store.profile(args.provider, args.name)
        command = [binary(args.provider), *(["auth"] if args.provider == "claude" else []), "logout"]
        result = subprocess.run(command, env=cli_env(store, profile))
        if result.returncode == 0:
            with store.edit() as config:
                config["profiles"][profile_key(profile)].update(verified_email=None, verified_at=None)
            store.save(profile, [], "configuration", error="Signed out; sign in before using this profile.")
        return result.returncode
    elif action == "verify":
        print(json.dumps(identity(store, store.profile(args.provider, args.name)), indent=2))
    elif action in ("inbox", "usage-page", "reauth-info"):
        profile = store.profile(args.provider, args.name)
        if action == "inbox":
            if not profile.get("inbox"):
                raise UserError("Set the inbox first: ai-sub configure PROVIDER NAME --inbox https://YOUR-MAIL-SITE/")
            chrome_open(profile["inbox"], profile.get("chrome_profile"))
        elif action == "usage-page":
            url = "https://chatgpt.com/codex/settings/usage" if args.provider == "codex" else "https://claude.ai/settings/usage"
            chrome_open(url, profile.get("chrome_profile"))
        else:
            pending = read_json(store.home / "pending" / (profile_key(profile).replace("/", "-") + ".json"))
            print(json.dumps({"profile": profile_key(profile), "email": profile.get("email"),
                              "inbox": profile.get("inbox"), "chrome_profile": profile.get("chrome_profile"),
                              "pending_login": pending}, indent=2))
    elif action == "run":
        extra = args.args
        name = extra.pop(0) if extra and not extra[0].startswith("-") else None
        profile = store.profile(args.provider, name)
        extra = extra[1:] if extra[:1] == ["--"] else extra
        from handoff import policy, supervise
        if policy(store, args.provider)["enabled"]:
            return supervise(store, profile, extra)
        identity(store, profile)
        command, env = session_command(store, profile, extra)
        print(f'Starting {profile_key(profile)}', file=sys.stderr, flush=True)
        os.execvpe(command[0], command, env)
    elif action in ("auto", "sessions"):
        from handoff import configure, sessions
        if action == "auto":
            configure(store, args.mode, args.provider, args.threshold, args.fallback, args.clear_fallback)
        else:
            sessions(store)
    elif action == "switch":
        from handoff import request_switch
        result = request_switch(store, args.target, cancel=args.cancel)
        print(json.dumps(result) if args.json else result["message"])
    elif action == "dashboard":
        from dashboard import launch, snapshot
        if args.json:
            if args.refresh:
                raise UserError("Use status --refresh to collect usage; dashboard --json only reads observations.")
            print(json.dumps(snapshot(store)))
        else:
            launch(store, once=args.once, open_browser=not args.no_open, refresh=args.refresh)
    elif action == "statusline":
        profile = store.profile("claude", args.name)
        raw = sys.stdin.read(2_000_000)
        own_line = statusline(store, profile, raw)
        previous = os.environ.get("AI_SUB_PREVIOUS_STATUSLINE")
        if previous:
            try:
                result = subprocess.run(previous, shell=True, input=raw, capture_output=True, text=True, timeout=3)
                if result.returncode == 0 and result.stdout.strip():
                    print(result.stdout.rstrip())
            except subprocess.SubprocessError:
                pass
        print(own_line)
    elif action in ("status", "recommend", "watch", "history"):
        profiles = chosen_profiles(store, args.provider, args.name)
        if getattr(args, "refresh", False):
            for profile in profiles:
                refresh(store, profile)
        if action == "status":
            report(store, profiles, args.json)
        elif action == "recommend":
            available, key, _ = recommend(store, profiles)
            print(f"{key}: at least {available:g}% remaining across its reported windows. No account was switched.")
        elif action == "watch":
            if args.interval < 60:
                raise UserError("Use an interval of at least 60 seconds.")
            while True:
                for profile in profiles:
                    refresh(store, profile)
                print(dt.datetime.now().astimezone().isoformat())
                report(store, profiles)
                sys.stdout.flush()
                if args.once:
                    break
                time.sleep(args.interval)
        else:
            if not 1 <= args.days <= 90:
                raise UserError("History retains up to 90 days; choose 1–90.")
            keys = {profile_key(p) for p in profiles}
            with contextlib.closing(store.db()) as db:
                rows = db.execute("SELECT profile,observed,source,windows,error FROM samples "
                                  "WHERE observed >= ? ORDER BY observed", (time.time() - args.days * 86400,))
                for key, observed, source, windows, error in rows:
                    if key in keys:
                        print(json.dumps({"profile": key, "observed_at": reset_text(observed),
                                          "source": source, "windows": json.loads(windows), "error": error}))
    elif action == "doctor":
        print(f"State: {store.home}")
        for provider in PROVIDERS:
            print(f"{provider}: {shutil.which(provider) or 'not installed'}")
        print("Chrome: " + ("installed" if Path("/Applications/Google Chrome.app").exists() else "not found"))
        print("Credential override variables present: " + ", ".join(k for k in AUTH_ENV + ROUTING_ENV if os.environ.get(k)))
        print("Codex live reads require network and access to its CLI home/Keychain.")
        print("Claude quota collection starts after a response in ai-sub run claude.")
        print("Email-code handling needs an authenticated inbox and browser/connector access; it is not a daemon feature.")


if __name__ == "__main__":
    sys.modules.setdefault("ai_sub", sys.modules[__name__])
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        sys.exit(130)
    except (UserError, OSError, subprocess.SubprocessError, ValueError, sqlite3.Error) as exc:
        # Never echo raw subprocess output or untrusted credential-containing provider errors.
        message = str(exc) if isinstance(exc, UserError) else f"{type(exc).__name__}: operation failed; check permissions/configuration."
        print("ai-sub: " + message, file=sys.stderr)
        sys.exit(1)
