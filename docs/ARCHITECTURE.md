# Architecture

Technical reference for how synapse-engine actually works internally — the
audience is a developer (human or AI) about to change code here, not someone
setting it up. For setup/deployment, see [`README.md`](../README.md).

## The dispatch pipeline

Every input source — the email listener, the Telegram listener, and the
reminder scheduler — funnels through the same two-step call:

```python
prompt = sync_and_build_prompt(IncomingMessage(...))
result = pipe_to_provider(prompt, session_id=..., extra_env=...)
```

`sync_and_build_prompt()` (`core/pipe.py`) runs a pre-flight `git pull
--rebase` against the vault, then wraps the raw message in a standardized
YAML metadata block (`Type`, `Sender`, `Context`, `Current Time`, plus
`Notify` for scheduled work reminders) that includes the git sync result. It's named for both things it does — the git
status text is embedded in the returned prompt, not a side channel you can
ignore. `pipe_to_provider()` resolves
the configured provider via `providers.get_provider()`, invokes its
`generate_response()`, and normalizes the result.

**Attachments are staged, not committed.** Email/Telegram attachments and
`gmail get-attachment` downloads all go through `utils/staging.py`, which
writes them to the vault's gitignored `.ingest/` folder (date-prefixed,
`_1`/`_2` on collisions) and lists their absolute paths in the prompt. Each
staging call first deletes staged files older than 24h, so no cleanup job is
needed. The agent keeps a file only by moving it into `assets/<area>/` and
linking it from a note (vault `CLAUDE.md`'s Attachments rule); anything left
in `.ingest/` simply expires. A stale path (e.g. a Telegram quota retry
tapped more than 24h later) points at a deleted file.

**This envelope is not optional.** A prompt built as a bare string instead of
`sync_and_build_prompt(IncomingMessage(...))` arrives at the AI provider looking like an
unattributed instruction injected mid-conversation — and gets treated as a
prompt-injection attempt, including by the provider's own safety behavior.
This has happened in production (an early version of the retry-after-auth
feature built its retry prompt as a raw string). Any code that needs to feed
text back into the pipeline — retries, nudges, internally-generated
follow-ups — must go through `sync_and_build_prompt`, never around it.

### Providers

`providers/` implements a small `AIProvider` ABC (`base.py`) with one concrete
class per backend: `ClaudeProvider`, `GeminiProvider` (deprecated), `AgyProvider`,
and `EchoProvider` (a no-op stub for tests/dev). `providers/__init__.py`'s
`get_provider()` is a factory that constructs a fresh provider instance per
call, reading the active provider name from `config.get_ai_provider()`.

**Rule: valid provider names live in exactly one place —
`providers/__init__.py`'s `PROVIDER_REGISTRY` dict** (`{name: class}`).
`get_provider()` and both channels' `/provider` command handlers all check
membership against it. Never hardcode a tuple/list of provider names at a
new call site — a hardcoded tuple in one listener but not the other is
exactly how `/provider agy` worked on Telegram but not email.

Each real provider shells out to its CLI binary as a subprocess, passing the
prompt on stdin/argv and parsing JSON from stdout. All three currently
duplicate their own subprocess-env setup, locking, and error handling rather
than sharing an implementation in `base.py` — see "Known rough edges" below.

### Claude permission mode

Applies to `ClaudeProvider` only; `AgyProvider` is unchanged and still runs
its CLI with its own skip-permissions flag.

`ClaudeProvider._base_cmd()` is the only place permission flags are set, for
both the main call and the `--resume` fallback. `CLAUDE_PERMISSION_MODE`
(`config.py`) selects the mode: `auto` (default) or `bypass`.

In `auto` mode the flags are `--permission-mode auto --permission-prompts none
--settings <json>`. `-p` is one-shot, so nothing may wait for a prompt:
blocked calls are denied and the agent continues. `bypass` uses the legacy
`--dangerously-skip-permissions` and is a rollback only; `main.py` logs a
startup warning when it is active.

`providers/claude_agent_settings.py` builds the deny rules: secret paths as
absolute `//` rules (Read and Edit, including `/proc` and the configured
calendar/SmartThings token and credentials paths), `Edit` on the engine tree,
`env`/`printenv`, and Edit-deny on the agent's own Claude config
(`<vault>/.claude/settings*.json`, `~/.claude.json`). `~/.claude/projects` is
deliberately readable.

claude.ai account connectors (Gmail, Drive, Docs and any others attached to
the logged-in account) are disabled in every mode: `generate_response()` sets
`ENABLE_CLAUDEAI_MCP_SERVERS=false` in the subprocess environment (via
`setdefault`, so an explicit `.env` value wins). The agent uses the vault's
own CLIs (`gmail`, `calendar`, ...) instead, per vault `CLAUDE.md` Mandate 11.

Denials go into `stats["permission_denials"]`, are logged at WARNING, and
become an always-on reply footer through `utils/stats_formatter.py`
(`format_denials_footer`). Silent runs only log them.

Limits: the agent runs as the same OS user as the engine and inherits every
secret its tools need (the `etrade` CLI sends the PIN prompt itself, so it
needs the bot token and email password). The deny rules are a backstop; the
auto-mode check is the main control. OS-level isolation is future work.

### `GLOBAL_PROVIDER_LOCK`

The vault (`VAULT_PATH`) is a shared mutable git repo: the AI provider's own
shell tool can run arbitrary `git` commands against it, and the ingestion
service independently runs `git pull`/`commit`/`push` against the same
directory from other threads (`pipe.py`'s pre-flight sync, `scheduler.py`'s
`reminders.json` auto-commit). `GLOBAL_PROVIDER_LOCK` (`providers/base.py`) is
a process-wide `threading.Lock` that serializes all of this.

**Rule: any code running as a thread inside the ingestion service that
touches `git` against `VAULT_PATH` or `REMINDERS_JSON_PATH` must hold this
lock first** (`pipe.py`'s pre-flight sync and `scheduler.py`'s
`reminders.json` auto-commit both do). Skipping it risks corrupting
`FETCH_HEAD` via racing concurrent `git pull`s. There is no single
chokepoint enforcing this — each in-process call site is individually
responsible for acquiring it.

**Exception: `tools/reminder_cli.py`'s own git sync doesn't acquire the lock
itself, and that's fine for its normal usage.** It's invoked by the AI's
shell tool from *within* an active provider session, and `with
GLOBAL_PROVIDER_LOCK:` wraps the *entire* `subprocess.run()` call for that
session in all three providers (`claude.py`/`gemini.py`/`agy.py`) — blocking
until the CLI process exits, including everything it shells out to
internally. So the ingestion-service thread that spawned that session
already holds the lock for reminder_cli.py's whole invocation. The gap is
narrower than "unprotected": `reminder_cli.py` run genuinely standalone — a
human at a terminal, no provider session in flight — has no
ingestion-service thread involved at all, so nothing prevents that
invocation from racing the service's own git operations.

## State and lifetime

Three long-running components share one process (wired up in `main.py`):
`EmailListener`, `TelegramListener`, and `ReminderScheduler`, each running as
a daemon thread.

**Rule: `RateLimiter` and `SessionManager` are each constructed exactly
once, in `main.py`, and passed as constructor params into all three
components.** Never construct either one anywhere else — accept it as a
parameter from whatever constructed you.

This matters most for `SessionManager`, which holds a purely **in-memory**
field — `_stats_prefs`, the per-user `/stats on|off` preference set via
`set_stats_enabled()`. A component holding its own separate instance would
never see another component's `/stats` toggle (session-ID data itself is
fine across instances, since it's read from and written to one shared JSON
file — it's specifically this in-memory field that breaks). `RateLimiter`
matters for the analogous reason: its own docstring says it's "shared across
all ingestion channels," which is only true if one instance is actually
shared.

### `UserSession`: the per-identity handle

Message-handling code doesn't call `session_manager.get_session(key)` /
`.save_session(key, id)` / `.get_stats_enabled(key)` directly with a raw key
string repeated at each call. Instead it constructs one
`UserSession(session_manager, key, stats_key=None)` (`core/session_manager.py`)
near the top of the function and passes that single handle around:

```python
session = UserSession(session_manager, key)   # stats_key defaults to key
session_id = session.session_id
session.save(result.session_id)
if session.stats_enabled:
    ...
```

`UserSession` is a thin wrapper — every method just calls the same method on
the `session_manager` it was given, so it composes with a mocked
`session_manager` in tests exactly like the manager itself would.
**Construct it directly (`UserSession(session_manager, key)`), not via a
factory method on `session_manager`** — a factory method called on a mocked
`session_manager` would return an unrelated mock, disconnected from
whatever the test configured.

`stats_key` only needs to be passed when it differs from `key` — the one
place this happens is the email listener, where session continuity is
per-thread (`key`) but the `/stats` preference is per-sender (`stats_key`),
since one person can have many threads. Everywhere else (Telegram, the
scheduler, the E*TRADE retry path) the two are the same identity, so
`stats_key` is omitted.

`get_message_session()`/`save_message_session()` (keyed by Telegram message
ID, a different identity than the user) and one-off writes to a
locally-constructed key (e.g. the scheduler's synthesized email-thread ID
for a reminder reply) still go straight through `session_manager` — they
aren't identities a `UserSession` handle is built for.

## Delivery: getting a reply back out

Each channel has one function meant to be the single place outbound
formatting happens:

- **Email** — `channels/email/reply.py`'s `send_reply(..., stats=None,
  session=None)`. Formats form tables and task-checkbox `mailto:` links
  internally.
- **Telegram** — `channels/telegram/reply_dispatch.py`'s `safe_reply_text()`
  (parse-mode-fallback retry when Telegram rejects malformed HTML/Markdown),
  `safe_edit_text()` (the same fallback for callback-query flows that edit
  an existing message instead of sending a new one, e.g. the quota-retry
  button), and `build_reply_keyboard()` (truncation + Actionable-Form/
  task-checklist detection + keyboard construction) for inline replies.
  `channels/telegram/sender.py`'s `send_telegram_message(..., stats=None,
  session=None)` for standalone sends (and `send_telegram_messages()`,
  which returns every message_id). Standalone sends never truncate: text
  over Telegram's 4096-char limit is split on line boundaries by
  `split_telegram_html()`, which closes tags still open at each split and
  re-opens them in the next part (a naive slice can cut a tag in half and
  get the whole message rejected). Each part falls back to plain text if
  Telegram still rejects its HTML.

**Rule: pass the raw `stats` dict plus a `session` handle through
`send_reply()`/`send_telegram_message()` — never pre-gate or pre-format
`stats` yourself.** Both call `utils/stats_formatter.py`'s
`append_stats_email`/`append_stats_telegram` internally, which gate on
`session.stats_enabled` (when a `session` is given — omitted, they use
`stats` as-is) before formatting and appending. This is the **one**
formatting+gating implementation for both channels — every call site uses
it, including the two below that can't call `send_reply`/
`send_telegram_message` directly:

**`channels/telegram/listener.py`** (3 call sites) and
**`core/scheduler.py`**'s inline-reply path build `reply_text`/
`response_text` themselves rather than calling `send_telegram_message` for
their primary replies, because that text also feeds
`build_reply_keyboard()`'s truncation and Actionable-Form detection, which
must run *after* the stats footer is appended. (The scheduler passes
`truncate=False` and sends through `send_telegram_messages()`, so long
scheduled results are split rather than cut off.) They call
`append_stats_telegram`/`append_stats_email` directly instead:

```python
reply_text = append_stats_telegram(reply_text, result.stats, session)
```

### Scheduled-task delivery and failure handling

**Notify modes.** A work reminder's optional `notify` field (`reminder
add/edit --notify`) is passed to the agent as a `Notify:` metadata line:
`always` (default, field omitted), `on_findings`, or `on_error`. The vault's
Scheduler rule maps each mode to the agent's output — the full result, or
the bare `SYNAPSE_OK` code word, which the provider turns into
`requires_reply=False` so the scheduler sends nothing — and has the agent
log quiet runs to the daily note's `## Scheduled Runs` section. Keeping this
in a field means task text describes only the work, not output plumbing.

`core/scheduler.py` tries hard not to lose a scheduled result or pay for a
run twice:

1. **Telegram → email fallback.** If a Telegram reminder or work result
   can't be sent, the same content goes out by email (`_email_fallback()`),
   with the email-thread session saved so replying continues the
   conversation.
2. **Saved result + auto re-send.** If both channels fail, the completed
   result is written as JSON to `UNDELIVERED_RESULTS_DIR` (default
   `undelivered_results/` next to `SESSION_STORAGE_PATH`, i.e.
   `/app/data/undelivered_results/` on QNAP). The hourly scan
   (`_resend_undelivered()`) re-delivers each one on its original channel
   (Telegram → email fallback) and deletes it once sent, so nothing is
   re-run. After `UNDELIVERED_MAX_AGE` (30 days) it gives up: alert + todo,
   then delete.
3. **Failure log.** `_handle_delivery_failure()` emails an alert, then asks
   the AI to log one todo with a short title (the reminder's `subject`, else
   the task's first line) — never the full task prompt. That prompt is built
   through `sync_and_build_prompt()` like any other. A result saved for
   re-sending gets no todo, since it would go stale once the re-send lands.
4. **Usage limits.** A quota error (`is_quota_error()`) doesn't go to the
   failure path. `_defer_for_quota()` parses the reset time
   (`"resets 8:30pm"`; 1h default if unparseable), sends **one** alert per
   limit window (Telegram, email fallback), and re-runs the task on a timer
   just after the reset. Work reminders that fire while blocked are deferred
   the same way without starting a session. The re-run gets the usual
   late-reminder context, which tells the AI to widen any fixed lookback
   window ("last 6 hours") by the delay. After `QUOTA_MAX_DEFERRALS` it
   alerts without the AI todo-logging step. Deferral timers are in-memory:
   a restart while blocked drops them.
5. **Claude auth expired.** `providers/claude.py` detects the CLI's
   `authentication_failed` error (structured field, falling back to the
   "Failed to authenticate" text), prefixes it with
   `auth_gate.AUTH_ERROR_PREFIX`, and returns after one attempt — no model
   fallback, no `--resume` retry. `pipe_to_provider()` feeds every result to
   `core/auth_gate.py`: an auth error blocks the gate, any successful Claude
   call clears it. The scheduler's `_handle_auth_failure()` drops the task
   (no retry), emails its full text so a reply can redo it (Telegram alert
   if that email fails; no AI todo-logging), and sends **one** Telegram alert
   per outage with a "🔑 Re-auth Claude" button (`claude:reauth`) that starts
   the same flow as `/update-claude-auth`. A successful login also clears the
   gate. Scheduled tasks still make one instant, zero-token attempt each
   while blocked, so credentials fixed any other way (SSH bootstrap) clear
   the gate on the next run. The gate is in-memory; a restart starts unblocked.
   While the gate is blocked, `_handle_delivery_failure()` also skips the AI
   todo-logging step.

Same function, called one layer up the stack — not a reimplementation.
Never reimplement the gate-and-format logic itself at a new call site;
always go through `append_stats_email`/`append_stats_telegram` (either
directly, or via `send_reply`/`send_telegram_message`).

## The E*TRADE PIN-auth fallback and retry mechanism

E*TRADE's automated login (`tools/stocks/wetrade_auth.py` → `etrade_login.py`)
runs in a plain Google Chrome that `tools/chrome/launcher.py` starts itself and
Playwright attaches to over CDP — no automation flags, so `navigator.webdriver`
is false; on the QNAP it runs headed on an Xvfb display. Credentials are typed
key by key (instant `fill()` is rejected), and the Chrome profile
(`~/.etrade_chrome_profile`) is a trusted device, so normal logins skip SMS.
When E*TRADE asks for SMS anyway (`StepUpRequired`) or rejects the login
(`LoginRejected`), `tools/etrade_cli.py` (shared by `options_bot_cli.py` too)
falls back to a manual OAuth PIN flow: it sends a Telegram/email prompt with a
login URL, a human completes login in their own browser and replies with the
verification code, and whichever listener receives that reply completes the
token exchange. Neither failure is retried — repeated logins risk fraud flags.

What makes this more than a one-off auth prompt: once the human completes the
PIN, **every job that failed while this login was in flight** gets retried
automatically, and each result is delivered back to wherever that job's
original request came from — even if the PIN reply arrived on a different
channel than any of them.

**Telegram gets a deferred, button-gated login link; email gets one
immediately.** E*TRADE's request token has its own short server-side expiry
that starts ticking the moment it's fetched — if the login URL is generated
right when the job fails, it can go stale before anyone actually opens it
(the message may sit unread for a while). So for Telegram, `_fallback_to_pin_auth`
writes a bare pending record (`etrade_pin_auth.create_pending_request()`, no
E*TRADE call yet) and sends a message with a single "✅ I'm ready" inline
button (`callback_data="etrade:activate"`) instead of a URL. Only when that
button is tapped — handled by `channels/telegram/listener.py`'s
`_handle_etrade_activate` — does `etrade_pin_auth.activate_pending_auth()`
actually fetch the request token and edit the same message in place to show
the URL, dropping the button so it can't be double-tapped. Running
`/update-etrade-auth` manually also counts as "I'm ready" and activates an
already-waiting pending immediately instead of requiring the tap too. Email
has no interactive buttons, so it keeps the immediate-URL behavior:
`start_pin_auth()` fetches the token eagerly, the same as before.

**Several jobs failing while one login is in flight all ride the same
login.** Rather than each failure starting (or being locked out of) its own
pending record, the pending record holds a `retries` list: the first job to
fail creates the record (and, for Telegram, sends the one button); any later
job that fails while a pending record already exists — whether still waiting
on the button or already activated — just appends its own retry-correlation
entry onto that same list via `etrade_pin_auth.queue_retry()`, with no new
message sent. Completing the one login (`complete_and_maybe_retry`) then
loops over `retries` and replays/delivers every entry independently; one
entry failing doesn't stop the rest. A manual `/update-etrade-auth` run
against an already-pending record preserves whatever's queued on it rather
than clearing it — clearing would silently orphan those jobs.

**One logical job can hit this fallback more than once — `queue_retry()`
collapses those onto a single entry instead of queuing a duplicate
replay.** A reminder firing is one `pipe_to_provider` call, but nothing
stops the agent inside that one call from retrying its own failed
`options-bot`/`etrade` tool invocation before giving up — each retried
invocation runs `_fallback_to_pin_auth` again with the identical
`SYNAPSE_REMINDER_TASK` (or, interactively, the identical
`SYNAPSE_SESSION_KEY`). `queue_retry()` keys each entry by
`_retry_identity()` (session_key, or reminder_task text) and no-ops if an
entry with that same identity is already queued, so repeat failures of one
job collapse onto the one entry that was there first. Without this, one
login completion replayed the same options-bot scan twice and sent two
duplicate emails — confirmed in production.

This works by threading a small set of `SYNAPSE_*` environment variables from
whichever component made the original dispatch call, down through
`pipe_to_provider`'s `extra_env` parameter, into the E*TRADE CLI subprocess's
environment:

| Var | Set by | Meaning |
|---|---|---|
| `SYNAPSE_SESSION_KEY` | Telegram/email listener | The session to resume on retry (interactive case) |
| `SYNAPSE_SESSION_ID` | Telegram/email listener | The active session id, if one exists yet |
| `SYNAPSE_CHANNEL` | listener or scheduler | `"telegram"` or `"email"` — where to deliver the retry result |
| `SYNAPSE_CHAT_ID` | Telegram listener | The chat whose request is being retried |
| `SYNAPSE_EMAIL_TO` / `_SUBJECT` / `_MESSAGE_ID` / `_REFERENCES` | Email listener or scheduler | Threading headers for the retry reply |
| `SYNAPSE_REMINDER_TASK` | Scheduler | The literal reminder text to replay fresh (scheduled case — never has a session to resume) |

`etrade_cli.py`'s `_fallback_to_pin_auth` reads whichever of these are
present and queues them as one entry on the pending-request record's
`retries` list (`~/.etrade_pending_auth.json`, single 120-minute TTL,
restarted from `activate_pending_auth()`'s fetch so the window covers "time
to tap the button" and "time to finish login and paste the code" either
way). **Presence of `SYNAPSE_SESSION_KEY` or `SYNAPSE_REMINDER_TASK` is
itself the signal that this fallback was triggered by a task failure** (as
opposed to a manual `/update-etrade-auth` run, which sets none of these and
so queues nothing). Once the human completes the PIN,
`tools/stocks/etrade_pin_auth.py`'s `complete_and_maybe_retry(pending,
session_manager)` iterates `retries` and, per entry, either resumes the
exact failed session (interactive case) or replays the reminder task fresh
via the same call shape `scheduler.py`'s `_handle_work_reminder` uses
(scheduled case), then delivers each result back via its own stored
channel/target — falling back to the pending record's own `chat_id` (the
chat the login prompt was sent to) when an entry doesn't carry one of its
own, which is always true for the reminder case.

If you're adding a new dispatch site that could hit an E*TRADE auth wall
(or extending this mechanism to another tool), thread the same `SYNAPSE_*`
vars through your `pipe_to_provider(..., extra_env=...)` call the way the
existing listeners and scheduler do — there's no shared builder for this
today, each producer constructs its own `extra_env` dict.

## Two CLI conventions in `tools/`

New tool CLIs (`etrade_cli.py`, `options_bot_cli.py`, `amazon_fresh_cli.py`,
`reminder_cli.py`, `smartthings_cli.py`) follow one convention: JSON output via shared `_out(data)`/
`_err(message, code)` helpers with a documented error-code taxonomy in the
module docstring, `sys.path.insert(0, ...)` bootstrapping at the top, and path
resolution exclusively through `services.ingestion.config` constants.

Older CLIs (`gmail_cli.py`, `calendar_cli.py`) predate this and use plain
human-readable text output with bare `print(..., file=sys.stderr); exit(1)`,
and recompute their own default paths instead of importing `config.py`'s
`VAULT_PATH`/`CALENDAR_*_PATH` constants.

**Follow the JSON/`_err`/`_out` convention for anything new** — it's the
majority pattern and the more machine-parseable one for the AI provider that
actually calls these tools.

**Exception: `browser_cli.py`** prints plain text on stdout — a one-line
header (`settled | navigated | tab`) plus everything page-derived (url, title,
downloads, blocked hosts, dialogs, body) inside an `UNTRUSTED PAGE CONTENT`
fence — because snapshots and diffs are read by the agent on every step and
JSON escaping roughly doubles their noise. Errors still follow the
convention: `{"error", "code"}` JSON on stderr (argparse usage errors
included), exit 1, taxonomy in the module docstring.

## The browser daemon

`bin/browser` is a thin client (`tools/browser/client.py`, no Playwright
import) that sends one JSON request per connection to a per-session daemon
(`tools/browser/daemon.py`) on `/tmp/synapse-browser/<session>/daemon.sock`.
The daemon owns a Playwright Firefox persistent context, so DOM, form state,
tabs, and cookies survive between CLI calls. Commands run one at a time;
`ping` / `status` / `stop` bypass the queue.

- **Refs:** snapshots come from `page.aria_snapshot(mode="ai")`. Playwright's
  refs are per-document, so the daemon translates them into session-unique
  display refs (`eN`, never reused across documents or tabs). Actions resolve
  display ref → Playwright ref → `aria-ref=`. An init script stamps each
  document with an ID (`window.__synapseDoc`); a ref from before a navigation
  returns `stale_ref` instead of hitting a different element. Known
  limitation: an iframe navigating inside an unchanged top document is not
  detected.
- **Settle:** after each action, wait for DOMContentLoaded after a navigation or a quiet page (no
  in-flight requests, no DOM mutations for 500 ms, at least 500 ms after the
  action), capped at 5 s; then return a diff (or a full snapshot after
  navigation).
- **Liveness:** decided by `flock` on `daemon.lock`, never by a PID file
  alone. Startup sweeps stale state (orphaned Firefox process group, stale
  socket, Firefox profile locks). One idempotent `shutdown()` serves `stop`,
  idle (10 min), max lifetime (60 min), memory guard (1.5 GB RSS), signals,
  and browser exit. A client waits up to 30s for a spawned daemon to report
  ready; if it gives up first, the daemon still finishes starting and serves
  the next command. All limits are `SYNAPSE_BROWSER_*` env vars
  (`tools/browser/protocol.py`). `browser gc` sweeps stale sessions but keeps
  each session dir's `daemon.lock`: deleting a held lock file could let two
  daemons start.
- **Security:** only `http`/`https`/`about:blank`. Unless the session was
  started with `--allow-private`, Firefox sends all its traffic through a
  daemon-local forward proxy (`tools/browser/netproxy.py`, 127.0.0.1,
  ephemeral port; loopback is proxied too). For every connection (each
  redirect hop, subresources, WebSockets, worker fetches) the proxy resolves
  the host, refuses it if any address is private (localhost, RFC 1918,
  link-local, CGNAT, `.local`; `tools/browser/urlpolicy.py`), and otherwise
  dials one of the checked addresses itself, so a later DNS answer cannot
  rebind the name to the LAN. A refused connection fails the load with a
  network error and the host is reported as blocked (`open` returns
  `policy_blocked`); an error while checking also refuses. WebRTC (which
  bypasses HTTP proxies) is disabled and service workers are blocked. With
  `--allow-private` there is no proxy.
- **Profiles:** `--profile <name>` → `~/.synapse-browser/profiles/<name>`
  (persistent logins; one session per profile). Without it, a temporary
  profile is deleted on shutdown. Screenshots/downloads are deleted on
  shutdown for every session.

## Tests

Tests live under `services/ingestion/tests/<module>/`, mirroring the source
tree one level up (`tests/channels/`, `tests/core/`, `tests/tools/`,
`tests/utils/`). `services/ingestion/providers/tests/` is a known exception —
provider tests live inside `providers/` itself instead of under the mirrored
`tests/` tree. `pytest.ini`'s `testpaths=services` + `python_files=test_*.py`
collects both locations regardless, but new tests should go under
`services/ingestion/tests/<module>/` — don't add a third convention.

```bash
python -m pytest services/ -v
```

There is no CI configured in this repo — running the suite before claiming
something works is on you.

## Known rough edges

Things worth knowing about before you touch the surrounding code, even though
none of them are on a roadmap to fix immediately:

- **Provider subprocess plumbing is triplicated.** `claude.py`, `gemini.py`,
  and `agy.py` each hand-roll their own env setup, `GLOBAL_PROVIDER_LOCK`
  acquisition, and subprocess error handling instead of sharing an
  implementation in `base.py`. Adding a parameter to the provider interface
  (e.g. `extra_env`) means editing all three by hand.
- **Quota/transient-error classification disagrees across four places** —
  `channels/telegram/listener.py`, `core/scheduler.py`,
  `providers/claude.py`, and `providers/gemini.py` each maintain their own
  keyword list for "is this error worth a fallback retry," and
  `scheduler.py`'s is narrower than the others — background/scheduled work
  gets weaker automatic-fallback coverage than interactive chat for the
  identical underlying failure.
- **`gmail_cli.py`/`calendar_cli.py`/`setup_google.py` each redefine their own
  OAuth `get_credentials()`** instead of sharing one implementation, despite
  `gmail_cli.py`'s own docstring saying the intent was one shared auth.
- **Agent and engine share an OS user and environment; secrets are reachable
  from the agent's shell.** Auto mode plus deny rules reduce but do not
  remove this.
- **`RateLimiter`'s constructor has a `rate_limiter or RateLimiter(...)`
  fallback** in both listeners — harmless today because `main.py` always
  supplies the shared instance, but a silent-second-instance trap if a future
  caller ever omits it.

This list will drift as fixes land — treat it as a pointer to what's worth
being careful around, not an exhaustive or current inventory.
