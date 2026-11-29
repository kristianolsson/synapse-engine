# QNAP Setup Guide

One-time setup to run synapse on a QNAP NAS (or any Linux host with Docker).
Tested on a QNAP TS-264 with Container Station; adjust as needed for other
models. Follow steps in order.

## Prerequisites

- Container Station installed (provides Docker)
- SSH enabled: QTS → Control Panel → Telnet/SSH → port 22
- A real data volume for persistent storage — this guide uses
  `<YOUR_VOLUME>` as a placeholder; substitute your NAS's actual volume
  name throughout
- Steps 5-10 below authenticate things QNAP itself can't (it's headless).
  What each needs varies:
  - **Step 5** (Claude): just a browser somewhere to open an OAuth URL —
    runs on QNAP itself over SSH, no separate machine needed.
  - **Step 6** (Gemini/Antigravity): a machine where those CLIs are already
    installed and authenticated (`~/.gemini` populated) — no
    `synapse-engine` checkout needed.
  - **Step 7** (E\*TRADE): runs on the QNAP itself, inside the container —
    no separate machine or checkout needed.
  - **Steps 8-10** (Amazon Fresh, browser profiles, SmartThings, Google
    Calendar/Gmail): a machine that's completed README.md's
    [Setup](README.md#setup) section —
    dependencies installed (`python3 -m venv venv && source
    venv/bin/activate && pip install -r requirements.txt`) and `.env`
    filled in — this guide doesn't recreate that first-time setup, it
    assumes it's already done and just copies the results (`.env`, and if
    you use Calendar/Gmail, `credentials.json`/`token.json`/
    `calendars.json`) onto QNAP. Steps 8 and 8b additionally need Playwright's
    Firefox there: `playwright install --with-deps firefox`.

## 0. Choose your host directory and export it

Pick an absolute path on your data volume to hold everything (vault,
engine checkout, credentials). This guide refers to it as `$SYNAPSE_HOST_DIR`.

```bash
export SYNAPSE_HOST_DIR=/share/<YOUR_VOLUME>/synapse
mkdir -p "$SYNAPSE_HOST_DIR"
```

(This `export` only lasts for your current SSH session — re-run it each
time you reconnect, or add it to your shell profile.)

## 1. Create synapse user

QTS → Control Panel → Users → Create User:
- Username: `synapse`, no admin privileges

SSH in and note the uid:
```bash
id synapse
# Expected: uid=1002(synapse)
```

If uid differs from 1002, update `Dockerfile`: `RUN useradd -m -u 1002 synapse`

## 2. Create folder structure

```bash
mkdir -p "$SYNAPSE_HOST_DIR"/credentials/claude \
  "$SYNAPSE_HOST_DIR"/credentials/gemini \
  "$SYNAPSE_HOST_DIR"/credentials/etrade \
  "$SYNAPSE_HOST_DIR"/credentials/amazon \
  "$SYNAPSE_HOST_DIR"/credentials/browser/profiles \
  "$SYNAPSE_HOST_DIR"/ssh \
  "$SYNAPSE_HOST_DIR"/data

# Bind-mount sources for E*TRADE: create them now, or Docker makes them
# root-owned directories on first start.
mkdir -p "$SYNAPSE_HOST_DIR"/credentials/etrade/.etrade_chrome_profile
chmod 700 "$SYNAPSE_HOST_DIR"/credentials/etrade/.etrade_chrome_profile
[ -e "$SYNAPSE_HOST_DIR"/credentials/etrade/.etrade_tokens ] || {
  echo '{}' > "$SYNAPSE_HOST_DIR"/credentials/etrade/.etrade_tokens
  chmod 600 "$SYNAPSE_HOST_DIR"/credentials/etrade/.etrade_tokens
}
```

## 3. Generate SSH key for GitHub

```bash
ssh-keygen -t ed25519 -C "synapse@qnap" \
  -f "$SYNAPSE_HOST_DIR"/ssh/id_ed25519 -N ""
cat "$SYNAPSE_HOST_DIR"/ssh/id_ed25519.pub
```

Add the public key to github.com → Settings → SSH and GPG keys, **twice**:
- Title: `synapse-qnap`, Type: **Authentication Key**
- Title: `synapse-qnap-signing`, Type: **Signing Key**

Set ownership:
```bash
chown synapse "$SYNAPSE_HOST_DIR"/ssh/id_ed25519 \
  "$SYNAPSE_HOST_DIR"/ssh/id_ed25519.pub
chmod 600 "$SYNAPSE_HOST_DIR"/ssh/id_ed25519
```

## 4. Clone synapse-engine

Replace `YOUR_GITHUB_USERNAME` below with the account that owns
`synapse-engine`. (The vault isn't cloned here — `./synapse.sh setup` in step
10 below prompts for it instead: clone the public
[synapse-vault](https://github.com/kristianolsson/synapse-vault) template
and detach it into your own independent local repo, or give it the git URL
of your own existing vault repo and it clones that instead, as-is. Unlike
`synapse-engine` here, which needs the manual `docker run` below since the
script doesn't exist on disk yet, the vault clone runs through `./synapse.sh`
itself once it does.)

```bash
docker run --rm --entrypoint sh \
  -v "$SYNAPSE_HOST_DIR:$SYNAPSE_HOST_DIR" \
  -v "$SYNAPSE_HOST_DIR/ssh/id_ed25519:/root/.ssh/id_ed25519" \
  alpine/git \
  -c "chmod 600 /root/.ssh/id_ed25519 && \
      GIT_SSH_COMMAND='ssh -o StrictHostKeyChecking=no' \
      git clone git@github.com:YOUR_GITHUB_USERNAME/synapse-engine.git $SYNAPSE_HOST_DIR/synapse-engine"
```

Set ownership:
```bash
chown -R synapse "$SYNAPSE_HOST_DIR"/synapse-engine
```

Create the compose-local `.env` (drives `docker-compose.yml` variable
substitution — separate from the runtime `.env` in step 10):
```bash
cp "$SYNAPSE_HOST_DIR"/synapse-engine/.env.compose.example "$SYNAPSE_HOST_DIR"/synapse-engine/.env
sed -i "s|SYNAPSE_HOST_DIR=.*|SYNAPSE_HOST_DIR=$SYNAPSE_HOST_DIR|" "$SYNAPSE_HOST_DIR"/synapse-engine/.env
```

## 5. Set up Claude credentials

```bash
docker build -f "$SYNAPSE_HOST_DIR"/synapse-engine/Dockerfile \
  -t claude-auth-temp "$SYNAPSE_HOST_DIR"/synapse-engine
docker run -it --name claude-login-temp --entrypoint bash claude-auth-temp
```

Inside the container: run `claude`, then `/login`. Complete OAuth in a browser on any device. Exit, then:

```bash
docker cp claude-login-temp:/home/synapse/.claude/. \
  "$SYNAPSE_HOST_DIR"/credentials/claude/
docker rm claude-login-temp && docker rmi claude-auth-temp
```

This one-off bootstrap is only needed before the main `synapse` container exists. Once it's running, use `/update-claude-auth` in Telegram to re-auth (see [Token refresh](#token-refresh)) — no SSH or temp container required, since the running container already bind-mounts `~/.claude` to this same credentials directory.

## 6. Set up Gemini and Antigravity (agy) credentials

Gemini CLI and Antigravity CLI (agy) both store configuration and authentication data under `~/.gemini`.

On a machine where you already use these CLIs and can authenticate (e.g. a browser to complete OAuth):
```bash
# Transfer Gemini OAuth credentials
scp ~/.gemini/oauth_creds.json ~/.gemini/google_accounts.json ~/.gemini/settings.json \
  admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/credentials/gemini/

# (Optional) Seed Antigravity CLI configuration and project cache
scp -r ~/.gemini/antigravity-cli \
  admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/credentials/gemini/
```

## 7. Set up E*TRADE credentials (Optional)

If you use the `etrade` or `options-bot` CLI tools, E\*TRADE must trust the container's Chrome profile as a device, so unattended logins skip SMS. Do this once, on the QNAP, after the container is running (Chrome profiles can't be copied from a Mac — Chrome there encrypts cookies with a Keychain key):

```bash
# Attended login: E*TRADE texts you a code; type it at the prompt. The CLI
# answers "Yes, save this device", writes the API tokens, and the Chrome
# profile at credentials/etrade/.etrade_chrome_profile is now trusted.
docker exec -it $(docker ps -q --filter label=com.docker.compose.service=synapse) \
  /app/synapse-engine/bin/etrade --headed balance
```

If unattended logins later start asking for SMS again (E\*TRADE forgot the device), the PIN-auth fallback covers you until you re-run the command above.

## 8. Set up Amazon Fresh credentials (Optional)

If you use the `amazon-fresh` CLI tool, authenticate first on a machine with a headed browser — Amazon's 2FA and device-trust checks require one. The saved Firefox profile is then recognized as a "trusted device" in the headless Docker container.

On that machine (same [Prerequisites](#prerequisites) as step 7):
```bash
# 1. Log into Amazon Fresh headed (browser opens automatically)
cd ~/Documents/code/synapse-engine
python3 -m services.ingestion.tools.amazon_fresh_cli auth

# 2. Bootstrap selectors from the live pages (also headed)
python3 -m services.ingestion.tools.amazon_fresh_cli heal

# 3. Transfer the browser session profile to QNAP
scp -r ~/.amazon-fresh-session admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/credentials/amazon/

# 4. Also transfer the updated selectors.json
scp ~/Documents/code/synapse-engine/services/ingestion/tools/amazon_fresh/selectors.json \
  admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/synapse-engine/services/ingestion/tools/amazon_fresh/
```

On QNAP:
```bash
# scp runs as admin, so we must re-chown selectors.json so the container can
# update it (this one's inside the synapse-engine checkout, not
# credentials/ — ./synapse.sh setup doesn't touch it)
chown synapse "$SYNAPSE_HOST_DIR"/synapse-engine/services/ingestion/tools/amazon_fresh/selectors.json
```

### 8b. `browser` CLI login profiles (Optional)

The `browser` CLI works without any setup. Only sites that need a login
(and whose bot checks need a "trusted device") need a saved profile. Create
it headed on a machine with the checkout + venv, log in by hand, then stop
the session so the profile is flushed to disk. The headed session is still
subject to the daemon's idle (10 min, `SYNAPSE_BROWSER_IDLE_S`) and 60 min
lifetime limits, so finish the login within them. Use the same Playwright
version as the container (compare `venv/bin/pip show playwright` locally with
`/app/venv/bin/pip show playwright` inside the container), since a profile
written by a newer Firefox may be refused or reset by an older one:

```bash
cd ~/Documents/code/synapse-engine
bin/browser --session setup start --profile <name> --headed
bin/browser --session setup open https://<site>/login   # log in in the window that opened
bin/browser --session setup stop

ssh admin@<QNAP_IP> mkdir -p "$SYNAPSE_HOST_DIR"/credentials/browser/profiles
scp -r ~/.synapse-browser/profiles/<name> \
  admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/credentials/browser/profiles/
```

On QNAP, re-run `./synapse.sh setup` (or `chown -R synapse "$SYNAPSE_HOST_DIR"/credentials/browser`) so the container can write to it.

## 9. Set up SmartThings credentials (Optional)

If you use the `smartthings` CLI, register an OAuth-In SmartApp first via
the separate `smartthings` npm CLI (`smartthings apps:create`, or your CLI
version's equivalent — see README's
[SmartThings API Setup](README.md#setup) walkthrough for the full steps)
with `r:devices:*`/`x:devices:*` scopes and redirect URI
`https://httpbin.org/get`, then fill `SMARTTHINGS_CLIENT_ID`/
`SMARTTHINGS_CLIENT_SECRET` into `.env` (see `.env.example`). This part is
unavoidable and doesn't need the service running anywhere.

For the actual token, two ways to get it onto QNAP — pick one:

- **Now, locally:** on a machine with a browser and the `synapse-engine`
  checkout + venv from [Prerequisites](#prerequisites):
  ```bash
  cd ~/Documents/code/synapse-engine
  python3 -m services.ingestion.tools.smartthings_cli auth
  ```
  `smartthings auth` opens the browser to complete SmartThings' OAuth flow,
  then prompts you to paste back the authorization code shown on httpbin's
  response page (SmartThings requires an HTTPS redirect URI and rejects
  `http://localhost` with 403, so there's no local callback server to
  capture it automatically — same manual-code-paste shape as the
  E\*TRADE auth flow). This writes `smartthings_token.json` to the
  checkout root — transferred to QNAP alongside `.env` in step 10 (same
  pattern as Google's `token.json`; unlike E\*TRADE/Amazon Fresh there's no
  separate browser profile to carry, so it doesn't get its own
  `credentials/` subdirectory).
- **Or later, via Telegram:** skip this step entirely — just make sure
  `.env` (with the client id/secret above) is copied to QNAP in step 10.
  Once the service is running (step 11), send `/update-smartthings-auth`
  to the bot in Telegram; it replies with the same authorization URL, and
  writes the token directly on QNAP once you reply with the code — no
  local Python checkout needed for this integration at all.

Reauthorizing later (the refresh token lapses only after 30+ days idle)
always works via `/update-smartthings-auth` in Telegram either way (see
[Token refresh](#token-refresh)).

## 10. Set up .env and config files

On the machine where your `synapse-engine` checkout and its `.env` live
(see [Prerequisites](#prerequisites)):
```bash
scp ~/Documents/code/synapse-engine/.env admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/.env
scp ~/Documents/code/synapse-engine/calendars.json \
    ~/Documents/code/synapse-engine/credentials.json \
    ~/Documents/code/synapse-engine/token.json \
    ~/Documents/code/synapse-engine/smartthings_token.json \
    admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/synapse-engine/
```

> **Note:** `token.json` covers both Google Calendar and Gmail (single shared OAuth token).
> If you have just added Gmail to an existing setup, delete the old `token.json` first and
> re-run `python -m services.ingestion.tools.setup_google` locally to get a token with
> both scopes before copying it to QNAP.

> **Note:** omit `smartthings_token.json` from the scp command above if you
> don't use the `smartthings` CLI — it only exists after step 9.

> **Note:** this is the *runtime* `.env` (mounted into the container at
> boot), separate from the compose-local `.env` created in step 4.
> Docker reads it only when the container is created, so after editing it
> later run `docker compose up -d --force-recreate` from
> `$SYNAPSE_HOST_DIR/synapse-engine` — `/update` and `./synapse.sh restart`
> reuse the old environment.

On QNAP:
```bash
chown -R synapse "$SYNAPSE_HOST_DIR"/synapse-engine
```
`./synapse.sh setup` in step 11 sets `VAULT_PATH`, `AGY_CMD`,
`SESSION_STORAGE_PATH`, `REMINDERS_JSON_PATH`, and
`SYNAPSE_CHROME_NO_SANDBOX=1` (Chrome can't create its sandbox inside the
container) on `$SYNAPSE_HOST_DIR/.env` to their fixed container values,
overwriting whatever the copied `.env` had for them. It also removes any
`CLAUDE_CMD` line, so the container auto-detects its Claude CLI (the copy
`/update-cli` installs, else the image's global install) — a copied Mac path
would otherwise break it, and a pinned path would make `/update-cli` a no-op.

## 11. Set up the vault and start

```bash
cd "$SYNAPSE_HOST_DIR"/synapse-engine
./synapse.sh setup
```

This also creates `credentials/`/`data/` and sets the runtime `.env`
defaults described in steps 6-10. If `$SYNAPSE_HOST_DIR/vault` doesn't exist
yet, it prompts for one (see step 4); if `TZ` or `GIT_USER_NAME`/
`GIT_USER_EMAIL` aren't set in the compose-local `.env` yet, it prompts for
those too (the latter is required — `docker compose build` fails without
it). Either way, it then builds the image and starts the containers
(`docker compose build && docker compose up -d`).

(Needs the runtime `.env` from step 10 to already exist at
`$SYNAPSE_HOST_DIR/.env` — it exits with an error telling you so if it's
missing.)

```bash
./synapse.sh logs
```

## Update workflow

**Code changes** (most updates) — send `/update` via Telegram. Synapse pulls the latest code and restarts automatically.

**Dockerfile or requirements.txt changes** — SSH into QNAP and run:
```bash
cd "$SYNAPSE_HOST_DIR"/synapse-engine
./synapse.sh update
```
This pulls the latest code and rebuilds only if `Dockerfile`/
`requirements.txt` changed *since the last build* — not just since this
particular pull. That distinction matters because `/update` via Telegram
runs its own independent pull against the same checkout and can advance it
before this ever runs; comparing only against this pull's own before-sha
used to let a needed rebuild get silently skipped in that case. If nothing
has changed since the last build at all, it prints "Already up to date and
already built" and leaves the service running as-is.

## Logs

```bash
# Follow live logs (SSH into QNAP first)
cd "$SYNAPSE_HOST_DIR"/synapse-engine
docker compose logs -f

# Last 100 lines without following
docker compose logs --tail=100
```
(`./synapse.sh logs` is equivalent to the follow command above.)

## Token refresh

**Claude:** Send `/update-claude-auth` to the bot in Telegram. It replies with an OAuth URL; open it, sign in, and reply with the code it gives you — the bot finishes the login and writes credentials straight to `$SYNAPSE_HOST_DIR/credentials/claude/` (no SSH needed). Falls back to re-running step 5 manually if the bot itself is down or unreachable. When the login expires, Synapse sends a Telegram alert with a "🔑 Re-auth Claude" button that starts this same flow, and emails each scheduled task it had to drop.

**Gemini:** Re-auth locally, re-run scp from step 6, then send `/update` via
Telegram — it restarts the bot even when there's no new code to pull, so it
works here too and needs no SSH. (`./synapse.sh restart` over SSH does the
same thing if the bot itself is unreachable.)

**Google (Calendar + Gmail):** Re-auth locally, then copy the fresh token to
QNAP and send `/update` via Telegram to restart:
```bash
# Locally — delete old token to force re-auth
rm ~/Documents/code/synapse-engine/token.json
python -m services.ingestion.tools.setup_google

# Copy fresh token to QNAP
scp ~/Documents/code/synapse-engine/token.json \
    admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/synapse-engine/
```
Then send `/update` via Telegram (or SSH in and run `./synapse.sh restart`
if the bot itself is unreachable).

**SmartThings:** Refreshes silently on its own under normal (at-least-
monthly) usage — no action needed. Only required if the CLI fails loud
with `SmartThings auth expired` (refresh_token lapsed from 30+ days of
inactivity). Send `/update-smartthings-auth` to the bot in Telegram; it
replies with an authorization URL — open it, sign in, and reply with the
code SmartThings shows you on the `https://httpbin.org/get` redirect page.
The bot exchanges that code and writes `smartthings_token.json` straight
into its own container, no SSH/scp needed. Falls back to re-running step 9
manually and copying the token over (below) if the bot itself is down or
unreachable:
```bash
# Locally — re-run auth (opens a browser, then prompts for the pasted code)
cd ~/Documents/code/synapse-engine
python3 -m services.ingestion.tools.smartthings_cli auth

# Copy fresh token to QNAP
scp ~/Documents/code/synapse-engine/smartthings_token.json \
    admin@<QNAP_IP>:$SYNAPSE_HOST_DIR/synapse-engine/
```
Then send `/update` via Telegram (or SSH in and run `./synapse.sh restart`
if the bot itself is unreachable).
