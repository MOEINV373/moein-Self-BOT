# Deploying to Koyeb (free tier)

Koyeb's free tier gives you one web service with 512 MB RAM and 0.5 vCPU and
**no persistent disk**. That is the whole reason this deployment uses a
serialized Telegram session: a `.session` file written to the container is
destroyed on every redeploy, and the interactive login Pyrogram needs on first
run cannot happen where there is no terminal.

Everything below assumes you have already deployed the Cloudflare Worker and
have its `.../chat` URL and `BEARER_TOKEN` to hand.

---

## 0. Generate the session string, on your own machine

Not on Koyeb. This needs a terminal and a Telegram login code.

```bash
git clone https://github.com/MOEINV373/moein-Self-BOT.git
cd moein-Self-BOT
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python generate_session.py
```

It asks for `API_ID` and `API_HASH` (from <https://my.telegram.org>), then for
your phone number and the login code Telegram sends you. On success it prints a
long string between `====` lines.

**That string is your account.** Anyone holding it can sign in as you without
the login code. Treat it exactly like a password. Do not commit it, do not put
it in a shell history you paste to anyone, and regenerate it if it leaks.

The script deletes its local `.session` file on the way out, including if you
abandon it with Ctrl-C, so no second copy is left on the laptop.

---

## 1. Install the Koyeb CLI on Windows

Koyeb publishes no Windows installer. Two routes:

**Scoop (recommended).** Install [Scoop](https://scoop.sh) first if you have
not, then:

```bash
scoop bucket add koyeb https://github.com/koyeb/koyeb-cli
scoop install koyeb
```

**Manual.** Download `koyeb.exe` from the
[releases page](https://github.com/koyeb/koyeb-cli/releases) and put it
anywhere on your `PATH`.

Verify:

```bash
koyeb --version
```

**Docker**, if you already run Docker and would rather not install a binary:

```bash
docker pull koyeb/koyeb-cli:latest
```

Every command below then becomes `docker run --rm -it koyeb/koyeb-cli <command>`.
The rest of this document assumes the plain `koyeb` binary.

**A note on the command names below.** Koyeb's CLI groups commands under plural
resources — `apps init`, `secrets create`, `services logs` — and the deployment
flags are all `--git-`-prefixed. If a command here fails with "unknown command"
or "unknown flag", check `koyeb <group> <command> --help` before assuming this
document is wrong; the CLI has changed shape between versions.

## 2. Log in

```bash
koyeb login
```

This opens a browser for OAuth. The CLI stores a token under your user profile;
you are not typing an API key into a file.

## 3. Deploy

Koyeb builds from a Dockerfile. This repository does not ship one, so create it
at the repository root:

```dockerfile
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Pyrofork is the maintained Pyrogram fork; the import name is still `pyrogram`.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py state.py ai_client.py main.py ./

# state.json is written next to the app, in /app. The container is ephemeral,
# so it is lost on every redeploy -- which only costs you the toggle and the
# blacklist, both of which you re-apply with .secretary on / .blacklist add.
# There is deliberately no STATE_PATH variable here: the code does not read
# one, and documenting a knob that does nothing is worse than not having it.
CMD ["python", "main.py"]
```

Two deliberate omissions. There is no interactive login path, because there is
no terminal — hence the string session. And no `worker/` copy, because the
Worker is deployed separately and the bot only ever calls its URL.

Push that file, then create the app and its service in one step:

```bash
koyeb apps init my-telegram-secretary \
  --git https://github.com/MOEINV373/moein-Self-BOT.git \
  --git-branch worktree-feature+telegram-secretary \
  --git-docker-builder docker \
  --git-docker-dockerfile Dockerfile \
  --instance-type free \
  --regions fra \
  --port 8000
```

The subcommand is `apps init`, plural, not `app new`. The git flags are all
prefixed `--git-`, so the Dockerfile is `--git-docker-dockerfile`, the builder
is `--git-docker-builder`, and the region is `--regions` (plural, and
repeatable). Run `koyeb apps init --help` for the full list; there are around
sixty flags and this is the subset that matters here.

If your branch is not `main`, name it with `--git-branch`. The default is
`main`, so getting this wrong deploys a different tree.

## 4. Set the environment variables

Koyeb encrypts these at rest and injects them at runtime. The subcommand is
`secrets create`, plural, and it takes **one** `-v/--value` per call:

```bash
koyeb secrets create API_ID -v 1234567
koyeb secrets create API_HASH -v your_api_hash
koyeb secrets create ADMIN_USER_ID -v 123456789
koyeb secrets create WORKER_URL -v https://telegram-secretary.YOUR_SUBDOMAIN.workers.dev/chat
koyeb secrets create BEARER_TOKEN -v your_shared_secret
```

For the session string, use `--value-from-stdin` so the credential does not
land in your shell history:

```bash
koyeb secrets create TELEGRAM_STRING_SESSION --value-from-stdin
```

Paste the string, then send EOF — on Windows, `Ctrl+Z` then Enter; in Git Bash
or WSL, `Ctrl+D`.

There is no `--from-file` flag on this subcommand; the per-secret
`-v` / `--value-from-stdin` pair is the whole interface.

The variables are created in the organization, not attached to the app. The
service picks them up on its next deployment.

## 5. Watch it start

```bash
koyeb services logs my-telegram-secretary/service --follow
```

The service name is whatever `apps init` created, visible under
`koyeb services list`. Logs live under `services`, not a top-level `logs`
command, and the subcommand is plural.

A healthy start prints the admin id, the enabled state, the cooldown, and then
`secretary started` followed by `using the in-memory session from
TELEGRAM_STRING_SESSION`.

If configuration is wrong, the process logs one aggregated error naming every
bad variable and exits. Koyeb restarts it, so you will see that error
repeated; read the **first** occurrence.

## 6. Redeploy after setting the secrets

Secrets are read at deploy time, so the service needs a new deployment to see
them:

```bash
koyeb services redeploy my-telegram-secretary/service
```

You do not need a public domain. The bot is an outbound Telegram client, not a
web server; the `--port 8000` above only gives the platform's health check
something to probe. Nothing about the bot's behaviour depends on it being
reachable from the internet.

---

## What the free tier does not give you

**A free web service sleeps.** After roughly an hour of no inbound HTTP, Koyeb
puts it to sleep, and the next request wakes it. For this bot that means the
Telegram connection drops while it sleeps and is re-established on wake. The
process recovers on its own, but a DM arriving during a cold start may be missed
or answered late, and the typing indicator will not appear instantly.

This matters more than it sounds: a personal secretary that is asleep for part
of each hour is not a reliable one. If you want it always listening, the free
tier cannot do that, and you need a paid instance or a small VPS.

**The container is disposable.** Every deploy, and every instance restart, gives
a clean filesystem. The session string survives because it is an environment
variable; `state.json` does not. If you blacklist someone, that is lost on the
next deploy. Not a data-loss risk, but a surprise worth knowing.

**Check the sleep behaviour before relying on this.** Koyeb's free-tier
sleep policy is a platform setting that has changed, and the current terms are
what actually apply. Read the free-tier documentation for the current numbers
rather than trusting the figure above.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ConfigError` naming several variables | An environment variable is missing or blank | `koyeb secrets list` and compare against the six above |
| `struct.error` on start | The session string is malformed, usually truncated on paste | Re-run `generate_session.py`; paste the whole string with no trailing spaces |
| Logs repeat the same error, container restarts | Configuration, same as above | Read the first occurrence; Koyeb restarts on a non-zero exit |
| No replies, no errors | The Worker is unreachable or rejecting the token | From your machine: `python worker/smoke.py <your WORKER_URL>` — if that fails, the Worker is the problem, not Telegram |
| Replies but it ignores your commands | `ADMIN_USER_ID` is wrong | It must be your numeric id, not a @username. Ask @userinfobot |
| Session invalidated | You ran the generator twice, or logged in elsewhere | Generate a new one and update the secret |
| Nothing appears in the logs at all | The service is asleep or failed to build | `koyeb services list`, then `koyeb deployments list -a my-telegram-secretary` |
