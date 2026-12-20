"""Claude sign-in end dates: read them locally and optionally report them to a monitoring server.

`claude auth status --json` gives each profile's `loginExpiresAt`. A claude.ai sign-in has a hard
end date that renewing does not move, so a lapsed sign-in stops every session and agent on that
profile. `ai-sub signins` lists them; `ai-sub signins report` posts them to a configured endpoint
(off until `ai-sub signins setup --url URL` is run). The launchd sampler reports at most hourly.

Reporting sends only provider, profile name, the signed-in email, logged-in state, end date and the
fix command. The machine token is read from the login Keychain (or MWC_AGENT_TOKEN) and is never
printed, logged or written to state.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from ai_sub import UserError, binary, chosen_profiles, cli_env, read_json, write_json

ET = ZoneInfo("America/New_York")
REPORT_EVERY_SECONDS = 3600
STATUS_TIMEOUT = 30
POST_TIMEOUT = 20
ENDPOINT_PATH = "/api/agent/sign-ins"
DEFAULT_KEYCHAIN_SERVICE = "mwc-agent-token"
SECURITY = "/usr/bin/security"
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def settings_path(store):
    return store.home / "signins.json"


def settings(store):
    return read_json(settings_path(store), {})


def save_settings(store, value):
    write_json(settings_path(store), value)


@contextlib.contextmanager
def _locked(store):
    """Serializes every writer of signins.json (setup and the sampler's outcome record)."""
    fd = os.open(store.home / "signins.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def setup(store, url=None, keychain_service=None, disable=False, ignore=(), unignore=()):
    with _locked(store):
        return _setup(store, url, keychain_service, disable, ignore, unignore)


def _setup(store, url, keychain_service, disable, ignore, unignore):
    current = settings(store)
    ignored = set(current.get("ignore", []))
    for name in ignore:
        if not _NAME.match(name):
            raise UserError("Give the Claude profile name, e.g. --ignore current")
        ignored.add(name)
    ignored -= set(unignore)
    current["ignore"] = sorted(ignored)
    if disable:
        current.pop("url", None)
        save_settings(store, current)
        return "Reporting is off. `ai-sub signins` still lists end dates locally."
    if url:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.path not in ("", "/"):
            raise UserError("Use the server's https base URL, e.g. https://example.com")
        current["url"] = f"https://{parsed.netloc}"
    if keychain_service:
        if not _NAME.match(keychain_service):
            raise UserError("Keychain service names use letters, digits, dot, dash and underscore.")
        current["keychain_service"] = keychain_service
    save_settings(store, current)
    muted = f' Not reported: {", ".join("claude/" + n for n in current["ignore"])}.' if current["ignore"] else ""
    return (f'Reporting to {current.get("url", "(no URL set)")} with Keychain item '
            f'{current.get("keychain_service", DEFAULT_KEYCHAIN_SERVICE)}.{muted}')


def parse_instant(value):
    """ISO string or epoch (s or ms) → aware UTC datetime, or None."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            seconds = value / 1000 if value > 1e11 else value
            return dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
        text = str(value).strip().replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(text)
    except (ValueError, OverflowError, OSError):
        return None
    if parsed.tzinfo is None:
        return None  # naive local time is ambiguous; never guess a zone
    return parsed.astimezone(dt.timezone.utc)


def iso(instant):
    return instant.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_status(store, profile, run=subprocess.run):
    """One profile's sign-in as a report entry. Never raises for a CLI failure."""
    entry = {"provider": "claude", "profile": profile["name"], "account": None, "loggedIn": False,
             "expiresAt": None, "fixCommand": f'ai-sub login claude {profile["name"]}'}
    try:
        result = run([binary("claude"), "auth", "status", "--json"], env=cli_env(store, profile),
                     capture_output=True, text=True, timeout=STATUS_TIMEOUT)
        data = json.loads(result.stdout or "{}")
    except (subprocess.TimeoutExpired, OSError, ValueError, UserError) as error:
        entry["error"] = type(error).__name__
        return entry
    if result.returncode != 0 or not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
        entry["error"] = "unexpected output"
        return entry
    entry["loggedIn"] = data["loggedIn"]
    email = data.get("email")
    entry["account"] = email if isinstance(email, str) and 0 < len(email) <= 200 else None
    expires = parse_instant(data.get("loginExpiresAt"))
    entry["expiresAt"] = iso(expires) if expires else None
    return entry


def collect(store, run=subprocess.run):
    return [read_status(store, p, run) for p in chosen_profiles(store, "claude") if _NAME.match(p["name"])]


def remaining_text(expires, now):
    seconds = (expires - now).total_seconds()
    if seconds <= 0:
        return "ended"
    hours = seconds / 3600
    if hours < 48:
        return f"in {max(1, round(hours))} h"
    return f"in {round(hours / 24)} days"


def describe(entries, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    lines = []
    for e in entries:
        who = e["account"] or "unknown account"
        if "error" in e:
            state = f'status unreadable ({e["error"]}); not reported'
        elif not e["loggedIn"]:
            state = "SIGNED OUT"
        elif e["expiresAt"]:
            ends = parse_instant(e["expiresAt"])
            local = ends.astimezone(ET)
            state = f'ends {local.strftime("%a %b %-d, %-I:%M %p %Z")} ({remaining_text(ends, now)})'
        else:
            state = "signed in, no end date reported (long-lived token or older CLI)"
        lines.append(f'claude/{e["profile"]:<12} {who:<34} {state}')
        if "error" in e:
            continue
        if not e["loggedIn"] or (e["expiresAt"] and (parse_instant(e["expiresAt"]) - now).total_seconds() < 72 * 3600):
            lines.append(f'  fix: {e["fixCommand"]}')
    return "\n".join(lines) or "No Claude profiles saved. Run: ai-sub add claude NAME --email ADDRESS"


def token(cfg, run=subprocess.run):
    if os.environ.get("MWC_AGENT_TOKEN"):
        return os.environ["MWC_AGENT_TOKEN"].strip()
    service = cfg.get("keychain_service", DEFAULT_KEYCHAIN_SERVICE)
    account = os.environ.get("USER", "")
    for args in (["-a", account, "-s", service], ["-s", service]):
        try:
            result = run([SECURITY, "find-generic-password", *args, "-w"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry the bearer token to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _open(request, timeout):
    return _OPENER.open(request, timeout=timeout)


def _with_deadline(fn, seconds):
    """Run fn in a daemon thread; give up after `seconds` so a stuck DNS lookup cannot hold the sampler lock."""
    box = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as error:  # re-raised in the caller
            box["error"] = error

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise TimeoutError("report took too long")
    if "error" in box:
        raise box["error"]
    return box["value"]


def post(url, secret, body, opener=_open):
    request = urllib.request.Request(url + ENDPOINT_PATH, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {secret}",
                                              "User-Agent": "ai-sub-signins"})
    def send():
        try:
            with opener(request, timeout=POST_TIMEOUT) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    return _with_deadline(send, POST_TIMEOUT + 10)


def _record(store, outcome):
    """Save the outcome onto the settings as they are now, so a concurrent setup/--disable is never undone."""
    now = time.time()
    with _locked(store):
        cfg = settings(store)
        if not cfg.get("url"):
            return
        cfg["last_attempt"] = now
        if outcome == "reported":
            cfg["last_reported"] = now
        cfg["last_outcome"] = outcome
        save_settings(store, cfg)


def report(store, run=subprocess.run, opener=_open, entries=None):
    """Post this Mac's sign-ins. Returns a one-line outcome (never the token)."""
    cfg = settings(store)
    if not cfg.get("url"):
        return "not configured (run: ai-sub signins setup --url https://SERVER)"
    secret = token(cfg, run)
    if not secret:
        _record(store, "no machine token")
        return f'no machine token (Keychain item {cfg.get("keychain_service", DEFAULT_KEYCHAIN_SERVICE)} or MWC_AGENT_TOKEN)'
    entries = collect(store, run) if entries is None else entries
    ignored = set(cfg.get("ignore", []))
    # A profile whose status could not be read is left out, never reported as signed out.
    usable = [e for e in entries if "error" not in e and e["profile"] not in ignored]
    if not usable and any("error" in e for e in entries):
        _record(store, "skipped")
        return "skipped (could not read any sign-in status)"
    body = {"checkedAt": iso(dt.datetime.now(dt.timezone.utc)),
            "signIns": [{k: e[k] for k in ("provider", "profile", "account", "loggedIn", "expiresAt", "fixCommand")}
                        for e in usable][:20]}
    try:
        status = post(cfg["url"], secret, body, opener)
    except (urllib.error.URLError, OSError, TimeoutError) as error:
        outcome = f"unreachable ({type(error).__name__})"
    else:
        outcome = "reported" if status == 200 else f"server answered {status}"
    _record(store, outcome)
    return outcome


def report_if_due(store, now=None, **kwargs):
    """Hourly from the sampler. Retries an unsuccessful attempt after 15 minutes."""
    cfg = settings(store)
    if not cfg.get("url"):
        return None
    now = now or time.time()
    if now - cfg.get("last_reported", 0) < REPORT_EVERY_SECONDS:
        return None
    if now - cfg.get("last_attempt", 0) < 900:
        return None
    return report(store, **kwargs)

