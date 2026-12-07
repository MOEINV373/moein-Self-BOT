"""The only place in this project that makes a network request.

Talks to the Cloudflare Worker, never directly to Gemini. The Worker holds
the LLM key; this process never does. Every failure is normalized into a
WorkerError so callers never handle raw httpx or JSON exceptions.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

RETRYABLE = {"upstream", "network"}


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    tokens: int


class WorkerError(Exception):
    """Normalized failure from the Worker.

    kind is one of:
      auth      401, shared secret mismatch. Never retried.
      throttled 429, the Worker's own rate limiter. Never retried.
      upstream  Any status outside 200-299 other than 401 and 429, or a
                2xx whose body is unusable: not JSON, not an object, a
                missing or non-string reply, an empty reply, or a token
                count that is not a plain integer. Retried.
      network   timeout or connection failure, including a URL httpx
                refuses to open. Retried.
    """

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


class AIClient:
    def __init__(
        self,
        worker_url: str,
        bearer_token: str,
        timeout: float = 30.0,
        max_attempts: int = 3,
        backoff: float = 1.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = worker_url
        self._token = bearer_token
        self._max_attempts = max_attempts
        self._backoff = backoff
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def __aenter__(self) -> "AIClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.aclose()

    def __repr__(self) -> str:
        # The default repr would print every attribute, including the shared
        # secret. A traceback or a stray log of this object would then leak it.
        # The URL is withheld too: it is operator-supplied and points at the
        # deployment, so it is not something to put in a log line either.
        return f"{type(self).__name__}()"

    async def ask(self, user_id: int, username: str | None, text: str) -> Reply:
        payload = {"user_id": user_id, "username": username, "text": text}
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

        last: WorkerError | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._client.post(self._url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last = WorkerError("network", type(exc).__name__)
            else:
                if response.status_code == 401:
                    raise WorkerError("auth", "bearer credential rejected by the Worker")
                if response.status_code == 429:
                    raise WorkerError("throttled", "Worker rate limit reached")
                if not 200 <= response.status_code < 300:
                    # 401 and 429 are already handled above. Every other
                    # non-2xx is a Worker, routing, or URL fault rather than a
                    # bad reply, so it is reported with its real status instead
                    # of being parsed as an answer. This includes 3xx, which
                    # httpx does not follow by default: a WORKER_URL with a
                    # trailing slash is redirected by Cloudflare and would
                    # otherwise be reported as a malformed-body bug. It maps
                    # to the same "upstream" kind because that is the only
                    # remaining bucket for "the Worker did not give us a
                    # usable answer".
                    last = WorkerError("upstream", f"HTTP {response.status_code}")
                else:
                    try:
                        body = response.json()
                    except ValueError:
                        last = WorkerError("upstream", "response was not valid JSON")
                    else:
                        # A body can be valid JSON and still be unusable, so the
                        # shape is checked before any field is read. Anything
                        # that is not an object, or whose fields have the wrong
                        # type, is an upstream fault and must not surface as a
                        # raw AttributeError or ValueError to the caller.
                        if not isinstance(body, dict):
                            last = WorkerError("upstream", "response was not a JSON object")
                        else:
                            raw_reply = body.get("reply")
                            reply_text = raw_reply.strip() if isinstance(raw_reply, str) else ""
                            # The count is accepted only in the form the
                            # Worker documents: a plain JSON integer. A float
                            # is refused rather than truncated, because 12.5
                            # means the Worker sent something other than a
                            # count, and a bool is refused even though it is an
                            # int subclass. A missing field defaults to 0.
                            #
                            # The type test is what keeps a non-finite number
                            # from escaping: int(inf) raises OverflowError,
                            # which is not a ValueError, so the previous
                            # except (TypeError, ValueError) clause let it
                            # through raw. A JSON body can carry one, because
                            # Python's json accepts the bare literals Infinity
                            # and NaN and turns 1e400 into inf on parse.
                            raw_tokens = body.get("tokens", 0)
                            if isinstance(raw_tokens, bool) or not isinstance(raw_tokens, int):
                                last = WorkerError("upstream", "response had an unusable usage count")
                            else:
                                tokens = raw_tokens
                                if not reply_text:
                                    last = WorkerError("upstream", "empty reply")
                                else:
                                    return Reply(
                                        text=reply_text,
                                        model=str(body.get("model", "")),
                                        tokens=tokens,
                                    )

            if last is not None and last.kind in RETRYABLE and attempt < self._max_attempts:
                delay = self._backoff * (2 ** (attempt - 1))
                log.warning("worker call failed (attempt %d/%d), retrying in %.1fs: %s",
                            attempt, self._max_attempts, delay, last)
                await asyncio.sleep(delay)

        raise last or WorkerError("upstream", "unknown failure")
