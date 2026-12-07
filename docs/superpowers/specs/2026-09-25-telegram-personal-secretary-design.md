# Telegram Personal Secretary — Design Spec

Date: 2026-09-25
Status: Approved
Target host: Ubuntu 22.04+ VPS, managed over SSH, run under systemd

---

## 1. Purpose

A private AI assistant that answers the user's Telegram direct messages automatically. The user's personal Telegram account runs as a userbot (MTProto via Pyrogram), reads incoming DMs, forwards their text to a Cloudflare Worker, and posts the Worker-generated reply back to the sender.

The Cloudflare Worker holds the LLM API key and acts as the only component that talks to the LLM. It also stores per-user conversation history in KV so the assistant remembers each DM thread.

## 2. Risk acknowledgement

Telegram's Terms of Service prohibit userbots. Operating one on a personal account carries a real risk of the account being restricted or banned. The human-like delays, cooldowns, and rate limits in this design reduce heuristic detection; they do not make the approach sanctioned or risk-free. The user has accepted this risk.

A zero-risk alternative exists (Telegram Bot API with a real bot account) but is out of scope for this project.

## 3. Decisions locked during brainstorming

| Decision | Choice | Rationale |
|---|---|---|
| LLM provider | Google Gemini | Reuses the provider pattern already proven in the user's `telegram-worker/` project. |
| Conversation memory | Cloudflare KV, per user, last 20 turns | Assistant remembers each DM thread. One KV binding, already familiar to the user. |
| Runtime | systemd unit with auto-restart | Survives crashes and reboots on the Ubuntu VPS. |
| Pyrogram build | `pyrofork` | Upstream Pyrogram has been unmaintained since 2023 and fails to connect to current Telegram DCs. pyrofork is a maintained fork with an identical `pyrogram` import name. |
| Persona | `SYSTEM_PROMPT` env var on the Worker | Editable without touching code or redeploying. |
| Module layout | `main.py` + `ai_client.py` + `state.py` + `config.py` | Four single-purpose units; the rate limiter and decision rules are testable without Telegram credentials. |

## 4. Architecture

Two deployable units communicating over one HTTP endpoint.

```
Telegram servers
      |  MTProto (pyrofork)
      v
[ VPS: python main.py ]  -- HTTPS + bearer -->  [ Cloudflare Worker ]
   Pyrogram handlers                                    |
   state.json (enabled, blacklist)                      +--> Google Gemini
   in-memory cooldowns                                  +--> KV (history)
```

The Python side never holds a Gemini key. The Worker never holds Telegram credentials.

### 4.1 Project layout

```
telegram-secretary/
├── main.py                 # Pyrogram wiring: filters, typing delay, admin commands
├── ai_client.py            # async HTTP to Worker, retries, error mapping
├── state.py                # enabled flag, blacklist, per-user cooldowns
├── config.py               # env parsing and validation
├── requirements.txt
├── .env.example
├── .gitignore
├── README.md               # Ubuntu deploy + SSH management guide
├── worker/
│   ├── src/worker.js       # bearer auth, KV rate limit, Gemini call, KV history
│   ├── wrangler.toml
│   ├── package.json
│   └── README.md           # Wrangler deploy steps
├── deploy/
│   ├── secretary.service
│   └── install.sh          # copies unit, installs the secrets file, enables service
└── tests/
    ├── test_state.py
    ├── test_decisions.py
    ├── test_ai_client.py
    └── test_ratelimit.py
```

Additional runtime artifacts, git-ignored, created on the VPS: `secretary.session` (Pyrogram MTProto session) and `state.json`.

### 4.2 Configuration surface

**Revised in the final review: the secrets file is `/etc/telegram-secretary.env`
at `root:root 0640`, not an app-directory `.env`.** The design originally put a
mode-600 `.env` inside `/opt/telegram-secretary`, owned by the `secretary` user
so the service could read it. That is a self-defeating layout, and the review
that caught it rejected it on the following grounds.

`ProtectSystem=strict` makes the whole filesystem read-only except the paths
named in `ReadWritePaths`, and the app directory is the unit's one writable
path. So a `.env` sitting in that directory is writable by the very process it
configures. A code-execution bug in message handling — the whole reason the
hardening exists — could rewrite `BEARER_TOKEN` and `API_HASH` and then read
them back out of its own environment. The file is only protected if the
attacker cannot write it, and a file the service itself owns and can write
protects nothing.

`/etc` is read-only under the same hardening, and systemd reads
`EnvironmentFile` as root before dropping to `User=secretary`. So the service
needs no read access at all: `root:root 0640` is sufficient, and the process
can neither read nor rewrite its own credentials. An app-directory `.env` is
still accepted by `config.py` for running the bot by hand, and is ignored
entirely under systemd. `.env.example` remains in the tree because the
installer seeds the real file from it.

| Variable | Required | Meaning |
|---|---|---|
| `API_ID` | yes | Telegram API ID from my.telegram.org |
| `API_HASH` | yes | Telegram API hash from my.telegram.org |
| `ADMIN_USER_ID` | yes | The user's own numeric Telegram ID; gates admin commands and is excluded from auto-reply |
| `WORKER_URL` | yes | Full URL of the deployed Worker, e.g. `https://telegram-secretary.<subdomain>.workers.dev/chat` |
| `BEARER_TOKEN` | yes | Shared secret between the Python client and the Worker; must match the Worker's `BEARER_TOKEN` secret |
| `MIN_TYPING_DELAY` | no | Seconds, default 3 |
| `MAX_TYPING_DELAY` | no | Seconds, default 7 |
| `COOLDOWN_SECONDS` | no | Per-user minimum seconds between automated replies, default 30 |
| `MAX_CONCURRENT` | no | Cap on simultaneous in-flight replies, default 5 |
| `SESSION_NAME` | no | Pyrogram session file basename, default `secretary` |

Cloudflare Worker secrets (`wrangler secret put`) and vars:

| Name | Kind | Meaning |
|---|---|---|
| `BEARER_TOKEN` | secret | Must equal the Python side's `BEARER_TOKEN` |
| `GEMINI_API_KEY` | secret | Google AI Studio key |
| `SYSTEM_PROMPT` | var | Assistant persona, multi-line, env-configurable |
| `GEMINI_MODELS` | var | Comma-separated fallback chain; defaults to the user's proven chain from `telegram-worker/` |
| `CHAT_HISTORY` | KV binding | Per-user conversation history |
| `RATE_LIMIT_PER_MINUTE` | var | Worker-side fixed-window cap, default 30 |

The Worker does no logging of message text. It logs model name, status, token counts, and errors only.

## 5. Component design

### 5.1 `config.py`

Reads `.env` via `python-dotenv`, validates every required variable is present and non-empty, coerces the numeric optionals to `int`, and exposes a frozen `Config` dataclass. Raises a single aggregated error naming every missing variable rather than failing on the first, so one run tells the operator everything that is wrong.

Validation also rejects a `MIN_TYPING_DELAY` greater than `MAX_TYPING_DELAY`, and a non-positive `MAX_CONCURRENT` or `COOLDOWN_SECONDS`, at startup rather than at first use.

### 5.2 `state.py`

Owns all mutable application state.

Persisted to `state.json`, written atomically (write temp file in the same directory, then `os.replace`) so a crash mid-write cannot corrupt the file:

```json
{ "enabled": true, "blacklist": [123456789, 987654321] }
```

In-memory only, deliberately not persisted: the per-user cooldown map. A restart clearing cooldowns is harmless, and persisting them adds a failure mode for no benefit.

`enabled` defaults to `true` on first run. `.secretary off` and `.blacklist add` therefore survive a restart or a `systemctl restart`.

API surface, all synchronous:

- `is_enabled() -> bool`
- `set_enabled(flag) -> None` (persists)
- `is_blacklisted(user_id) -> bool`
- `add_to_blacklist(user_id) -> bool` (returns False if already present)
- `remove_from_blacklist(user_id) -> bool` (returns False if absent)
- `blacklist_ids() -> list[int]`
- `allow_reply(user_id, now) -> bool` (cooldown check; **no side effects**)
- `record_reply(user_id, now) -> None` (writes the cooldown timestamp)
- `reserve_reply(user_id, now) -> bool` (**added in the final review**; atomic check-and-set, returns whether the slot was free)
- `release_reply(user_id) -> None` (**added in the final review**; discards an unspent reservation)
- `in_flight() -> int` (current in-flight reply count, for `.status`)

The cooldown was originally specified as a two-call design on purpose:
`allow_reply` answers "may I reply?" without side effects so the decision is
pure and testable, and `record_reply` commits the timestamp only once the reply
is actually about to be sent, so a message that fails downstream does not
silently burn the user's cooldown. That reasoning is sound and both methods
survive unchanged, but the two calls cannot be the whole mechanism, because
they straddle an `await` and the dispatcher runs handlers concurrently. See the
filter chain section for the full account; the short form is that the check
and the commit had to become one atomic operation, and the property the split
existed to protect had to be recovered by releasing an unspent claim.

`reserve_reply` performs the cooldown check and the write inside a single
critical section. `threading.Lock` is not reentrant, so the two halves cannot
be separate `with self._lock:` blocks — the second would deadlock — and
splitting them across two acquisitions is not a slower correct version, it is
the original defect. The reservation is taken at the moment of the decision,
which is necessarily *before* the reply exists, so on its own it would burn
the slot of a reply that then fails to be produced. `release_reply` removes the
entry and is called on every path where no reply was sent. Reserved and then
released is equivalent to the old never-recorded outcome; reserved and kept is
equivalent to the old record-on-success outcome. `allow_reply` stays pure, is
still the right tool for "may I?", and is what a predicate should call when it
is not also claiming.

The cooldown map is pruned of entries older than `cooldown_seconds` by an explicit `prune(now)` call, which `main.py` issues once at startup, so memory stays bounded by recent activity rather than growing with every user ever seen. Pruning is deliberately not folded into `allow_reply`: that method must stay side-effect free so it can be called as a pure check.

### 5.3 `ai_client.py`

Owns the network boundary. Nothing else in the codebase makes an HTTP request.

Uses `httpx.AsyncClient` — a blocking `requests.post` inside a Pyrogram handler coroutine would stall the shared asyncio event loop, so one slow Gemini call would freeze every other DM.

One module-level `AsyncClient` is created at startup and closed on shutdown, so connections are pooled and reused rather than re-established per message.

`class WorkerError(Exception)` carries an `kind` attribute, one of:

| kind | Cause | Caller behavior |
|---|---|---|
| `auth` | 401 from the Worker | Log loudly, do not reply to the user. This is a config problem, not the sender's fault. |
| `throttled` | 429 from the Worker's rate limiter | Log, do not reply |
| `upstream` | 5xx, or Gemini unavailable across the entire model chain | Retry twice with backoff, then send a short apology |
| `network` | Timeout, connection error | Same as `upstream` |

Retries use exponential backoff (1s, 2s) and apply only to `upstream` and `network`. `auth` is never retried; retrying a bad token just burns quota and delays the inevitable.

The method `async def ask(user_id: int, username: str | None, text: str) -> Reply` posts:

```json
{ "user_id": 123, "username": "moein", "text": "hello" }
```

and parses `{ "reply": "...", "model": "...", "tokens": 0 }`. A reply that is empty after stripping is treated as an error, not as a valid empty answer.

The Worker is the single source of truth for the assistant's behavior; the client does not retry with a different model or attempt a direct Gemini call as a fallback. A direct call would require a Gemini key on the VPS, defeating the proxy's purpose.

### 5.4 `main.py`

Pyrogram wiring only: client construction, filter chain, typing-indicator coroutine, admin command handler, lifecycle.

#### Handler architecture

Two registered handlers, and the split between them is load-bearing:

1. `admin_commands` — filtered to private chats whose text starts with a command prefix. Never calls `should_reply`, so an admin command still works while the secretary is off, and while the admin's own message would otherwise be rejected by rule 4.
2. `auto_reply` — the auto-reply pipeline, gated entirely by `should_reply`.

Registering them in that order means an admin command is consumed by the first handler and never reaches the AI path. The exclusivity is structural, not a check inside a handler.

#### Filter chain

A message is eligible for auto-reply only if all of the following hold. This is a predicate, `should_reply(message, state, now) -> Decision`, so the entire rule set is unit-testable with no Telegram session and no `API_ID`.

1. `message.chat.type == ChatType.PRIVATE` — rejects groups, supergroups, and channels
2. `message.from_user` exists — rejects channel posts and anonymous admins
3. `message.from_user.is_bot` is false — rejects bots
4. `message.from_user.id != config.admin_user_id` — the operator is never answered by the secretary. Without this, the operator's own questions would be answered by the assistant running inside the operator's own account. Commands are unaffected: they are handled by the first handler, which never calls this predicate.
5. `message.from_user.id not in state.blacklist` — dynamic blacklist
6. `message.text` is non-empty — media and stickers are ignored in this version
7. `message.outgoing` is false — guards against the client processing its own sends as inbound
8. `state.is_enabled()` — global on/off switch
9. `state.reserve_reply(user_id, now)` — per-user cooldown

`Decision` is a small frozen dataclass with `reply: bool` and `reason: str`, so the reason a message was skipped is available for logging without a second pass over the rules.

Each skipped message logs its reason at DEBUG level. Filter failures are the normal case, not errors.

**Revised in the final review: rule 9 is a reservation, not a check.** The rule
set was originally specified as a pure predicate, with rule 9 a side-effect-free
`state.allow_reply(user_id, now)` and `state.record_reply(user_id, now)` deferred
until after the Worker had answered. That arrangement is unsound here, and the
defect it allowed is the reason the spec is being revised rather than the code
being bent to match it.

Pyrogram dispatches inbound messages across several concurrent `HandlerTask`s,
so a second message from the same sender arriving while the first is still
awaiting the Worker is handled concurrently with it. Between the check and the
commit lies `await ai_client.ask(...)` — the longest step in the pipeline, and
exactly the window the cooldown exists to protect. Both messages pass the check,
both are dispatched, and the second is answered inside the 30-second window. The
cooldown is defeated for precisely the case it was written for.

Rule 9 is therefore `state.reserve_reply(user_id, now)`: one atomic test-and-set
that checks and writes inside a single critical section and reports whether the
slot was free. It is the only mutating rule, and it stays last so every cheaper
rule still runs first. `tests/test_reservation_race.py` is the regression test,
at the call site, because `state.py`'s own tests could not see a contract
observed from both sides of an `await`.

#### Reply pipeline

```
message arrives
  -> should_reply()            rules 1-8 pure; rule 9 reserves the cooldown slot
  -> try:                                              <-- the claim exists
  ->   await semaphore.acquire()   bound MAX_CONCURRENT in-flight replies
  ->     spawn: typing_indicator(chat_id, delay)       runs concurrently
  ->     spawn: ai_client.ask(...)                     runs concurrently
  ->     await the answer
  ->     cancel the typing indicator         the delay is an upper bound
  ->     await client.send_message(...)
  ->   return whether a reply was actually delivered
  -> finally: release the reservation unless one was delivered
```

**Revised in the final review: the protected region must open before the
semaphore acquire.** The first version put the `try`/`finally` that discharges
the reservation *inside* the `async with semaphore`, with the acquire outside
it. That is wrong, and review caught it.

`should_reply` reserves the slot, so the claim exists from the moment the
predicate returns. A task cancelled while still queued on the semaphore raises
at `await semaphore.acquire()`, which is the *longest* wait in the handler. If
the acquire sits outside the `try`, no `finally` runs and the user's slot stays
burned for the full 30 seconds with nothing sent. This is reachable whenever
`max_concurrent` is saturated — precisely when a queue exists — and at
shutdown, where `asyncio.run` cancels pending tasks and the queue is longest.

The region lives in `deliver_with_claim`, a module-level coroutine that owns the
claim from the reservation to its discharge. It is a named function rather than
an inline block in the handler for one reason: the tests import it, so they
drive the real call site. An earlier version kept it inline and had the tests
call a copy, guarded by a source-text assertion — and that guard was unsound,
because it checked token presence and not nesting, so restoring the defect
above left the suite green. `deliver` itself takes the `sender` as a parameter
and returns whether it delivered, rather than managing a claim it did not make.

`tests/test_reservation_race.py` covers the window by saturating a
`Semaphore(1)`, queueing a second delivery, and cancelling it while queued.

The LLM call and the typing delay run **concurrently, not sequentially**. This is the single most important latency decision in the design: if the delay ran first and Gemini took 4s, the user would sit through 7s of typing followed by 4s more before any reply. Running both together means the typing indicator is still up when a slow call finishes.

**Revised in the final review: the delay is an upper bound, not a minimum.** The
design originally had the pipeline await both, so a fast answer still waited out
the full 3–7 seconds before being sent. Review found that this is latency with
no benefit — the indicator is cosmetic, and the reason to look human is the
delay in the *slow* case, which concurrent execution already produces. The
shipped code cancels the typing task the moment the answer arrives, so a fast
Worker replies as soon as it answers and a slow one waits out the remainder.
`tests/test_typing.py::test_typing_stops_when_the_coroutine_is_cancelled` pins
the cancellation.

The typing indicator re-fires every ~4 seconds during the delay. Telegram's indicator expires on its own after about 5 seconds, so a single call would visibly lapse during a 7-second wait.

#### Typing indicator

```python
async def typing_indicator(chat_id: int, total_delay: float) -> None:
    deadline = time.monotonic() + total_delay
    while True:
        await client.send_chat_action(chat_id, ChatAction.TYPING)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(random.uniform(3.5, 4.5), remaining))
```

The delay itself is `random.uniform(MIN_TYPING_DELAY, MAX_TYPING_DELAY)`, drawn per reply. The refresh interval is jittered around 4 seconds rather than fixed, so the indicator cadence is not perfectly periodic.

#### Admin commands

Gated on `message.from_user.id == config.admin_user_id`; non-admin senders issuing these commands are ignored silently. Parsing happens in a single handler that dispatches on the command word.

| Command | Behavior |
|---|---|
| `.secretary on` | `set_enabled(True)`, confirm, persists |
| `.secretary off` | `set_enabled(False)`, confirm, persists |
| `.blacklist add <user_id>` | Validate the ID parses as an integer, add, confirm. Rejects the admin's own ID. |
| `.blacklist remove <user_id>` | Validate the ID parses as an integer, remove, confirm |
| `.blacklist list` | List current blacklisted IDs, or say the list is empty |
| `.status` | Uptime, enabled state, blacklist count, active typing-delay window, cooldown window, in-flight reply count, and the number of replies sent this run |

Unknown subcommands and malformed arguments get an inline usage line, not a stack trace and not silence.

Admin commands never pass through the AI path. The admin ID is excluded by filter rule 4, so this is guaranteed by construction rather than by a check inside the handler.

#### Lifecycle

- Client created with `workdir` set so the `.session` file lands beside `main.py`
- `.session` file is the MTProto authorization session; created on first run with an interactive phone/code prompt, then reusable. Deleting it forces re-authorization.
- Startup logs admin ID, enabled state, and blacklist count, so the operator can confirm configuration from `journalctl` alone
- There are no `idle` and `stop` handlers, and no `idle()`/`stop()` decorators anywhere in the project. **Revised in the final review:** the design originally called for handlers to hold the MTProto session open across long idle periods, but that was a description of intent dressed as a mechanism. The process is kept alive by awaiting `client.idle()` directly on the client returned by `Client.start()`, which is the documented way to block on a running session. The handlers would have added two things and subtracted one: an idle handler for a process that is already idle, a stop handler Pyrogram invokes on its own, and the ability to observe shutdown in a log line. The shipped `run()` is shorter and the lifecycle has one owner.
- Graceful shutdown closes the `httpx` client

#### FloodWait

Handled at two levels. A module-level decorator-free `try/except FloodWait` around the send path sleeps `e.value` seconds and retries once.

**Revised in the final review:** a `FloodWait` raised from the typing action was
originally specified as caught and swallowed, on the reasoning that the
indicator is cosmetic. That is wrong in a way that gets worse the longer the bot
runs. Swallowing it means the next refresh fires immediately into the same
`FloodWait`, so the loop spins — burning CPU and a round trip per iteration for
as long as Telegram keeps refusing. The shipped code waits `exc.value` seconds
and retries, which honours the rate limit the exception is reporting. This is
the one place in the codebase where obeying `FloodWait` is strictly better than
absorbing it, and it is also why the send path retries rather than swallowing:
the message is the point of the process, so it is worth waiting for.

No code path allows a `FloodWait` to escape to the top level and kill the process.

#### Logging

Standard `logging` to stdout, which systemd captures into the journal. Every log line is prefixed by the event name. Message text is never logged. The Telegram API hash is never logged.

## 6. Worker design

`worker/src/worker.js`, plain JavaScript modules format, no build step.

Request flow for `POST /chat`:

1. Method must be POST, else 405
2. Constant-time comparison of the `Authorization: Bearer <token>` header against `env.BEARER_TOKEN`, else 401. The comparison uses a length-safe check so a wrong-length token does not return early and leak length information through timing
3. Parse and validate the JSON body; `user_id`, `text` required, `text` length-capped, else 400
4. Fixed-window rate limit per `user_id` in KV, else 429. Window key is `rl:<user_id>:<floor(now/60)>`, which self-expires without cleanup
5. Load history from `hist:<user_id>`, parse defensively
6. Call Gemini `generateContent` with `systemInstruction` from `env.SYSTEM_PROMPT` and the history mapped into `contents`
7. On 429, 404, or 403 from Gemini, advance to the next model in the chain — this is the fallback behavior proven in the user's existing `telegram-worker/`
8. If every model fails, return 502 with a generic error body; the API key is never echoed in any error path
9. Append the user turn and assistant turn to history, trim to the last 20 turns, write back to KV
10. Return `{ reply, model, tokens }`

The history is a rolling window of raw turns, not a running summary. Summaries would need a second LLM call per exchange; a 20-turn window fits comfortably in Gemini's context and costs nothing extra.

**KV write serialization.** A single user can have several messages in flight at once — the 30-second cooldown permits a second message once the first reply is sent, and the client runs the LLM call and typing delay concurrently. Two concurrent requests for the same `user_id` would each read the same history, each append their own turn, and each write the result back, so the second write silently discards the first turn.

The Worker prevents this with an in-isolate `Map` of promises keyed by `user_id`, holding a promise chain per user. Each request appends its read-modify-write to that chain and awaits it. Requests for the same user serialize; requests for different users stay fully parallel, which is the case that actually matters for throughput. The map is pruned when a chain settles and has no queued work, so it cannot grow unbounded.

This is best-effort, not airtight. Cloudflare isolates request handling across machines, so two requests can land on different isolates and bypass the chain. That window is small — it requires the two requests to overlap within milliseconds of each other — and the failure mode is one lost turn of history, not a dropped reply or a corrupted state. Making it exact would require a Durable Object with storage-level consistency, which is more machinery than this project warrants. This is recorded here as a known limitation rather than left for someone to rediscover.

Every `catch` block returns a response rather than rethrowing, so a Worker exception surfaces as a 5xx the Python client can classify rather than an opaque platform error.

`worker/wrangler.toml` declares the KV namespace binding and the `CHAT_HISTORY` binding name. `package.json` pins `wrangler` as a dev dependency with `deploy` and `dev` scripts.

The Worker is deployable independently of the VPS. A Worker deploy never requires restarting the bot process, and a bot restart never requires a Worker deploy.

## 7. Admin commands, consolidated

The authoritative list lives in section 5.4. All are gated on `ADMIN_USER_ID`, all persist through `state.json`, and none traverse the AI path.

## 8. Error handling, consolidated

| Condition | Handling |
|---|---|
| Worker 401 | Log, no reply to sender. Config problem. |
| Worker 429 | Log, no reply. Worker-side rate limit. |
| Worker 5xx or timeout | Two retries at 1s and 2s, then a short apology to the sender |
| Empty reply after trimming | Treated as an error, same path as 5xx |
| All Gemini models unavailable | Worker returns 502; Python retries then apologizes |
| `FloodWait` on send | Sleep the requested duration, retry once |
| `FloodWait` on typing action | Wait `exc.value` seconds, then retry. **Revised:** originally specified as swallowed, which would have spun the refresh loop straight back into the same `FloodWait` |
| Malformed admin command | Inline usage reply |
| Missing or invalid env variable | Single aggregated startup error naming every problem |
| `state.json` corrupt | Log the error, fall back to defaults (`enabled: true`, empty blacklist) rather than refusing to start |
| Pyrogram session unauthorized | Prompt for phone number and login code, then continue |

The one case that fails loudly rather than degrading is a bad `BEARER_TOKEN` match between the two sides. That mismatch is a deployment error, and silently swallowing it would produce a bot that appears to run but never answers anyone.

## 9. systemd unit

`deploy/secretary.service`, installed to `/etc/systemd/system/secretary.service`.

Key directives:

- Dedicated unprivileged `secretary` system user and group; the bot never runs as root
- `WorkingDirectory=/opt/telegram-secretary`
- `EnvironmentFile=/etc/telegram-secretary.env`, `root:root 0640`, read by systemd as root before the process drops to `secretary`
- `ExecStart=/opt/telegram-secretary/.venv/bin/python /opt/telegram-secretary/main.py`
- `Restart=always` with `RestartSec=10` for crash and clean-exit recovery
- `Restart=on-failure` is deliberately not used: `always` covers the case where a bug causes a clean `sys.exit`, which is the failure mode most likely to strand a bot silently
- `NoNewPrivileges=true`
- `PrivateTmp=true`
- `ProtectSystem=strict` with `ReadWritePaths` for the app directory, so a code-execution bug in message handling cannot rewrite the service definition, the code, or the credentials. The `.env` is not in that path, which is the point
- `StandardOutput=journal`, `StandardError=journal`

**Revised in the final review.** `deploy/install.sh` originally set an
app-directory `.env` to mode 600 owned by the `secretary` user. The shipped
installer instead installs `/etc/telegram-secretary.env` as `root:root 0640`,
seeds it from `.env.example` only when absent so a re-run after `git pull`
cannot silently revert an operator's edits, and refuses to enable the unit on
that first run. Enabling arms the boot target even without `--now`, so a reboot
between the seeding run and the configuration run would start the service
against a blank file and burn the start limit on a host nobody is watching. The
unit is fully installed either way; the second run is what enables and starts
it. The installer finishes by probing the confinement it just wrote, through
`systemd-run`, and reports the result rather than assuming it.

The installer also takes the app directory `root:secretary` `u=rwX,g=rwX,o=`.
That ownership is what makes the single directory-wide `ReadWritePaths` grant
safe: the service can create and rewrite its own runtime artifacts wherever
Pyrogram and `State` put them, including under a `SESSION_NAME` the operator
never told the unit about, but it cannot modify `main.py` or anything under
`.venv`, so a code-execution bug cannot plant code that systemd executes on the
next restart.

## 10. Deployment and management

Full commands live in `README.md`. Summary of what it covers:

1. Ubuntu 22.04+ prerequisites: `git`, `python3.10`, `python3.10-venv`
2. Clone the repository to `/opt/telegram-secretary`
3. Create the virtualenv and install `requirements.txt`
4. Run `deploy/install.sh`. On its first run it installs the unit and seeds `/etc/telegram-secretary.env` from `.env.example`, then stops and tells you to fill it in
5. Fill in `/etc/telegram-secretary.env` (`sudo nano /etc/telegram-secretary.env`) and run `deploy/install.sh` again; the second run enables and starts the service
6. First run prompts for Telegram phone number and login code, creating `secretary.session`; after that, startup is non-interactive
7. SSH management: `journalctl -fu secretary` for live logs, `systemctl restart secretary`, and `git pull` plus `pip install -r requirements.txt` plus `systemctl restart secretary` as a single update one-liner
8. `nano` plus `systemctl restart secretary` for changing a setting, or `scp` for pushing a changed secrets file without redeploying code

## 11. Testing

All tests run with no Telegram credentials and no network. `pytest` and `pytest-asyncio` are dev dependencies, not runtime dependencies.

| File | Covers |
|---|---|
| `tests/test_state.py` | Atomic save/load round-trip, corrupt-file fallback, add/remove idempotence, cooldown expiry, prune of stale entries |
| `tests/test_decisions.py` | The full `should_reply` truth table: group rejected, channel rejected, bot rejected, admin rejected, blacklisted rejected, media rejected, outgoing rejected, disabled rejected, cooldown-exhausted rejected, plain DM accepted |
| `tests/test_ratelimit.py` | `allow_reply` has no side effects; `record_reply` commits; the two-call contract holds |
| `tests/test_reservation_race.py` | **Added in the final review.** The cooldown contract at the call site, driving the real `deliver_with_claim`: two concurrent deliveries for one sender produce exactly one reply; a failed Worker call or a failed send releases the slot; a successful one keeps it; a delivery cancelled while queued on the semaphore releases the slot; `reserve_reply` is one critical section. Falsifiable — split `reserve_reply` into two lock acquisitions and `test_reserve_reply_is_one_critical_section` goes red; move the acquire back outside the `try` in `deliver_with_claim` and both cancellation tests go red |
| `tests/test_ai_client.py` | Retry counts per error kind, no retry on 401, backoff ordering, empty-reply treated as error, all `WorkerError.kind` values produced correctly. Uses a mock transport, no real HTTP. |

`worker/smoke.py` is a separate manual tool, not part of the automated suite. It POSTs a sample payload to the deployed Worker and prints the reply, so Gemini and Worker configuration can be debugged without touching Telegram at all.

## 12. Out of scope for this version

Named explicitly so their absence is a decision, not an oversight:

- Media handling: photos, voice notes, stickers, and files are ignored
- Group chat support
- Streaming replies to Telegram
- Scheduled or proactive messages
- Multiple LLM providers with runtime selection
- Web dashboard or config UI
- Per-user conversation reset command
- Telegram session export or migration between hosts

## 13. Risks

| Risk | Mitigation |
|---|---|
| Account restriction from userbot use | Inherent to the approach and accepted. Randomized delays, cooldowns, and rate limits reduce heuristic detection only. |
| `BEARER_TOKEN` or `API_HASH` leak | Both in `/etc/telegram-secretary.env` at `root:root 0640`, outside the service's only writable path, so the process can neither read nor rewrite them. Never logged, never echoed in Worker errors. `*.env` and `*.session` are git-ignored. |
| Worker public and unlisted | An unguessable `workers.dev` subdomain plus mandatory bearer auth. Consider Cloudflare Access for additional hardening. |
| Runaway reply loops | Admin excluded from auto-reply, per-user 30s cooldown, and the outbound guard together prevent self-reply. |
| Gemini quota exhaustion | Model fallback chain in the Worker, mirroring the pattern proven in the user's existing `telegram-worker/`. |
| Bot answering strangers | This is a personal secretary by design. The blacklist plus the toggle exist for that case; there is no allowlist in this version. |
