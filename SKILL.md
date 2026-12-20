---
name: ai-subscriptions
description: Run one local conversation across Codex and Claude subscription accounts, recover exhausted sessions without a model call, manage profiles and usage, and guide subscription sign-in. Use for subscription account switching, quota checks, task continuity, or subscription login; not API-key billing.
---

Use the bundled terminal command `ai-sub`. If it is not on PATH, run
`python3 scripts/ai_sub.py` relative to this skill's resolved directory. The same
installation serves both Codex and Claude Code; its state lives in `.state/`
beside this file unless `AI_SUB_HOME` overrides it.

## One console across providers

For a shared conversation with automatic account changes, run `ai-sub` or
`ai-sub chat` in the user's project. The local console owns the event log and
controls; it does not ask an exhausted model to produce a checkpoint. Both
Claude → Codex and Codex → Claude are supported here. Type `accounts`, then a
number, account name, or email. Slashes are optional: plain `exit`, `stop`, and
`save` work without model quota, even while a task is running. Account choices
never become model prompts. Explicit choices do not silently fall through to a
different provider on a sign-in error. Type `y` or `n` for tool permissions;
answer native questions directly. Ctrl-C stops work and Ctrl-D saves and exits.

`ai-sub resume` opens a numbered picker; `ai-sub resume last` reopens the latest
conversation for the current project. Recent work also appears on startup.
`ai-sub chats` lists saved conversations; IDs and `chat --resume ID` still work.
When an older managed native session is already exhausted, `ai-sub recover`
offers a numbered picker. The older `ai-sub save RUN_ID` command also
reads its transcript locally, retains tool observations and original prompts,
and prints a shared-console resume command. This needs no model call or login
refresh. Exit the original native session before resuming work in the saved copy.
Check the recovered-record count; do not claim complete history when no native
transcript was found. Saving does not stop the original session or undo files.

The console tries each eligible profile at most once per user request, verifies
native sign-in, and can attempt unknown capacity without calling it available.
It never makes paid standby probes. On a quota failure it saves local state,
stops its own worker and native helpers, and only then starts a replacement.
Foreground work is supported; explicitly backgrounded Claude tools and scheduled
wakeups are declined. Long histories retain the full log with a marked prompt
excerpt. Native settings and approvals remain provider-specific.

The older `ai-sub run PROVIDER`, shell wrappers and Claude `/account` mod still
use the cooperative handoff workflow below. Do not describe their limitations
as limitations of the shared console, or imply a running native CLI was converted
just because a shared-console conversation was created.

Native startup can use a freshly verified standby, but missing or stale standby
quota must not block opening the selected CLI. It starts the selected account
so remaining capacity and local account controls are accessible. Startup does
not make paid Claude standby probes. Mid-session native handoffs still require
their verified capacity and checkpoint checks.

## Account and session workflow

1. Run `ai-sub list` and `ai-sub status` to identify registered profiles and data
   freshness. Account labels are separate for `codex` and `claude`.
2. Register another subscription with `ai-sub add PROVIDER NAME --email ADDRESS`.
   Use `--current` only to register the CLI's current home without copying tokens.
   New profiles have independent CLI configuration and history. Existing plugins,
   settings, and conversations are not migrated automatically.
3. `ai-sub login PROVIDER NAME` starts the official login. Run it in an interactive
   terminal that stays alive while browser steps complete. For browser/email steps,
   read [references/reauth.md](references/reauth.md).
4. `ai-sub verify PROVIDER NAME` checks subscription authentication and the expected
   email. When the user asks to switch, run `ai-sub use PROVIDER NAME`; a new
   `ai-sub run PROVIDER` session then uses that profile. A specific launch can use
   `ai-sub run PROVIDER NAME -- CLI_ARGUMENTS`.

The global installer configures zsh/bash so new terminals route ordinary
interactive `claude` / `codex` commands through `ai-sub run` with the selected
profile. Setup is once per machine; already-open shells can source `native.zsh`
once or open a new terminal. `--no-native` and `--project` skip persistence.
See [shell setup](README.md#use-plain-claude-or-codex).
Interactive `claude login` and `claude auth login` show a local account picker
when several profiles exist. `claude login NAME` / `ai-sub login claude NAME`
select one directly. The profile's email is pre-filled and verified afterward;
successful explicit login selects that profile for subsequent plain `claude`
starts. Failed login leaves the selection unchanged. An `--email` matching one
registered profile selects it directly. Login and logout require no model quota.
Interactive `claude auth status`, `claude logout` and `claude auth logout` use
the selected profile.
`ai-sub logout PROVIDER NAME` signs out the named profile locally, without a
model call or a successful identity check, even when quota is exhausted.
`ai-sub claude NAME` / `ai-sub codex NAME` open the named profile, with its own
login retry. Unknown names fail before accessing the default account. Use `--`
to pass a literal one-word task instead of an account name. Native administrative
commands and quoted multiword prompts retain their usual routing, and
`ai-sub claude login [NAME]` equals `ai-sub login claude [NAME]`. An interactive
start whose profile is signed out or signed into another account starts that
profile's sign-in, verifies the email, then continues; a failed sign-in stops.
Headless workers, other native administration and editor extensions retain their own
launch configuration. `command claude` / `command codex` bypass these functions.

The Claude in Chrome extension keeps its own sign-in. When `use` reports an
extension notice, run `ai-sub extension open PROVIDER`. The user switches the
account, then record it with `ai-sub extension done PROVIDER`. Agents cannot click
extension UI; see [references/extensions.md](references/extensions.md).

`use` changes the launcher default for new sessions. Automatic handoffs are a
separate opt-in workflow described below. Do not log out a current session to
implement a switch. Do not overwrite or copy provider credential files.
Account labels, expected emails, inbox URLs, and Chrome profile directory names
are stored in the private registry. Official CLIs retain their OAuth credentials;
new Codex profiles require the OS Keychain, and Claude uses native credential
storage. Passwords and reauthentication codes do not belong in the skill, registry,
chat replies, usage database, or shell arguments.

## Quota workflow

- `ai-sub dashboard` opens the local graphical usage chart. It rereads saved
  observations every 15 seconds while the command runs; `--refresh` fetches
  Codex usage once first. Missing windows stay unknown, including weekly-only
  Codex reports. `dashboard --json` is a read-only normalized data interface.
- For an always-visible VS Code indicator, run `python3 install.py --vscode`
  from the checkout in the user's regular terminal, then reload VS Code. The
  right-hand status-bar item opens the full chart. It displays local usage;
  native VS Code agent extensions are not supervised by it.
- `ai-sub status --refresh` fetches Codex limits using `account/rateLimits/read`
  and Claude limits using the native `get_usage` control request. Neither sends
  a model prompt. Claude reads are shared across sessions and paced to once per
  minute per account. Only normalized quota fields are retained.
- Claude's full usage report includes model-specific limits. An explicit null
  five-hour window in that report supports plans without that limit; an omitted
  window in a stream/status-line update remains unknown. Partial status-line
  updates retain a recent full report's scoped limits and original timestamp.
- `ai-sub watch --interval 240` monitors in a terminal. The global installer can
  also set up a 4-minute macOS background sampler; see the installation README.
- `ai-sub history --days 7` shows recorded observations, with up to 90 days retained.
- `ai-sub recommend PROVIDER --refresh` ranks accounts with complete, fresh
  applicable quota windows. It never changes the selected account.

Use the provider's reset timestamp, not a calendar-week assumption. Unknown,
expired, or older-than-5-minute data is not evidence of available quota. Preserve
server-reported blocks even when a displayed percentage is low. Percentages from
different snapshots or subscriptions cannot be summed into weekly usage. Data
starts when monitoring is enabled; there is no fabricated historical backfill.

## Automatic task handoffs

When the user requests automatic switching, use `ai-sub auto on [PROVIDER]`
(default threshold: 90% used). Launch with `ai-sub run PROVIDER [NAME]` from the
actual repository/worktree. `ai-sub auto status` shows policy, and `ai-sub sessions`
shows managed runs and checkpoint paths. `ai-sub auto off [PROVIDER]` disables it.
Read [references/handoff.md](references/handoff.md) for setup and supported modes.

New managed launches check capacity before starting a CLI and choose a verified,
fresh standby when the selected account is already at its threshold or was last
seen full before a still-future reset. If no standby qualifies, open the selected
CLI; do not block access to its remaining quota or local account controls.
An empty or stale update never clears known
exhaustion or becomes fresh evidence for a mid-session handoff. Do not tell a user that
an exhausted active session has switched just because another managed run is
healthy: match the run's profile, directory, faults and checkpoint state.
Claude-to-Claude handoffs preserve native manual/plan/acceptEdits/auto/dontAsk
mode changes. Unsupported modes and Codex permission changes suspend switching.
If a rate-limited turn could not save a checkpoint, exit that CLI before starting
an available profile in the same worktree; files persist, full conversation
memory does not. Commands must be entered at the shell, not as Claude chat text.

A managed session requests a checkpoint when fresh quota reaches its threshold
and another verified account has fresh, complete capacity. Same-provider accounts
are preferred. The person can also move a managed session at any time with
`/account` in Claude or `ai-sub switch PROVIDER/NAME` from that session's shell;
the target must ultimately be a different verified account that is not blocked.
If the source has exhausted quota or the target needs login, the picker queues
a local switch and asks the user to type `/exit`. After the native child exits,
the supervisor saves the transcript locally, signs into only the selected profile
if needed, verifies identity/capacity, and reopens with a recap-only prompt. It
does not invent a checkpoint or automatically replay work. Older running
supervisors need a restart; the picker gives full shell commands instead of
queueing work they cannot handle. To allow Codex → Claude, explicitly configure
`ai-sub auto on codex --fallback claude/NAME`; only that Claude profile is eligible.
Use `--clear-fallback` with `auto on codex` to remove it. No reverse transfer is
implemented. Codex must use workspace-write and on-request for this move; Claude
starts with its own manual permission mode and required sandboxing. Do not claim
that custom Codex security policies or prior approvals transfer to Claude.

On an `AI-SUB HANDOFF REQUEST`, finish active work, collect subagent results and
wait for background jobs. Return the requested `ai-sub-handoff` JSON block in
your final response with an accurate task status, constraints, tests and next
steps. The native Stop hook saves it; no shell/file-write action is necessary.
Do not commit, stash or undo repo changes just to hand off. Do not claim a job
finished unless it did. Preserve unresolved approvals as blockers.

The replacement starts in the exact same directory only after the outgoing CLI
exits. Read its supplied checkpoint and repo instructions, inspect current files,
and continue only unfinished authorized work. A completed task or one waiting
for user input must remain idle. Checkpoints summarize task context; they do not
transfer full native conversation history or expand permissions.

Existing bare CLI, desktop and VS Code extension sessions cannot be adopted.
Foreman's headless workers are not supervised by `ai-sub run`; see
[the integration boundary and checkpoint format](references/foreman.md).
Codex requires all injected hooks to be trusted in `/hooks` for each profile,
then a restart. Claude requires native workspace trust and empty background-task
reports. Missing/stale quota, absent hooks or an unsafe checkpoint prevents a
switch. Do not kill an arbitrary running agent to force a handoff.

For implementation limits and supported interfaces, read
[references/providers.md](references/providers.md). Use `ai-sub doctor` for a local
capability check. Do not claim an inbox integration or live usage check worked until
it was actually connected and verified.
