# Worker deploy

The only component that talks to the LLM. It holds `GEMINI_API_KEY`, applies a
per-user rate limit, keeps the last 20 turns of conversation per user in KV, and
answers `POST /chat` with `{reply, model, tokens}`. It holds no Telegram
credentials.

Prerequisites: Node 18+, a Cloudflare account, and a Google AI Studio API key.

There is no `package.json` at the repository root, so run every command below
from inside `worker/`:

```bash
cd worker
npm install
npx wrangler login
```

## 1. Create the KV namespace

```bash
npx wrangler kv namespace create CHAT_HISTORY
```

The output includes an `id`. **Paste that real id into `wrangler.toml`, in place
of `REPLACE_WITH_YOUR_KV_NAMESPACE_ID`.** The placeholder ships deliberately:
the task that wrote this repo has no Cloudflare account, so the namespace
cannot exist yet. Deploying without replacing it fails, and that failure is
the intended reminder. Nothing in this repository ever guesses a namespace id.

## 2. Set the secrets

```bash
npx wrangler secret put GEMINI_API_KEY   # paste the Google AI Studio key
npx wrangler secret put BEARER_TOKEN     # must equal the bot's .env value
```

If `secret put` refuses to run because the Worker has never been deployed, run
`npm run deploy` once first (it will deploy without secrets, so `/health` will
report `hasKey: false`), then come back and set the two secrets.

Generate the token with:

```bash
openssl rand -hex 32
```

`BEARER_TOKEN` is the only thing standing between a public `workers.dev` URL
and your Gemini quota. A 32-byte hex string is 64 characters of entropy. It
must be byte-for-byte identical to `BEARER_TOKEN` in the bot's `.env` on the
VPS; the bot sends it on every request and the Worker rejects a mismatch with
401.

Secrets are never written into `wrangler.toml` and never logged. The Worker
logs the model name, the token count, and a status only - never the message,
the reply, or the key.

## 3. Deploy

```bash
npm run deploy
```

Wrangler prints the deployed URL, something like
`https://telegram-secretary.<subdomain>.workers.dev`. Put the full
`https://.../chat` URL into `WORKER_URL` in the bot's `.env`.

## 4. Verify

```bash
python worker/smoke.py https://telegram-secretary.<subdomain>.workers.dev/chat
```

That is the invocation from the repository root, where the venv and `httpx`
live; from inside `worker/` it is `python smoke.py <url>`. Expected: a reply
from Gemini, printed to stdout. If this fails, the Worker or the Gemini key is
wrong and there is no point debugging the Telegram side yet. `smoke.py` reads
`BEARER_TOKEN` from the environment or from the repository `.env` one level up,
and takes `--token` if you prefer to pass it directly.

`--user-id` selects which user's KV history the test message is appended to. It
defaults to `1`. Give each test a different id to avoid contaminating a real
conversation, and to tell whose history a problem belongs to.

`GET /health` returns `{"ok":true,"hasKey":true}` and is safe to curl.

## Response contract

`ai_client.py` on the bot side maps these statuses. There is deliberately no
200-with-an-error-body convention: a 2xx carrying an error would be read as an
empty reply and retried, for three attempts in all.

| Status | Meaning | Bot reaction |
| --- | --- | --- |
| 200 | `{reply, model, tokens}` | used |
| 400 | malformed body, missing `user_id`, empty or oversized `text` | retried as upstream |
| 401 | bearer token missing or wrong | never retried, reported to the admin |
| 404 | path is not `/chat` | retried as upstream |
| 405 | `/chat` was not a POST | retried as upstream |
| 429 | the Worker's own per-user rate limit | never retried, reported to the admin |
| 500 | Worker misconfigured (no API key) or an internal fault | retried as upstream |
| 502 | every model in the chain failed | retried as upstream |

`tokens` is always a plain JSON integer. A missing or non-integer usage count
from Gemini is sent as `0`, because `ai_client` refuses a string or float count
rather than coercing it.

## Model fallback

`GEMINI_MODELS` in `wrangler.toml` is a comma-separated chain. The Worker tries
each model in turn and advances to the next on a 429 (quota exhausted), 404
(retired model), 403 (disabled), any other non-2xx, a transport failure, a
malformed body, or an empty response. A quota-exhausted model therefore never
fails the user, and the model that actually answered is reported back in
`model` and in the log line.

The chain is a plain var, so it is editable without redeploying:

```bash
npx wrangler deploy --var GEMINI_MODELS:gemini-flash-lite-latest,gemini-flash-latest
```

## Configuration

Everything in `[vars]` is a plain-text Worker variable, editable without a code
change:

- `SYSTEM_PROMPT` - the persona. Keep it short.
- `GEMINI_MODELS` - the fallback chain, described above.
- `RATE_LIMIT_PER_MINUTE` - fixed-window cap per user, applied before any LLM
  call. Defaults to `30`.

The rate limiter is a courtesy cap, not a security control, and it is best
effort: KV is eventually consistent, so two requests arriving together can both
read the same count and the cap can overshoot by a few. The same applies to
history. A read-modify-write of one user's history is serialized within an
isolate, so two simultaneous messages from the same person do not overwrite each
other; two requests landing on different isolates can still race, which costs at
most one turn of history. Closing that fully would need a Durable Object.

The Worker rebuilds a well-formed turn sequence from the stored value on every
request, so a corrupted or hand-edited history cannot wedge a user. To clear one
user's history by hand:

```bash
npx wrangler kv key delete --binding=CHAT_HISTORY --remote 'hist:<user_id>'
```

`<user_id>` is the numeric Telegram user id, the same value the bot sends as
`user_id`. `--remote` targets the deployed namespace; without it Wrangler
operates on a local store and the deployed key is untouched.

## Local development

```bash
npm run dev
```

`wrangler dev` provides a local KV, but `BEARER_TOKEN` and `GEMINI_API_KEY` are
production secrets and are not present locally. Put them in a
`worker/.dev.vars` file (git-ignored) to develop against a real model. There is
no runtime dependency: plain JavaScript modules and the built-in `fetch`.
`wrangler` is the only devDependency.
