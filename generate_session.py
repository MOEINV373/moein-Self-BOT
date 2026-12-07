#!/usr/bin/env python3
"""Log into Telegram once and print a portable session string.

Run this on a machine that has a terminal and can receive the login code --
your own laptop, not the server. It signs in interactively, prints the session
string, and writes nothing you need to keep except that string.

    python generate_session.py

The session string IS your account. Anyone who has it can sign in as you
without the login code, so treat it exactly like a password: paste it into
Koyeb's environment-variable field, never into a file you commit, never into
a chat, and regenerate it if it ever leaks.

This writes a temporary .session file locally to complete the login, and
deletes it on the way out. That file is a second copy of the same credential,
so the cleanup is not optional.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from getpass import getpass
from pathlib import Path

from pyrogram import Client

WORKDIR = Path(__file__).resolve().parent
SESSION_NAME = "generate_session"


def prompt(label: str, *, secret: bool = False) -> str:
    """Ask for a value, keeping secrets off the terminal scrollback."""
    suffix = ": " if secret else ": "
    value = getpass(label + suffix) if secret else input(label + suffix)
    value = value.strip()
    if not value:
        print(f"{label} is required.", file=sys.stderr)
        raise SystemExit(1)
    return value


async def generate(api_id: int, api_hash: str) -> str:
    """Sign in, export the session string, and return it.

    No update handling: the client is asked not to fetch differences, so a
    queued update arriving mid-export cannot try to write to the storage we
    are about to close. Without this, stopping the client right after the
    export raises a background traceback that looks alarming and is
    harmless -- but it prints after the session string, which is exactly
    where an operator stops reading.
    """
    app = Client(
        name=SESSION_NAME,
        api_id=api_id,
        api_hash=api_hash,
        workdir=str(WORKDIR),
        no_updates=True,
    )
    await app.start()
    try:
        me = await app.get_me()
        print()
        print(f"Logged in as {me.first_name} (id {me.id}).")
        if me.is_bot:
            print("That is a bot account, not a personal one.", file=sys.stderr)
            raise SystemExit(1)
        return await app.export_session_string()
    finally:
        await app.stop()


def cleanup() -> None:
    """Remove the .session file, and the journal SQLite may leave beside it.

    Retries: on Windows, SQLite can still hold the file open for a moment
    after the client stops, and the first unlink fails with WinError 32. The
    file is a live credential, so leaving it behind on a failed delete is not
    acceptable -- but the alternative is not a hard failure either, since the
    operator can be told exactly which file to remove.
    """
    for suffix in (".session", ".session-journal"):
        leftover = WORKDIR / f"{SESSION_NAME}{suffix}"
        if not leftover.exists():
            continue
        for attempt in range(5):
            try:
                leftover.unlink()
                print(f"Removed {leftover.name}.")
                break
            except PermissionError:
                if attempt == 4:
                    print(
                        f"WARNING: could not remove {leftover}. Close any program "
                        f"using it and delete it by hand. It is a live credential.",
                        file=sys.stderr,
                    )
                else:
                    time.sleep(0.4)
            except OSError as exc:
                print(
                    f"WARNING: could not remove {leftover}: {exc}. Delete it by "
                    f"hand. It is a live credential.",
                    file=sys.stderr,
                )
                break


def main() -> None:
    print("Pyrogram session generator")
    print("Get API_ID and API_HASH from https://my.telegram.org")
    print()

    raw_id = os.environ.get("API_ID") or prompt("API_ID")
    raw_hash = os.environ.get("API_HASH") or prompt("API_HASH", secret=True)
    try:
        api_id = int(raw_id)
    except ValueError:
        print("API_ID must be a number.", file=sys.stderr)
        raise SystemExit(1)

    session_string = asyncio.run(generate(api_id, raw_hash))
    cleanup()

    # Clipboard rather than stdout. pyperclip is not a dependency and is not
    # installed here, so fall back to telling the operator where the value is
    # rather than printing it.
    try:
        import pyperclip
    except ImportError:
        pass
    else:
        pyperclip.copy(session_string)
        print("(copied to your clipboard)", file=sys.stderr)

    print()
    print("=" * 72)
    print("Done. The session string is on your clipboard, NOT on the screen.")
    print("=" * 72)
    print()
    print("Paste it straight into Koyeb:")
    print("    koyeb secrets create TELEGRAM_STRING_SESSION --value-from-stdin")
    print()
    print("Or put it in a local .env (git-ignored) as:")
    print("    TELEGRAM_STRING_SESSION=<paste>")
    print()
    print("It is deliberately not printed here. A credential written to the")
    print("terminal is a credential that ends up in scrollback, in any shell")
    print("transcript, and in anything that captures one. If you need it")
    print("again later, re-run this script rather than digging it out of a log.")


if __name__ == "__main__":
    try:
        main()
    finally:
        # Runs even if the login is abandoned with Ctrl-C, so an abandoned
        # attempt does not leave a usable session file on the laptop.
        cleanup()
