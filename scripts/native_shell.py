"""Route ordinary interactive CLI starts through ai-sub without wrapping workers."""
from __future__ import annotations

import os
import sys

import ai_sub as app


COMMANDS = {
    "claude": {"agents", "attach", "auth", "auto-mode", "daemon", "doctor", "gateway",
               "help", "import", "install", "kill", "logs", "mcp", "plugin", "plugins",
               "purge", "remote-control", "respawn", "rm", "self-hosted-runner",
               "setup-token", "stop", "ultrareview", "update"},
    "codex": {"app", "app-server", "apply", "a", "cloud", "completion", "debug", "exec", "e",
              "features", "help", "login", "logout", "mcp", "mcp-server", "review", "sandbox"},
}


def passthrough(provider, extra):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return True
    if extra and extra[0] in COMMANDS[provider]:
        return True
    # Leave -- and its following prompt intact. Supported option values are not
    # flags, even if the user typed a value that resembles --help or --print.
    values = {"-m", "--model", "-s", "--sandbox", "-a", "--ask-for-approval",
              "--effort", "--permission-mode"}
    flags = {"--help", "-h", "--version", "-V", "-v"}
    if provider == "claude":
        flags |= {"--print", "-p"}
    skip = False
    for value in extra:
        if skip:
            skip = False
            continue
        if value == "--":
            break
        key = value.split("=", 1)[0]
        if key in flags:
            return True
        skip = value in values
    return False


def launch(provider, extra, name=None):
    # Login must work before identity checks and handoff argument validation.
    # Use the same profile as interactive sessions, including for auth status
    # and logout; authenticating the native default home cannot repair it.
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if provider == "claude" and extra[:1] == ["logout"]:
        extra = ["auth", *extra]
    auth = extra[:1] in (["login"], ["logout"], ["auth"])
    if provider == "claude" and interactive and auth:
        extra = ["auth", *extra] if extra[0] in ("login", "logout") else extra
        if len(extra) > 1 and not any(arg in ("--help", "-h") for arg in extra):
            store = app.Store()
            if extra[1] == "login":
                options = extra[2:]
                if options and not options[0].startswith("-"):
                    name, options = options[0], options[1:]
                parser = app.argparse.ArgumentParser(add_help=False)
                parser.add_argument("--email")
                selected, _ = parser.parse_known_args(options)
                profile = app.login_profile(store, provider, name, selected.email)
                app.login(store, profile, extra=options)
                app.select_profile(store, profile)
                return 0
            profile = store.profile(provider, name)
            print(f'Using {app.profile_key(profile)} for Claude authentication.', file=sys.stderr, flush=True)
            command = [app.binary(provider), *extra]
            os.execvpe(command[0], command, app.cli_env(store, profile))
            return 0
    if name is None and passthrough(provider, extra):
        # No Store, login checks, environment cleanup, or hooks for native admin
        # commands and headless workers. Shell functions are invisible to which().
        command = [app.binary(provider), *extra]
        os.execvpe(command[0], command, dict(os.environ))
        return 0
    run_args = ["run", provider, *([name] if name is not None else []), "--", *extra]
    try:
        try:
            return app.main(run_args)
        except app.LoginNeeded as exc:
            if not interactive:
                raise
            # Signed out, or signed into another account: sign in now and
            # continue, instead of sending the person off to another command.
            print(f"ai-sub: {exc}", file=sys.stderr, flush=True)
            app.login(app.Store(), exc.profile)
            return app.main(run_args)
    except app.UserError as exc:
        raise app.UserError(f"{exc}\nShell integration is active. For an unmanaged native invocation, "
                            f"use command {provider} ... (no ai-sub account routing or handoffs).") from None
