#!/usr/bin/env python3
"""Manual smoke test against a deployed Worker.

    python smoke.py https://your-worker.workers.dev/chat
    python smoke.py https://your-worker.workers.dev/chat --token abc123

Reads BEARER_TOKEN from the environment or from ../.env. Prints the reply.
Not part of the automated suite: it needs a real Worker and a real Gemini key.
Run it from the repository root with the project's own environment, e.g.
    python worker/smoke.py https://your-worker.workers.dev/chat
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import httpx

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Send one test message to the Worker.")
    parser.add_argument("url", help="Full Worker URL including the /chat path")
    parser.add_argument("--token", default=os.getenv("BEARER_TOKEN", ""))
    parser.add_argument("--user-id", type=int, default=1)
    parser.add_argument("--text", default="Say hello in one short sentence.")
    args = parser.parse_args()

    if not args.token:
        print("No bearer token. Pass --token or set BEARER_TOKEN.", file=sys.stderr)
        return 2

    try:
        response = httpx.post(
            args.url,
            json={"user_id": args.user_id, "username": "smoke", "text": args.text},
            headers={"Authorization": f"Bearer {args.token}"},
            timeout=60.0,
        )
    except httpx.HTTPError as exc:
        print(f"Could not reach the Worker: {type(exc).__name__}", file=sys.stderr)
        return 1

    if response.status_code != 200:
        print(f"HTTP {response.status_code}: {response.text[:400]}", file=sys.stderr)
        return 1

    try:
        body = response.json()
    except ValueError:
        print("HTTP 200 but the body was not JSON.", file=sys.stderr)
        return 1
    if not isinstance(body, dict):
        print("HTTP 200 but the body was not a JSON object.", file=sys.stderr)
        return 1

    reply = body.get("reply")
    tokens = body.get("tokens")
    # The Worker documents tokens as a plain integer; a string here means the
    # contract has drifted and ai_client would reject the reply.
    if not isinstance(reply, str) or not reply.strip():
        print("HTTP 200 but the body carried no usable reply.", file=sys.stderr)
        return 1
    if isinstance(tokens, bool) or not isinstance(tokens, int):
        print(f"tokens is not a plain integer: {tokens!r}", file=sys.stderr)
        return 1

    print(f"model:  {body.get('model', '?')}")
    print(f"tokens: {tokens}")
    print(f"reply:  {reply.strip()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
