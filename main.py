"""Pyrogram wiring: filters, typing indicator, admin commands, lifecycle.

The decision predicate is separated from the handlers so the entire filter rule
set is testable with no Telegram session and no API_ID. It is pure on every
path that rejects; on the path that accepts, its last rule reserves the user's
cooldown slot, which is what makes two messages from one sender arriving
together resolve to a single reply. See `should_reply` for why.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from pyrogram import Client, StopPropagation, filters
from pyrogram.enums import ChatAction
from pyrogram.errors import FloodWait
from pyrogram.handlers import MessageHandler

from ai_client import AIClient, WorkerError
from config import Config, ConfigError, load_config
from state import State

log = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent
STATE_PATH = APP_DIR / "state.json"
APOLOGY = "Sorry, I couldn't get an answer just now. Try again in a moment."
ADMIN_COMMAND_RE = re.compile(r"^\.(secretary|blacklist|status)\b")

START_TIME = time.time()
REPLY_COUNT = 0


@dataclass(frozen=True)
class Decision:
    reply: bool
    reason: str


def should_reply(message, state: State, admin_user_id: int, now: float) -> Decision:
    """Decide whether to auto-reply, claiming the user's cooldown slot if so.

    Rules 1 to 8 are pure: no I/O, no mutation of state. Rule 9 is not, and
    cannot be, without the defect it was introduced to fix. It used to be
    `allow_reply`, a side-effect-free check, with `record_reply` deferred to
    after the Worker answered -- and the answer is behind an `await`, during
    which Pyrogram's concurrent HandlerTasks keep dispatching. Two messages
    from one sender inside that window both passed the check and both got
    answered, which is the precise case the cooldown exists to stop. Rule 9
    is therefore `reserve_reply`: one atomic test-and-set, taken last so every
    earlier, cheaper rule still runs first.

    This is the only place the predicate mutates. `Decision` still carries a
    reason for every skip, and the `reply is False` paths are as pure as they
    were: a refused reservation writes nothing.

    `message` is duck-typed and needs only .chat.type, .from_user, .text,
    and .outgoing.

    `chat.type` arrives as `ChatType.PRIVATE`, a plain Enum whose `.value` is
    the string "private" but which is NOT a str subclass, so it does not
    compare equal to the literal. Unwrap `.value` when present so both the real
    enum and a plain string pass.
    """
    chat_type = getattr(message.chat, "type", None)
    if getattr(chat_type, "value", chat_type) != "private":
        return Decision(False, "not a private chat")

    sender = getattr(message, "from_user", None)
    if sender is None:
        return Decision(False, "no sender (channel post or anonymous admin)")

    if getattr(sender, "is_bot", False):
        return Decision(False, "sender is a bot")

    if sender.id == admin_user_id:
        return Decision(False, "sender is the admin")

    if state.is_blacklisted(sender.id):
        return Decision(False, "sender is blacklisted")

    text = getattr(message, "text", None)
    if not text or not text.strip():
        return Decision(False, "no text content")

    if getattr(message, "outgoing", False):
        return Decision(False, "outgoing message")

    if not state.is_enabled():
        return Decision(False, "secretary is disabled")

    if not state.reserve_reply(sender.id, now):
        return Decision(False, "per-user cooldown")

    return Decision(True, "eligible")


def build_client(cfg: Config) -> Client:
    """Construct the Pyrogram client, choosing where the session lives.

    Two mutually exclusive storage backends, chosen by whether
    TELEGRAM_STRING_SESSION is set:

    * Set -- the session is deserialized into memory. Nothing is written to
      disk, so the process needs no persistent volume and survives a redeploy
      with nothing lost. This is what a PaaS free tier requires: the
      filesystem there is ephemeral, so a .session file would be written on
      every start and destroyed with the container, forcing an interactive
      login that the platform cannot provide.

    * Unset -- a .session file under APP_DIR, as before. This is the path for
      a host with a real disk (the systemd deployment), and it is the fallback
      rather than the exception so the existing setup keeps working unchanged.

    The session string is a credential as real as API_HASH: it is the
    authorized MTProto key for the account. Anyone holding it owns the account,
    which is why it is an environment variable read from outside the app
    directory and never written into state.json.
    """
    # Stripped before the test, not after: a Koyeb variable that is present but
    # blank is an easy mistake, and selecting the in-memory branch with "" or
    # "   " would fail inside Pyrogram's struct unpack with an error that names
    # neither the cause nor the fix.
    if cfg.telegram_string_session.strip():
        log.info("using the in-memory session from TELEGRAM_STRING_SESSION")
        return Client(
            name=cfg.session_name,
            api_id=cfg.api_id,
            api_hash=cfg.api_hash,
            session_string=cfg.telegram_string_session,
        )

    log.info("using a .session file in %s", APP_DIR)
    return Client(
        name=cfg.session_name,
        api_id=cfg.api_id,
        api_hash=cfg.api_hash,
        workdir=str(APP_DIR),
    )


def typing_delay(cfg: Config) -> float:
    return random.uniform(cfg.min_typing_delay, cfg.max_typing_delay)


async def run_typing(client, chat_id: int, delay: float, refresh: float) -> None:
    """Hold the typing indicator up for `delay` seconds, refreshing as it lapses.

    Telegram's indicator expires after about 5 seconds, so a single call would
    visibly lapse during a 7-second wait. The refresh interval is jittered so
    the cadence is not perfectly periodic.

    The sleeper is read off the client (`client.sleep`, falling back to
    asyncio.sleep), so a test can inject a fake sleeper and a fake clock and
    prove the loop terminates without spending real seconds.
    """
    sleeper = getattr(client, "sleep", asyncio.sleep)
    deadline = time.monotonic() + delay
    while True:
        try:
            await client.send_chat_action(chat_id, ChatAction.TYPING)
        except FloodWait as exc:
            log.warning("typing action hit FloodWait for %d s, waiting", exc.value)
            await sleeper(exc.value)
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await sleeper(min(refresh, remaining))


async def _safe_send(tg, chat_id: int, text: str) -> bool:
    """Send, absorbing FloodWait rather than letting it kill the process.

    Returns whether a message was actually delivered, because the caller needs
    that answer and not merely the absence of a crash. The cooldown promises
    the sender that a reply came; only a delivery earns that promise, and a
    swallowed exception is the one case where the two must not be confused.
    Admin callers ignore the return value -- nothing is reserved for them.
    """
    try:
        await tg.send_message(chat_id, text)
        return True
    except FloodWait as exc:
        log.warning("FloodWait for %d s on send, waiting", exc.value)
        try:
            await asyncio.sleep(exc.value)
            await tg.send_message(chat_id, text)
            return True
        except Exception:
            log.exception("send failed after FloodWait")
            return False
    except Exception:
        log.exception("send failed")
        return False


async def deliver_with_claim(
    cfg: Config,
    state: State,
    ai: AIClient,
    tg,
    message,
    semaphore,
) -> bool:
    """The reply pipeline, owning the cooldown claim from reservation to release.

    The claim is taken by `should_reply` before this is called, so this is the
    first point at which anything can protect it, and the protection has to
    cover the semaphore acquire rather than begin after it. `await
    semaphore.acquire()` is the longest wait in the handler, and a task
    cancelled while it is still queued raises there; if the acquire sits
    outside the `try`, no `finally` runs and the sender's slot stays burned for
    the full cooldown with nothing sent. That is reachable whenever
    `max_concurrent` is saturated, which is exactly when a queue exists, and at
    shutdown, where `asyncio.run` cancels pending tasks and the queue is
    longest.

    This is a module-level function rather than a closure inside `run` so that
    the real call site is importable and the tests drive production code
    directly. A previous version kept this inline in `on_auto` and had the tests
    call a copy of it, guarded by an assertion over `run`'s source text. The
    guard was unsound: it checked for token presence and not nesting, so moving
    the acquire back outside the `try` -- the exact defect above -- left the
    suite green. The tests now import this function, so the mutation is
    impossible to miss.

    `committed` is the single decision: a reply that is delivered keeps the
    claim, anything else gives it back. One `finally` reading one flag makes
    "every path that sends nothing releases the slot" true by construction
    rather than by remembering a release at each exit.
    """
    global REPLY_COUNT

    sender = message.from_user
    committed = False
    try:
        async with semaphore:
            committed = await deliver(
                cfg, state, ai, tg, message, semaphore, sender
            )
        return committed
    finally:
        if not committed:
            state.release_reply(sender.id)


async def deliver(
    cfg: Config,
    state: State,
    ai: AIClient,
    tg,
    message,
    semaphore,
    sender,
) -> bool:
    """The work of one reply, with the claim already held by the caller.

    The claim belongs to `deliver_with_claim`, which reserved it and is
    discharging it in a `finally` for as long as this coroutine has not
    returned. Receiving `sender` rather than reading `message.from_user` is the
    observable proof the caller is still responsible for it: break that
    contract and this is a TypeError at delivery time rather than a silently
    leaked cooldown.

    Returns whether a reply was delivered, which is the one thing the caller
    needs to decide whether to keep or return the claim.

    The LLM call and the typing delay run concurrently. Running them in
    sequence would make a fast reply wait out the delay and then a slow one
    arrive after the typing indicator had already lapsed.
    """
    global REPLY_COUNT

    chat_id = message.chat.id
    committed = False
    delay = typing_delay(cfg)
    refresh = random.uniform(3.5, 4.5)

    state.begin_in_flight()
    try:
        typing_task = asyncio.create_task(run_typing(tg, chat_id, delay, refresh))
        try:
            try:
                reply = await ai.ask(sender.id, sender.username, message.text)
            except WorkerError as exc:
                # auth and throttled are deployment problems, not the sender's
                # fault, so the sender is not told about them.
                if exc.kind in ("auth", "throttled"):
                    log.error("worker %s error, not replying to %d: %s", exc.kind, sender.id, exc)
                else:
                    log.warning("worker %s error for %d: %s", exc.kind, sender.id, exc)
                    if await _safe_send(tg, chat_id, APOLOGY):
                        # A real apology is still a delivered reply, so it
                        # counts. The user was answered; leaving the claim in
                        # place is what the old record-on-send path did.
                        REPLY_COUNT += 1
                        committed = True
            else:
                # An `else`, not code after the `except`. There is no `return`
                # on the error path: the claim belongs to the caller's
                # `finally`, so returning from inside this `try` is how an
                # earlier version of this function dropped a delivered apology
                # on the floor, setting the flag and then never reading it.
                # The `else` keeps the send and the error handling mutually
                # exclusive, so no path can fall through to use a `reply` the
                # Worker never produced.
                log.info("replying to %d after %.1fs delay", sender.id, delay)
                if await _safe_send(tg, chat_id, reply.text):
                    REPLY_COUNT += 1
                    committed = True
        finally:
            # The indicator is cosmetic. Once the reply text exists, stop
            # it rather than making the user wait out the remaining delay.
            typing_task.cancel()
            with suppress(asyncio.CancelledError):
                await typing_task
    finally:
        state.end_in_flight()
    return committed


async def handle_admin(cfg: Config, state: State, tg, message) -> None:
    """Dispatch .secretary / .blacklist / .status. Never touches the AI path."""
    # Guarded for the same reason as _admin_group: a sender-less message that
    # somehow reached this handler must return, not raise.
    sender = getattr(message, "from_user", None)
    if sender is None or sender.id != cfg.admin_user_id:
        return

    parts = (message.text or "").strip().split()
    if not parts:
        return
    command, args, chat_id = parts[0], parts[1:], message.chat.id

    if command == ".status":
        uptime = int(time.time() - START_TIME)
        lines = [
            f"Secretary is {'ON' if state.is_enabled() else 'OFF'}",
            f"Uptime: {uptime // 3600}h {(uptime % 3600) // 60}m {uptime % 60}s",
            f"Typing delay: {cfg.min_typing_delay}-{cfg.max_typing_delay}s",
            f"Per-user cooldown: {cfg.cooldown_seconds}s",
            f"Max concurrent replies: {cfg.max_concurrent}",
            f"In flight right now: {state.in_flight()}",
            f"Blacklisted users: {len(state.blacklist_ids())}",
            f"Replies sent this run: {REPLY_COUNT}",
        ]
        await _safe_send(tg, chat_id, "\n".join(lines))
        return

    if command == ".secretary":
        if not args or args[0] not in ("on", "off"):
            await _safe_send(tg, chat_id, "Usage: .secretary on | .secretary off")
            return
        flag = args[0] == "on"
        state.set_enabled(flag)
        text = f"Auto-reply is now {'ON' if flag else 'OFF'}."
        if not state.last_save_ok():
            text = f"{text} (NOT SAVED -- active until restart only; fix the disk, then re-apply)"
        await _safe_send(tg, chat_id, text)
        return

    if command == ".blacklist":
        if not args or args[0] not in ("add", "remove", "list"):
            await _safe_send(
                tg,
                chat_id,
                "Usage: .blacklist add <user_id> | .blacklist remove <user_id> | .blacklist list",
            )
            return
        action = args[0]
        if action == "list":
            ids = state.blacklist_ids()
            body = "\n".join(map(str, ids)) if ids else "(empty)"
            await _safe_send(tg, chat_id, f"Blacklisted:\n{body}")
            return
        if len(args) < 2 or not args[1].lstrip("-").isdigit():
            await _safe_send(tg, chat_id, "user_id must be a number, e.g. .blacklist add 123456789")
            return
        user_id = int(args[1])
        if user_id == cfg.admin_user_id:
            await _safe_send(tg, chat_id, "Refusing to blacklist the admin account.")
            return
        if action == "add":
            added = state.add_to_blacklist(user_id)
            # `added` is False for a no-op (already present), and a no-op
            # attempts no write, so `last_save_ok` is not consulted there: the
            # answer is the same whether or not an older write ever failed.
            if not added:
                await _safe_send(tg, chat_id, f"Already blacklisted: {user_id}")
                return
            text = f"Added: {user_id}"
        else:
            removed = state.remove_from_blacklist(user_id)
            if not removed:
                await _safe_send(tg, chat_id, f"Not blacklisted: {user_id}")
                return
            text = f"Removed: {user_id}"
        if not state.last_save_ok():
            text = f"{text} (NOT SAVED -- in effect until restart only; fix the disk, then re-apply)"
        await _safe_send(tg, chat_id, text)
        return

    await _safe_send(tg, chat_id, "Unknown command.")


def make_admin_filter(cfg: Config):
    """Build the group-0 filter for the admin's own private-chat commands.

    Arity is load-bearing. `filters.create(func)` puts `func` in a class
    dict under the name `__call__`, so it binds as a method and Pyrogram
    invokes it as `filter_instance(client, message)`. Python therefore
    supplies `self` implicitly and the function must declare exactly three
    parameters. A four-parameter signature fails with a TypeError on every
    inbound message, which the dispatcher swallows, and the secretary then
    silently handles nothing.

    `cfg` is closed over rather than passed as a parameter, because a
    parameter would make the count four.
    """

    def _admin_group(self, client, message) -> bool:
        """Match only the admin's own private-chat command messages.

        Returning False lets the message fall through to the auto-reply
        handler group, so a stranger typing .status is never dispatched to a
        command handler.

        The chat-type check is the same unwrap `should_reply` uses, and it is
        deliberately duplicated here: the admin path has no other gate, so
        without it a `.status` sent in a group chat would be answered in that
        group by a bot that is private-chat-only by design.
        """
        chat_type = getattr(message.chat, "type", None)
        if getattr(chat_type, "value", chat_type) != "private":
            return False
        sender = getattr(message, "from_user", None)
        if sender is None or sender.id != cfg.admin_user_id:
            return False
        return bool(ADMIN_COMMAND_RE.match((message.text or "").strip()))

    return _admin_group


def _auto_group(self, client, message) -> bool:
    """Accept every message; should_reply decides eligibility.

    Three parameters for the reason given in `make_admin_filter`. This group
    does not narrow to private chats: `should_reply` opens with exactly that
    check, and duplicating it here would create a second place to keep in
    sync for no added safety.
    """
    return True


async def run(cfg: Config) -> None:
    state = State(STATE_PATH, cooldown_seconds=cfg.cooldown_seconds)
    state.prune(time.time())

    log.info(
        "admin=%d enabled=%s blacklisted=%d cooldown=%ds delay=%d-%ds max_concurrent=%d",
        cfg.admin_user_id,
        state.is_enabled(),
        len(state.blacklist_ids()),
        cfg.cooldown_seconds,
        cfg.min_typing_delay,
        cfg.max_typing_delay,
        cfg.max_concurrent,
    )

    async with AIClient(cfg.worker_url, cfg.bearer_token) as ai:
        tg = build_client(cfg)
        semaphore = asyncio.Semaphore(cfg.max_concurrent)

        async def on_admin(client, message):
            await handle_admin(cfg, state, client, message)
            # Group 0 matching is NOT enough to keep a message out of group 1.
            # In Dispatcher._dispatch_to_handlers the `break` sits in the inner
            # per-handler loop, so the outer loop over groups runs to
            # completion and group 1 is still offered the same message. The
            # only supported way to stop that is to raise: the dispatcher
            # re-raises StopPropagation out of the whole dispatch. Without
            # this the admin's own `.status` would also be offered to the AI
            # path, and the only thing saving it is should_reply's rule 4 --
            # the exact check the group split was meant to make unnecessary.
            raise StopPropagation

        async def on_auto(client, message):
            decision = should_reply(message, state, cfg.admin_user_id, time.time())
            if not decision.reply:
                # `getattr` because a channel post has no from_user; the log
                # line must never be the thing that raises on such a message.
                log.debug("skipping %d: %s", getattr(getattr(message, "from_user", None), "id", 0), decision.reason)
                return
            # The reservation is taken inside should_reply, so the claim exists
            # from this line on. deliver_with_claim owns it from here: it opens
            # its try before the semaphore acquire, so a task cancelled while
            # still queued is unwound through the same finally that discharges
            # every other path that sends nothing.
            await deliver_with_claim(cfg, state, ai, client, message, semaphore)

        # Group 0 first, group 1 second. A False from group 0 falls through to
        # group 1; a True is stopped by the StopPropagation in on_admin.
        tg.add_handler(
            MessageHandler(on_admin, filters.create(make_admin_filter(cfg), "AdminCommand")),
            group=0,
        )
        tg.add_handler(MessageHandler(on_auto, filters.create(_auto_group, "AutoReply")), group=1)

        log.info("secretary started")
        await tg.start()
        await tg.idle()
        log.info("secretary stopped")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    try:
        cfg = load_config()
    except ConfigError as exc:
        log.error("%s", exc)
        sys.exit(1)
    try:
        asyncio.run(run(cfg))
    except KeyboardInterrupt:
        log.info("interrupted")


if __name__ == "__main__":
    main()
