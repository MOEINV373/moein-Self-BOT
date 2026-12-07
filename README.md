# Telegram Personal Secretary

A private AI assistant for your Telegram direct messages. Your personal
account runs as a userbot, reads incoming DMs, forwards the text to a Cloudflare
Worker, and posts the Worker's reply back to the sender.

The LLM key lives only in the Worker. The VPS holds Telegram credentials and the
shared secret, and nothing else.

> **Telegram's Terms of Service prohibit userbots.** Operating one on a personal
> account carries a real risk of the account being restricted or banned. The
> randomized typing delays, per-user cooldowns, and rate limits below reduce
> heuristic detection; they do not make the approach sanctioned or risk-free. If
> the account is restricted, **there is no technical fix** — no delay setting, no
> cooldown, and no retry policy in this repository can undo it. Use a real bot
> account through the Bot API if that trade-off is not acceptable for you.

---

## Read this before you deploy: what has and has not been tested

This repository was built and reviewed on Windows. **No Linux host was
available at any point.** Several facts below are design intent, not observed
behaviour. Know which is which before your first deployment.

| Fact | Status |
|---|---|
| The Python test suite (125 tests) | **Passes.** No Telegram credentials, no network. |
| `worker/src/worker.js` parses (`node --check`) | **Passes.** |
| `deploy/install.sh` shell syntax (`bash -n`) | **Passes.** |
| `deploy/install.sh` branch logic | Exercised against command stubs on Windows. |
| The systemd unit has been parsed by systemd | **Never run.** `systemd-analyze verify` has not been executed even once. Run it yourself — see [Step 6](#step-6-verify-the-unit-before-you-trust-it). |
| The confinement probes against a real mount namespace | **Never run.** Only the first real `systemd-run` on your VPS proves `ProtectSystem=strict` actually denies the write. |
| The first-run interactive Telegram login | **Never run.** This is the most likely place a first deployment stalls. See [Step 9](#step-9-first-run-authorize-telegram-read-this-one). |
| `MemoryDenyWriteExecute=true` against the real pyrofork C extensions | **Untested.** Watch the first journal review — see [Known unverified items](#known-unverified-items). |
| The service starting end to end under `systemctl` | **Unobserved.** The first `systemctl start` on your VPS is the real test. |

---

## Architecture

```
Telegram DM  ->  Pyrogram (main.py)  ->  Cloudflare Worker  ->  Gemini
                   |                        |
                   |                        +-- KV: per-user history
                   +-- state.json: enabled flag, blacklist
                   +-- in-memory: per-user cooldowns
```

The bot process makes exactly one kind of network request: a `POST` to the
Worker. It never talks to Gemini and never holds the Gemini key.

| File | Role |
|---|---|
| `main.py` | Pyrogram handlers, the decision predicate, typing indicator, lifecycle |
| `ai_client.py` | The only place that makes a network request. Talks to the Worker. |
| `state.py` | Enabled flag, blacklist, cooldowns, atomic persistence |
| `config.py` | Loads and validates configuration from the environment, then a `.env` |
| `worker/` | The Cloudflare Worker gateway — see [`worker/README.md`](worker/README.md) |
| `deploy/` | The systemd unit and the installer |
| `tests/` | Unit tests. No Telegram credentials, no network. |

### Where things live on the VPS

| Path | Owner / mode | What it is |
|---|---|---|
| `/opt/telegram-secretary` | `root:secretary`, `u=rwX,g=rwX,o=` | The checkout. The unit's **only** writable path. |
| `/etc/telegram-secretary.env` | `root:root`, `0640` | **The service's configuration.** Read by systemd before the process starts. |
| `/etc/systemd/system/secretary.service` | `root:root`, `0644` | The installed unit. |
| `/opt/telegram-secretary/state.json` | `secretary` | Enabled flag and blacklist. |
| `/opt/telegram-secretary/secretary.session` | `secretary` | The Pyrogram session (a SQLite database). |

The app directory is root-owned and group-writable by the service user. That
combination is deliberate: the service can create and rewrite its own runtime
artifacts, but it cannot modify `main.py` or anything under `.venv`, so a
code-execution bug cannot plant code that systemd runs on the next restart.

**`/opt/telegram-secretary/.env` is not the service's configuration.** It may
exist as a local convenience for running the bot by hand on a developer machine;
the service never reads it. See
[Step 7](#step-7-configuration-and-the-right-file-to-edit).

---

# Part 1 — Deploy the Worker

Do this first. There is no point deploying the bot before the Worker answers.

Full detail in [`worker/README.md`](worker/README.md). In short, from the
repository root, with Node 18+ and a Cloudflare account:

```bash
cd worker
npm install
npx wrangler login
npx wrangler kv namespace create CHAT_HISTORY
# paste the printed id into wrangler.toml, replacing REPLACE_WITH_YOUR_KV_NAMESPACE_ID
npx wrangler secret put GEMINI_API_KEY   # from Google AI Studio
npx wrangler secret put BEARER_TOKEN     # openssl rand -hex 32
npm run deploy
```

Wrangler prints a URL like `https://telegram-secretary.<subdomain>.workers.dev`.
Your `WORKER_URL` is that URL **plus `/chat`**.

If `secret put` refuses to run because the Worker has never been deployed, run
`npm run deploy` once first, then set the two secrets.

Keep the `BEARER_TOKEN` value. It goes in the bot's configuration too, and the
two must be byte-for-byte identical.

Verify the Worker before touching Telegram:

```bash
# On your own machine, from the repository root, with a local .env holding BEARER_TOKEN:
.venv/bin/python worker/smoke.py https://telegram-secretary.<subdomain>.workers.dev/chat
```

`smoke.py` reads `BEARER_TOKEN` from the environment or from the repository
`.env` one level up; `--token` overrides both. A reply from Gemini printed to
stdout means the Worker is good.

Two cheap HTTP checks that need no Python:

```bash
curl -s https://telegram-secretary.<subdomain>.workers.dev/health
# {"ok":true,"hasKey":true}

curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  https://telegram-secretary.<subdomain>.workers.dev/chat -d '{}'
# 401
```

`/health` reports whether a key is configured, never its value.

---

# Part 2 — Deploy the bot on Ubuntu

Target: **Ubuntu 22.04 or newer, Python 3.10 or newer.** Any VPS works; a 512 MB
instance is plenty.

## Step 1 — Connect

```bash
ssh root@your-server-ip
```

Work as a normal user afterwards rather than root; only the install steps need
sudo.

## Step 2 — Install prerequisites

Ubuntu 22.04 ships Python 3.10. Install the generic package names so the same
line works on 22.04, 24.04, and later:

```bash
sudo apt update
sudo apt install -y git python3 python3-venv ca-certificates
python3 --version      # must be 3.10 or newer
```

## Step 3 — Clone

Substitute your own repository URL for `<your-repo-url>` — the HTTPS clone URL
of your fork or remote, ending in `.git` if that is what your host prints.

```bash
sudo mkdir -p /opt
sudo chown "$USER":"$USER" /opt
git clone <your-repo-url> /opt/telegram-secretary
cd /opt/telegram-secretary
```

## Step 4 — Virtualenv and dependencies

`install.sh` refuses to run without a venv, so this step comes first.

```bash
cd /opt/telegram-secretary
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

Do not copy `/opt/telegram-secretary/.env` from anywhere. The installer seeds the
real configuration file for you in the next step.

## Step 5 — Install, run 1 of 2 (seeds the config and stops)

> **The installer is a two-run flow, and this is normal.**
>
> **Run 1** seeds `/etc/telegram-secretary.env` from `.env.example`, prints the
> `nano` command, enables nothing, starts nothing, and exits 0. **It has not
> failed. There is nothing to fix.** Until you come back for run 2, the service
> is not enabled, so a reboot in the gap will not start it.
>
> **Run 2**, after you have filled the file in, enables and starts the service and
> runs the confinement probes.

```bash
cd /opt/telegram-secretary
sudo bash deploy/install.sh
```

Run 1 ends with something like:

```
Created /etc/telegram-secretary.env from the example. Fill it in before the service can start:
  sudo nano /etc/telegram-secretary.env

Then re-run this installer. It enables and starts the service.

The service is NOT enabled yet, so a reboot before then will not start it.
```

The installer also creates the unprivileged `secretary` system user, installs the
unit, and fixes ownership and permissions on the checkout. It is idempotent: a
later run reuses the user, overwrites the unit, and leaves your configuration
file's **contents** alone.

## Step 6: verify the unit before you trust it

The unit has never been parsed by systemd. Do this now, while the service is
not yet enabled — it is a one-line check and it costs nothing:

```bash
sudo systemd-analyze verify /etc/systemd/system/secretary.service
```

A clean result is **no output at all and exit status 0**. Anything the tool
prints that names `secretary.service` — a syntax error, "Unknown key", a missing
`=` — is a real problem: fix it in `deploy/secretary.service` in your checkout,
commit, and re-run the installer, which copies the unit back.

Warnings about *other* units on the host are not about this deployment and can be
ignored.

If `systemd-analyze` reports that the `ExecStart` executable is missing, the
virtualenv is not where the unit expects it — re-run Step 4.

## Step 7: configuration, and the right file to edit

> **The service reads `/etc/telegram-secretary.env`. It does not read
> `/opt/telegram-secretary/.env`.**
>
> systemd loads that file into the process environment *before* the bot starts,
> and the process is the `secretary` user, which cannot read a `root:root 0640`
> file. The file also sits under `ProtectSystem=strict`, so the process cannot
> write it. Put your values there and nowhere else.

```bash
sudo nano /etc/telegram-secretary.env
```

Fill in the five required keys:

| Key | What it is |
|---|---|
| `API_ID` | From <https://my.telegram.org> — the **App ID** number. |
| `API_HASH` | From the same page — the 32-character **App hash**. Treat it like a password. |
| `ADMIN_USER_ID` | Your own numeric Telegram user ID. A number, not a `@username`. Get it from [@userinfobot](https://t.me/userinfobot). |
| `WORKER_URL` | The full Worker URL **including** the `/chat` path, e.g. `https://telegram-secretary.subdomain.workers.dev/chat`. No trailing slash. |
| `BEARER_TOKEN` | Must be byte-for-byte identical to the Worker's `BEARER_TOKEN` secret. |

Optional keys, all present in the seeded file with their defaults:

| Key | Default | Meaning |
|---|---|---|
| `MIN_TYPING_DELAY` | `3` | Lower bound of the typing-indicator delay, in seconds. |
| `MAX_TYPING_DELAY` | `7` | Upper bound. Must not be below `MIN_TYPING_DELAY`. |
| `COOLDOWN_SECONDS` | `30` | Minimum seconds between automated replies to the same person. |
| `MAX_CONCURRENT` | `5` | Maximum simultaneous in-flight replies. |
| `SESSION_NAME` | `secretary` | Pyrogram session file basename, without the extension. |

**Editing this file does nothing until you restart the service.** systemd reads
`EnvironmentFile=` once, at process start. Always pair an edit with
`sudo systemctl restart secretary`.

## Step 8 — Install, run 2 of 2 (enables, starts, probes)

```bash
cd /opt/telegram-secretary
sudo bash deploy/install.sh
```

This run enables the service for boot, starts it, and prints the result of the
confinement probes.

### Read the probe output

The installer asks the kernel two questions by running two throwaway services
under the same restrictions the real one uses: can the service create a file in
`/opt/telegram-secretary`, and can it write `/etc/telegram-secretary.env`? Three
outcomes are possible, and only two of them are good news.

| Output | What it means | What to do |
|---|---|---|
| `ok: ... is read-only to the service, as intended.` | The confinement held. | Nothing. |
| `FAILED: the service CAN write ...` | The secrets file is **not** protected. | **Rotate your `API_HASH`, your `BEARER_TOKEN`, and the Gemini key before running this on a real account.** The installer prints the same warning. |
| `INCONCLUSIVE: ...` | The probe could not run, or ran and produced no evidence. | **This is not a pass.** Read the `systemd-run` exit code and stderr the installer printed — usually the host cannot create a transient unit, or a policy blocks it — and re-run the installer once that is fixed. |

The two probes have never been executed against a real mount namespace. Stubs
on the build host exercised the installer's branching, which is not the same
thing. The first real `systemd-run` on your VPS is what actually proves
`ProtectSystem=strict` denies the write.

If both probes are clean, the last thing printed is:

```
Installed and started. Follow the logs with:
  journalctl -fu secretary
```

## Step 9: first run, authorize Telegram (read this one)

**This is the most likely place a first deployment stalls, and it has never
been run against a real unit.**

Pyrogram needs your phone number and your Telegram login code — once, ever. It
asks for them on **standard input** (`pyrogram/client.py:435,476,493`, via
`ainput`). A systemd service has no terminal and no stdin, and the unit offers
no mitigation. Do not wait for a prompt in the journal: there will not be one
you can answer.

**What the failure actually looks like.** This was measured directly against
pyrofork 2.3.69, calling `ainput` with stdin at end-of-file:

```
$ .venv/bin/python -c "... await ainput('Enter phone number or bot token: ')" < /dev/null
Enter phone number or bot token: EOFError: EOF when reading a line
```

`ainput` runs the built-in `input()` in a thread executor
(`pyrogram/utils.py:48-52`), and a null stdin raises `EOFError` immediately
rather than blocking. So the expected symptom is a **fast crash loop**, not a
silent hang: the process prints the prompt into the journal, dies at once, and
`Restart=always` restarts it 10 s later, twenty times, until the start limit
stops it. Look for `EOFError: EOF when reading a line` in
`sudo journalctl -u secretary`.

Two caveats, so you recognise a host that behaves differently:

- If stdin is *not* at end-of-file on your host — a stray pipe left attached,
  or a tty somehow handed through — the same code will **block instead of
  raising**, and the service will sit there reporting `active (running)` while
  doing nothing. Both outcomes come from the same root cause; treat either as
  "the login has not happened".
- **A crash loop still leaves a `secretary.session` file behind.** Pyrogram
  opens and creates the session database *before* prompting — `start()` calls
  `connect()`, which calls `load_session()`, which creates the file
  (`pyrogram/methods/utilities/start.py:59` → `methods/auth/connect.py:42` →
  `client.py:816` → `storage/file_storage.py:73-82`) — and only then prompts.
  So the file existing does **not** mean you are logged in. Do not use its
  presence as a success check. The real discriminator is the **absence** of
  the prompt in the journal: pyrogram prints nothing on a successful login, so
  there is no success line to look for. See step 6.

**So create the session file by hand, once, before relying on the service:**

1. Stop the service, so nothing else touches the session file:

   ```bash
   sudo systemctl stop secretary
   ```

2. Run the bot once by hand, under the unit's own confinement, as the same
   user and group, with the same configuration. `--pipe` gives you the real
   terminal the prompt needs:

   ```bash
   sudo systemd-run --wait --pipe --quiet \
     --property=User=secretary \
     --property=Group=secretary \
     --property=WorkingDirectory=/opt/telegram-secretary \
     --property=EnvironmentFile=/etc/telegram-secretary.env \
     --property=ProtectSystem=strict \
     --property=ProtectHome=true \
     --property=ReadWritePaths=/opt/telegram-secretary \
     /opt/telegram-secretary/.venv/bin/python /opt/telegram-secretary/main.py
   ```

   `Group=secretary` and `ProtectHome=true` are both in the real unit
   (`deploy/secretary.service:23,63`) and both are reproduced here. Omitting
   them would run the login under weaker conditions than the service, and a
   `Group=` mismatch would make the session file's ownership differ from what
   the service later sees.

3. Answer the prompts on your terminal: the phone number in international
   format, then the login code. The code usually arrives by Telegram message
   rather than SMS. If your account has two-factor authentication, Pyrogram
   asks for the 2FA password next.

4. Once it stops asking for a code, the login is complete — pyrogram prints
   nothing on success, and the process goes idle. There is no success line to
   wait for; do not use the `secretary started` line as one, because
   `main.py:479-480` logs it *before* connecting, so it appears on every run
   whether or not a login happened. Stop it with `pkill` — the route that does
   not depend on signal semantics you have not verified here:

   ```bash
   sudo pkill -f '/opt/telegram-secretary/main.py'
   ```

   `Ctrl-C` will very likely also work, but whether `SIGINT` reaches the
   process through `--pipe` and a transient unit has not been tested, so treat
   `pkill` as the reliable one.

   If the transient unit is still listed afterwards, find it by what is
   actually there rather than guessing its name — the name is assigned per host
   and per invocation, and is often something like `run-r1234.service`:

   ```bash
   sudo systemctl list-units 'run*.service'
   # then, using the name it printed:
   sudo systemctl stop <name-from-the-list>
   ```

   Nothing downstream reads that unit, so a lingering one is harmless; the
   `pkill` above is what matters.

5. Confirm the session file exists, and belongs to the service user **and
   group**:

   ```bash
   ls -l /opt/telegram-secretary/secretary.session
   ```

   It should read `secretary secretary`. If the group is wrong — say `root` —
   because the run somehow used root's primary group, fix the ownership rather
   than discarding the session you just created:

   ```bash
   sudo chown secretary:secretary /opt/telegram-secretary/secretary.session
   ```

   Only re-run the login from scratch if the *file* is bad, not the ownership.
   Remember it may be a leftover from an earlier crash loop, so do not treat
   this file's existence as proof of a login. The check that matters is in
   step 6.

6. Start the service for real:

   ```bash
   sudo systemctl start secretary
   sudo journalctl -fu secretary
   ```

   **This is the real check.** The service is logged in when the journal shows
   **no `Enter phone number` prompt and no `EOFError`** — and nothing else,
   because there is no success line to wait for. `secretary started` will
   appear in both the working and the broken case, so it proves nothing on its
   own. If you see either the prompt or an `EOFError`, the login has not
   happened: go back to step 2.

The session file is a SQLite database with a `-journal` sibling that appears
while it is being written. **Do not delete `secretary.session`** unless you are
prepared to repeat this whole step.

---

# Part 3 — Day-to-day operation

## Follow the logs

```bash
sudo journalctl -fu secretary              # live, follow
sudo journalctl -u secretary -n 200        # last 200 lines
sudo journalctl -u secretary --since "1 hour ago"
sudo journalctl -u secretary -p err        # errors only
```

`journalctl -f` needs sudo to read the system journal on a stock Ubuntu image.

On a config error the process exits, `Restart=always` restarts it 10 s later, and
so on up to 20 times in 60 s. **Read the first occurrence in the journal, not the
tenth.** When the start limit is hit systemd stops trying and the journal ends
with `start request repeated too quickly`, which is the rate limiter, not the
cause.

## Restart, start, stop, disable

```bash
sudo systemctl restart secretary
sudo systemctl status secretary
sudo systemctl stop secretary
sudo systemctl start secretary
sudo systemctl disable --now secretary   # stop, and do not start on boot
```

A restart clears the in-memory cooldown counters. The enabled flag and the
blacklist live in `state.json` and survive restarts.

## Update the code

One command, run from anywhere:

```bash
ssh your-server 'cd /opt/telegram-secretary && sudo git pull && sudo .venv/bin/pip install -r requirements.txt -q && sudo systemctl restart secretary'
```

**Why `sudo` is required here:** the installer sets the checkout to
`root:secretary` with no access for anyone else, so an unprivileged `git pull`
or `pip install` in `/opt/telegram-secretary` fails with "permission denied".
This is the intended state, not a misconfiguration. Running `git` as root in a
root-owned directory is also what Git's ownership check expects, so it will not
complain about "dubious ownership".

The systemd unit is **not** reinstalled by an update. If
`deploy/secretary.service` changed in the pull, re-run the installer — it is the
only supported way to apply a unit change, and it also re-asserts ownership:

```bash
ssh your-server 'cd /opt/telegram-secretary && sudo bash deploy/install.sh'
```

Re-running the installer never overwrites the *contents* of
`/etc/telegram-secretary.env`. It re-asserts the owner and mode only. It also
re-enables and restarts the service and re-runs the confinement probes.

## Change the configuration

**Always restart afterwards.** systemd reads the file at process start, not
periodically.

### Edit in place on the server

```bash
sudo nano /etc/telegram-secretary.env
sudo systemctl restart secretary
```

### Copy a file from your machine (the safe remote route)

Keep a local copy of the values — in your own checkout's `.env`, which is
git-ignored — and push it with `install`, which sets the owner and the mode at
the destination in a single step. The file is never world-readable at
`/etc/telegram-secretary.env`, not even briefly:

```bash
# On your own machine
chmod 600 .env
scp .env your-server:/tmp/secretary.env
ssh your-server 'sudo install -m 640 -o root -g root /tmp/secretary.env /etc/telegram-secretary.env && rm -f /tmp/secretary.env && sudo systemctl restart secretary'
```

`scp` carries the local file's mode, so the `chmod 600` above means the staging
copy in `/tmp` is never world-readable either. The `install -m 640 -o root -g
root` step is what puts the file in place with the ownership and mode the unit
expects, in one operation rather than a copy-then-chmod.

### Smoke-test the Worker from the server, without putting the token in your shell history

```bash
cd /opt/telegram-secretary
sudo bash -c 'set -a; . /etc/telegram-secretary.env; set +a; exec .venv/bin/python worker/smoke.py "$WORKER_URL"'
```

This reads the real configuration file, exports it, and sends one test message.
It assumes the plain, unquoted values the seeded file holds — which is what
`WORKER_URL` and `BEARER_TOKEN` always are.

---

# Part 4 — Using it

## Admin commands

These work only from your own account, in a private chat — your Saved Messages
chat works, a group does not. They keep working while auto-reply is off.

| Command | Effect |
|---|---|
| `.secretary on` | Enable auto-reply. Persists across restarts. |
| `.secretary off` | Disable auto-reply. Persists across restarts. |
| `.blacklist add <user_id>` | Stop replying to that user. Persists. |
| `.blacklist remove <user_id>` | Start replying to them again. |
| `.blacklist list` | Show the current blacklist. |
| `.status` | Toggle state, uptime, typing-delay range, cooldown, concurrency cap, in-flight count, blacklisted count, replies sent this run. |

Notes that save time:

- `<user_id>` is a number. `.blacklist add @someone` is refused.
- Blacklisting your own admin account is refused.
- If a write to `state.json` fails, the confirmation says
  `(NOT SAVED -- in effect until restart only; fix the disk, then re-apply)`.
  That is the honest answer: the change is live in memory and will vanish on the
  next restart.
- `Replies sent this run` and the cooldown counters reset on every restart.

## How the auto-reply behaves

- **Private DMs only.** Groups, supergroups, and channels are ignored.
- Messages from bots, messages with no text, and messages with no identifiable
  sender (channel posts, anonymous admins) are ignored.
- Your own messages never get an auto-reply, so the secretary cannot answer
  itself into a loop.
- Blacklisted senders and senders who are on cooldown get nothing.
- Each person gets at most one reply per `COOLDOWN_SECONDS` (30 s by default).
  The counter is in memory, so a restart resets it. The slot is claimed when
  the message is accepted, not after the Worker answers, so two messages from
  the same person arriving seconds apart cannot both be answered — and it is
  given back if no reply was actually delivered, so a Worker or network
  failure costs the sender nothing.
- Before the reply, a typing indicator runs for a random 3 to 7 seconds
  (`MIN_TYPING_DELAY`–`MAX_TYPING_DELAY`), refreshed every 3.5 to 4.5 s so it
  does not visibly lapse. **The moment the Worker's answer arrives the indicator
  is cancelled and the reply goes out** (`main.py:279`). So a fast Worker
  replies as soon as it answers, and a slow one waits out the full 3–7 s and
  then replies. The delay is an upper bound on how long the sender waits, not a
  minimum.
- At most `MAX_CONCURRENT` (5) replies are in flight at once. Further senders
  wait for a slot.
- `FloodWait` from Telegram is absorbed wherever it can appear — during the
  typing action and during the send. The process waits and retries rather than
  dying.
- The Worker's own failures are normalised. A `401` or `429` is logged and
  **silently not answered** — those are deployment problems, not the sender's
  fault. Any other Worker or network failure is retried twice with
  a 1 s, then 2 s, backoff — three attempts in all; if it still fails, the sender gets
  "Sorry, I couldn't get an answer just now. Try again in a moment."
- The sender's message and the Worker's reply are sent to the Worker so it can
  keep the last 20 turns of history per user in KV. It is not a one-shot
  relay. The Worker never sees your Telegram credentials and the bot never sees
  the Gemini key.

---

# Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Installer stops after "Created …/telegram-secretary.env" | **This is run 1. It is supposed to stop.** | `sudo nano /etc/telegram-secretary.env`, fill it in, then re-run the installer. |
| Service will not start | Configuration missing or invalid | `sudo journalctl -u secretary -n 50` — the error lists *every* bad variable at once |
| `start request repeated too quickly` | The start limit (20 starts in 60 s) was hit. A symptom, not a cause. | Fix the error the journal shows **first**, then `sudo systemctl reset-failed secretary && sudo systemctl start secretary` |
| `EOFError: EOF when reading a line` in the journal, repeating every 10 s | The service has no stdin, so Pyrogram's login prompt raises immediately instead of waiting. **The login has not happened.** | [Step 9](#step-9-first-run-authorize-telegram-read-this-one) |
| Service says `active (running)`, no replies, and the journal shows no prompt | stdin was not at end-of-file, so the same code blocked instead of raising. Same root cause. | [Step 9](#step-9-first-run-authorize-telegram-read-this-one) |
| A prompt appears in the journal and repeats | It is printed, not readable — stdout is the journal, and nothing can answer stdin | [Step 9](#step-9-first-run-authorize-telegram-read-this-one) |
| No replies at all | Auto-reply is off | `.secretary on` |
| No replies, auto-reply is on | Worker URL or bearer token mismatch | `sudo bash -c 'set -a; . /etc/telegram-secretary.env; set +a; .venv/bin/python worker/smoke.py "$WORKER_URL"'` from `/opt/telegram-secretary` |
| `worker auth error, not replying to <id>` in the logs | `BEARER_TOKEN` differs between the file and the Worker secret | Set both again; they must match byte for byte |
| `worker throttled` in the logs | The Worker's own per-user rate limit (`RATE_LIMIT_PER_MINUTE`, 30/min by default) | Wait, or raise `COOLDOWN_SECONDS` in `/etc/telegram-secretary.env` and restart |
| Repeated `FloodWait` warnings | Too many replies too fast for Telegram | Raise `COOLDOWN_SECONDS` and restart |
| `worker upstream error: HTTP 3xx` | `WORKER_URL` has a trailing slash. Cloudflare redirects `/chat/` to `/chat` and the client does not follow redirects, so the redirect is reported as a failure. | Remove the trailing slash so the URL ends exactly in `/chat` |
| `worker upstream error: HTTP 404` | `WORKER_URL` is missing the `/chat` path | Use the full URL including `/chat` |
| Replies are wrong or off-persona | `SYSTEM_PROMPT` in the Worker | Edit `worker/wrangler.toml`, then `cd worker && npm run deploy` |
| History is not remembered | The KV namespace id is still the placeholder | `npx wrangler kv namespace create CHAT_HISTORY`, paste the real id, redeploy |
| `(NOT SAVED …)` after a `.secretary` or `.blacklist` command | `state.json` could not be written | Read the log line just above; then re-apply the command after fixing it |
| `could not persist state: [Errno 30] Read-only file system` | The unit's `ReadWritePaths` grant is not doing what you think; `ProtectSystem=strict` made the app directory read-only and the grant did not re-open it | Re-apply the unit by re-running the installer. Confirm the shipped `ReadWritePaths=/opt/telegram-secretary` line is intact first |
| `could not persist state: [Errno 28] No space left on device` | The disk is full. A different errno from the row above — do not go looking for a permissions problem | `df -h /opt/telegram-secretary`, then free space or grow the volume |
| The installer printed `FAILED:` for the confinement probe | The secrets file is writable by the service | Rotate `API_HASH`, `BEARER_TOKEN`, and the Gemini key before continuing |
| The installer printed `INCONCLUSIVE:` | The probe could not run; it proved nothing | Read the printed `systemd-run` exit code and stderr, fix the host, re-run the installer |
| Process dies instantly with an obscure error, right after start | `MemoryDenyWriteExecute=true` against a native extension | See [Known unverified items](#known-unverified-items) before weakening anything |
| `systemd-analyze verify` printed something about `secretary.service` | The unit has never been parsed by systemd until you ran it | Fix the reported line in `deploy/secretary.service`, commit, re-run the installer |
| `Permission denied` from `git pull` or `pip` in `/opt/telegram-secretary` | The checkout is `root:secretary` and root-owned; that is intended | Prefix the command with `sudo` |
| `git pull` reports "dubious ownership" | The checkout's owner changed under a non-root git | Run git as `sudo`; the directory is root-owned after install |
| Account restricted, warned, or banned | Userbot use. The inherent risk. | **There is no technical fix.** See the warning at the top of this file. |

## Known unverified items

Three hardening decisions were made without a Linux host. Each is a *prime
suspect*, not a proven fault. Read the journal before changing any of them.

1. **`MemoryDenyWriteExecute=true`** is untested against the real pyrofork C
   extensions. CPython does not JIT, and the dependency tree is pure Python plus
   prebuilt C extensions, so it should be fine — "should be" is not "verified."
   **In the first journal review, watch for the process dying immediately with an
   obscure error.** If that is what you see, check this before anything else. The
   diagnostic move, once, is a drop-in override rather than editing the unit:

   ```bash
   sudo systemctl edit secretary
   # [Service]
   # MemoryDenyWriteExecute=false
   sudo systemctl restart secretary
   ```

   Drop that override if the service runs fine without it.

2. **The confinement probes** have only been exercised through stubs, which
   cannot create a mount namespace. The installer's `ok` output on your first
   real run is the first evidence the control works.

3. **The interactive first-run login** has never been executed under systemd.
   [Step 9](#step-9-first-run-authorize-telegram-read-this-one) sidesteps it
   rather than fixing it. The unit has no mitigation for it built in; if you
   would rather the service handle its own first login, that is a unit change,
   not a README change.

## Running the tests

From the repository root:

```bash
pip install -r requirements-dev.txt
pytest -v
```

125 tests. No Telegram credentials, no network access, no `API_ID`. On Windows,
run them with `.venv/Scripts/python.exe -m pytest` rather than activating the
virtualenv.

To check the Worker source parses:

```bash
node --check worker/src/worker.js
```

## Logs and secrets

The bot logs event names, user IDs, delays, in-flight counts, and error
classifications. It does **not** log message text, the reply text, your API hash,
or the bearer token. The Worker logs the model name, the token count, and a
status — never the message, the reply, or the key. `journalctl` output is
therefore safe to paste into an issue.

One caveat if you extend the code: `Config` is a plain frozen dataclass with no
redacted `__repr__`, so any `log.debug("%s", cfg)` or f-string you add will
print `api_hash` and `bearer_token` in full. The `AIClient` does override
`__repr__` for exactly this reason.

## License

MIT — see [LICENSE](LICENSE).

Note that the license covers this source code only. Operating a userbot on your
own Telegram account is subject to Telegram's Terms of Service, which prohibit
it; see the warning at the top of this file.
