// Telegram secretary AI gateway.
//
// Holds the Gemini API key, rate-limits per user, keeps per-user conversation
// history in KV, and returns a single reply string. It never holds Telegram
// credentials and never logs message text.
//
// The status codes here are a contract with ai_client.py on the Python side,
// which maps them as follows and does not parse a 2xx body it cannot use:
//   401 -> auth, never retried.        429 -> throttled, never retried.
//   400 -> upstream, retried.          405/404 -> upstream, retried.
//   502 -> every model failed, retried.  500 -> internal fault, retried.
// There is no 200-with-an-error-body convention on purpose: a 2xx carrying an
// error would be read as an empty reply and retried three times.

const MAX_TEXT_LENGTH = 4000;
const HISTORY_TURNS = 20;
const DEFAULT_MODELS =
  'gemini-flash-lite-latest,gemini-flash-latest,gemini-2.5-flash,' +
  'gemini-2.5-flash-lite,gemini-2.0-flash,gemini-2.0-flash-lite,gemini-pro-latest';
const RATE_KEY_TTL_SECONDS = 120;

// Per-user promise chains, so two concurrent requests for the same user do
// not each read the same history and overwrite one another. Best-effort: two
// requests landing on different isolates can still race, which costs at most
// one turn of history. A Durable Object would be required to close that fully.
const userQueues = new Map();

function enqueue(userId, task) {
  const previous = userQueues.get(userId) || Promise.resolve();
  // `task` runs whether the previous turn resolved or rejected, so one failed
  // exchange cannot wedge the queue for that user.
  const next = previous.then(task, task);
  userQueues.set(userId, next);
  // The cleanup swallows the rejection: `next` is already returned to the
  // caller, which handles it. Without this the detached chain would surface
  // as an unhandled rejection.
  next
    .catch(() => {})
    .then(() => {
      if (userQueues.get(userId) === next) userQueues.delete(userId);
    });
  return next;
}

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

// Error classes only, never err.message. A fetch failure can embed the request
// URL, and the URL is one edit away from carrying the API key.
function errClass(err) {
  if (!err) return 'unknown';
  if (typeof err.name === 'string' && err.name) return err.name;
  return typeof err;
}

// Length-safe comparison. A wrong-length token must not return early: an
// early return makes the response time a function of how much of the secret
// the caller guessed, which leaks the secret's length. So the loop always runs
// to the longer of the two lengths, missing characters compare as 0, and the
// length difference is folded into the accumulator.
function tokenMatches(expected, presented) {
  if (typeof expected !== 'string' || expected.length === 0) return false;
  const given = typeof presented === 'string' ? presented : '';
  const length = Math.max(expected.length, given.length);
  let diff = expected.length ^ given.length;
  for (let i = 0; i < length; i += 1) {
    diff |= (expected.charCodeAt(i) || 0) ^ (given.charCodeAt(i) || 0);
  }
  return diff === 0;
}

function extractToken(request) {
  const header = request.headers.get('Authorization') || '';
  return header.startsWith('Bearer ') ? header.slice(7).trim() : null;
}

async function checkRateLimit(env, userId) {
  const configured = parseInt(env.RATE_LIMIT_PER_MINUTE || '', 10);
  const limit = Number.isFinite(configured) && configured > 0 ? configured : 30;
  const window = Math.floor(Date.now() / 60000);
  const key = `rl:${userId}:${window}`;
  try {
    const current = parseInt((await env.CHAT_HISTORY.get(key)) || '0', 10) || 0;
    if (current >= limit) return false;
    // Fixed window, eventual consistency: two requests landing together can
    // both read the same count, so the cap can overshoot by a few. It is a
    // courtesy cap, not a security control - the bearer token is that.
    await env.CHAT_HISTORY.put(key, String(current + 1), {
      expirationTtl: RATE_KEY_TTL_SECONDS,
    });
  } catch (err) {
    // Fail open. A KV blip should cost one extra reply, not silence the
    // assistant entirely.
    console.error('rate limit check failed:', errClass(err));
  }
  return true;
}

async function readHistory(env, userId) {
  try {
    const raw = await env.CHAT_HISTORY.get(`hist:${userId}`);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch (err) {
    // A corrupt or unreadable value costs the history, not the reply.
    console.error('history read failed:', errClass(err));
    return [];
  }
}

async function writeHistory(env, userId, history) {
  const trimmed = history.slice(-HISTORY_TURNS * 2);
  try {
    await env.CHAT_HISTORY.put(`hist:${userId}`, JSON.stringify(trimmed));
  } catch (err) {
    console.error('history write failed:', errClass(err));
  }
}

// A turn sequence is well-formed only if it alternates user/model and begins
// with a user turn. A truncated, hand-edited, or otherwise malformed stored
// value breaks that. The sequence is rebuilt from the stored value on every
// call, so a bad value is corrected each time instead of being carried into
// every future request. Storage itself is left alone: only a successful
// exchange writes history, and because the repair runs per request there is
// nothing to gain from rewriting a value the user never sees.
function toContents(history, text) {
  const contents = [];
  for (const turn of history) {
    if (!turn || (turn.role !== 'user' && turn.role !== 'model')) continue;
    if (typeof turn.text !== 'string') continue;
    // An empty turn is dropped before the same-role check, so a blank turn
    // does not shadow the real turn that follows it.
    const body = turn.text.slice(0, MAX_TEXT_LENGTH).trim();
    if (!body) continue;
    if (contents.length > 0 && contents[contents.length - 1].role === turn.role) continue;
    contents.push({ role: turn.role, parts: [{ text: body }] });
  }
  while (contents.length > 0 && contents[0].role !== 'user') contents.shift();
  // Drop an unpaired trailing user turn. The new message is itself a user
  // turn, so without this a history like [user, model, user] would send two
  // user turns back to back. This is the last repair, and the one that keeps
  // a history whose final turn was never answered from wedging the user on
  // every subsequent request.
  if (contents.length > 0 && contents[contents.length - 1].role === 'user') contents.pop();
  contents.push({ role: 'user', parts: [{ text }] });
  return contents;
}

async function askGemini(env, contents) {
  const models = String(env.GEMINI_MODELS || DEFAULT_MODELS)
    .split(',')
    .map((m) => m.trim())
    .filter(Boolean);
  if (models.length === 0) throw new Error('no models configured');

  let lastError = 'no models configured';
  for (const model of models) {
    let response;
    try {
      response = await fetch(
        `https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'x-goog-api-key': env.GEMINI_API_KEY,
          },
          body: JSON.stringify({
            systemInstruction: {
              parts: [{ text: env.SYSTEM_PROMPT || 'You are a helpful assistant.' }],
            },
            contents,
            generationConfig: { maxOutputTokens: 800, temperature: 0.7 },
          }),
        },
      );
    } catch {
      // Never the raw error: a transport error message can echo the URL.
      lastError = `${model} transport failure`;
      continue;
    }

    if (!response.ok) {
      // Every non-2xx advances the chain, not just the quota cases. That
      // covers 429 quota exhausted, 404 retired model, and 403 disabled; a
      // 401 is handled the same way and is correct here, because a bad API
      // key fails every model identically and the chain is what turns that
      // into one 502 rather than seven separate failures. A transport
      // failure, a malformed body, and an empty response advance too.
      lastError = `${model} http ${response.status}`;
      continue;
    }

    let data;
    try {
      data = await response.json();
    } catch {
      lastError = `${model} malformed response`;
      continue;
    }

    const parts = data?.candidates?.[0]?.content?.parts;
    const text = Array.isArray(parts)
      ? parts.map((p) => (typeof p?.text === 'string' ? p.text : '')).join('').trim()
      : '';
    if (!text) {
      lastError = `${model} empty response`;
      continue;
    }

    // ai_client rejects a token count that is not a plain JSON integer, so a
    // missing, float, or string count is normalized to 0 rather than passed
    // through as something it would refuse.
    const raw = data?.usageMetadata?.totalTokenCount;
    const tokens = Number.isInteger(raw) && raw >= 0 ? raw : 0;
    return { text, model, tokens };
  }
  throw new Error(lastError);
}

async function handleChat(request, env) {
  const token = extractToken(request);
  if (!env.BEARER_TOKEN || !tokenMatches(env.BEARER_TOKEN, token)) {
    return json({ error: 'unauthorized' }, 401);
  }

  let body;
  try {
    body = await request.json();
  } catch {
    return json({ error: 'invalid JSON body' }, 400);
  }
  if (!body || typeof body !== 'object' || Array.isArray(body)) {
    return json({ error: 'body must be a JSON object' }, 400);
  }

  const userId = body.user_id;
  const text = typeof body.text === 'string' ? body.text.trim() : '';
  if (typeof userId !== 'number' || !Number.isFinite(userId)) {
    return json({ error: 'user_id must be a number' }, 400);
  }
  if (!text) {
    return json({ error: 'text must be a non-empty string' }, 400);
  }
  if (text.length > MAX_TEXT_LENGTH) {
    return json({ error: `text exceeds ${MAX_TEXT_LENGTH} characters` }, 400);
  }
  if (!env.GEMINI_API_KEY) {
    console.error('GEMINI_API_KEY is not set');
    return json({ error: 'server misconfigured' }, 500);
  }

  if (!(await checkRateLimit(env, userId))) {
    return json({ error: 'rate limit exceeded' }, 429);
  }

  // username is accepted for future personalization and is not logged.
  return enqueue(userId, async () => {
    const history = await readHistory(env, userId);
    try {
      const result = await askGemini(env, toContents(history, text));
      history.push({ role: 'user', text: text.slice(0, MAX_TEXT_LENGTH) });
      history.push({ role: 'model', text: result.text });
      await writeHistory(env, userId, history);
      // Model, token count, status. Never the message or the reply.
      console.log(`model=${result.model} tokens=${result.tokens} status=ok`);
      return json({ reply: result.text, model: result.model, tokens: result.tokens });
    } catch (err) {
      // err.message is built above from a model name and a status or a fixed
      // class string, so it carries no key and no message text.
      console.error('gemini failed:', err.message);
      return json({ error: 'upstream unavailable' }, 502);
    }
  });
}

export default {
  async fetch(request, env) {
    const path = new URL(request.url).pathname;
    try {
      if (path === '/health') {
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          return json({ error: 'method not allowed' }, 405);
        }
        // Reports whether a key is configured, never its value.
        return json({ ok: true, hasKey: Boolean(env.GEMINI_API_KEY) });
      }
      if (path !== '/chat') {
        return json({ error: 'not found' }, 404);
      }
      if (request.method !== 'POST') {
        return json({ error: 'method not allowed' }, 405);
      }
      return await handleChat(request, env);
    } catch (err) {
      console.error('unhandled worker error:', errClass(err));
      return json({ error: 'internal error' }, 500);
    }
  },
};
