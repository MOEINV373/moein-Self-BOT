"""Handler-group wiring, tested against the real Pyrogram dispatch primitives.

Everything here goes through `pyrogram.filters.create` and
`pyrogram.handlers.MessageHandler.check`, because the bugs this file exists to
catch are entirely in that seam. A hand-rolled call to the filter functions
would pass while the registered handlers did nothing at all.
"""

import asyncio
import inspect

import pytest
from pyrogram import StopPropagation, filters
from pyrogram.handlers import MessageHandler
from types import SimpleNamespace

import main


class FakeClient:
    """Enough of a Client for MessageHandler.check to run.

    `check` consults the listener table before the handler filters, and
    `check_if_has_matching_listener` reaches into `client.loop` and
    `get_listener_matching_with_data`. Returning None for the listener is the
    "no conversation handler is waiting" case, which is the normal one.
    """

    loop = None
    executor = None

    def get_listener_matching_with_data(self, data, listener_type):
        return None


def make_msg(*, user_id=1, text="hello", chat_type="private", sender=True, chat_id=5):
    return SimpleNamespace(
        id=1,
        from_user=(
            SimpleNamespace(id=user_id, is_bot=False, username="u") if sender else None
        ),
        chat=SimpleNamespace(id=chat_id, username=None, type=chat_type),
        text=text,
        outgoing=False,
    )


@pytest.fixture
async def client():
    """Bind FakeClient.loop to the loop the test body actually runs on.

    A sync fixture would capture the loop before pytest-asyncio enters the
    test's loop, and `run_in_executor` then fails with "attached to a
    different loop". `asyncio_mode = auto` runs async fixtures on the same
    loop as the test, so this binding is correct.
    """
    FakeClient.loop = asyncio.get_running_loop()
    return FakeClient()


def admin_filter(cfg):
    return filters.create(main.make_admin_filter(cfg), "AdminCommand")


def auto_filter():
    return filters.create(main._auto_group, "AutoReply")


# ---------- arity ----------

def test_admin_filter_takes_exactly_three_parameters(cfg):
    """Pyrogram invokes the filter as `instance(client, message)`.

    filters.create stores the function in a class dict under `__call__`, so
    it binds as a method: `self` is supplied implicitly and the declared
    count must be exactly three. Four silently breaks every inbound message.
    """
    fn = main.make_admin_filter(cfg)
    params = list(inspect.signature(fn).parameters)
    assert len(params) == 3, f"filter must declare 3 parameters, got {params}"


def test_auto_filter_takes_exactly_three_parameters():
    params = list(inspect.signature(main._auto_group).parameters)
    assert len(params) == 3, f"filter must declare 3 parameters, got {params}"


# ---------- real MessageHandler.check ----------

async def test_admin_status_matches_the_admin_handler(client, cfg):
    handler = MessageHandler(lambda c, m: None, admin_filter(cfg))
    assert await handler.check(client, make_msg(user_id=cfg.admin_user_id, text=".status"))


async def test_normal_dm_is_declined_by_the_admin_handler(client, cfg):
    handler = MessageHandler(lambda c, m: None, admin_filter(cfg))
    assert not await handler.check(client, make_msg(user_id=1, text="hello"))


async def test_stranger_typing_a_command_is_declined(client, cfg):
    """A stranger's .status is not a command, so it must fall through."""
    handler = MessageHandler(lambda c, m: None, admin_filter(cfg))
    assert not await handler.check(client, make_msg(user_id=1, text=".status"))


async def test_admin_command_in_a_group_is_declined(client, cfg):
    """The admin path is private-chat-only, like the AI path."""
    handler = MessageHandler(lambda c, m: None, admin_filter(cfg))
    msg = make_msg(user_id=cfg.admin_user_id, text=".status", chat_type="group")
    assert not await handler.check(client, msg)


async def test_admin_command_in_a_channel_post_is_declined(client, cfg):
    handler = MessageHandler(lambda c, m: None, admin_filter(cfg))
    msg = make_msg(user_id=cfg.admin_user_id, text=".status", sender=False)
    assert not await handler.check(client, msg)


async def test_normal_dm_reaches_the_auto_handler(client):
    handler = MessageHandler(lambda c, m: None, auto_filter())
    assert await handler.check(client, make_msg(user_id=1, text="hello"))


async def test_channel_post_is_filtered_out_by_the_admin_filter_only(client, cfg):
    """The admin filter declines it; the auto group deliberately accepts it and
    leaves the decision to should_reply, so this asserts where the rejection
    happens, not that the message reaches nothing."""
    msg = make_msg(user_id=0, text=".status", sender=False)
    admin = MessageHandler(lambda c, m: None, admin_filter(cfg))
    auto = MessageHandler(lambda c, m: None, auto_filter())
    assert not await admin.check(client, msg)
    assert await auto.check(client, msg)  # auto accepts, should_reply then declines


# ---------- the exclusivity that the two groups do NOT give on their own ----------

async def test_admin_handler_stops_propagation_so_group_one_never_runs(cfg, client):
    """The real defense against an admin message reaching the AI path.

    Group 0 matching does not stop group 1: the dispatcher's `break` is in
    the inner per-handler loop and the outer loop over groups continues. Only
    raising StopPropagation ends the dispatch. This drives the actual
    on_admin closure shape, not a stand-in.
    """
    import asyncio

    seen = []

    async def on_admin(client, message):
        seen.append(("admin", message.text))
        raise StopPropagation

    async def on_auto(client, message):
        seen.append(("auto", message.text))

    msg = make_msg(user_id=cfg.admin_user_id, text=".status")

    # `MessageHandler.check` only evaluates filters; the callback is run by
    # the dispatcher's `_execute_handler`. So the group loop is reproduced
    # here exactly as Dispatcher._dispatch_to_handlers writes it, which is the
    # part the fix depends on.
    async def dispatch(groups, message):
        for group in groups:
            for handler in group:
                if not await handler.check(client, message):
                    continue
                try:
                    await handler.callback(client, message)
                except StopPropagation:
                    raise
                break
        return seen

    admin_h = MessageHandler(on_admin, admin_filter(cfg))
    auto_h = MessageHandler(on_auto, auto_filter())
    with pytest.raises(StopPropagation):
        await dispatch([[admin_h], [auto_h]], msg)

    assert seen == [("admin", ".status")], seen
    assert ("auto", ".status") not in seen


async def test_admin_message_would_reach_group_one_without_stop_propagation(cfg, client):
    """The regression this guards: a True from group 0 does not stop group 1."""
    async def on_admin_no_raise(client, message):
        return None

    async def on_auto(client, message):
        reached.append("auto")

    reached = []
    msg = make_msg(user_id=cfg.admin_user_id, text=".status")
    admin_h = MessageHandler(on_admin_no_raise, admin_filter(cfg))
    auto_h = MessageHandler(on_auto, auto_filter())

    for group in ([admin_h], [auto_h]):
        for handler in group:
            if not await handler.check(client, msg):
                continue
            await handler.callback(client, msg)
            break

    assert reached == ["auto"], "expected group 1 to be reached without StopPropagation"


# ---------- handle_admin behaviour ----------

class RecordingTG:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))


async def test_handle_admin_replies_to_status(cfg, state):
    tg = RecordingTG()
    await main.handle_admin(cfg, state, tg, make_msg(user_id=cfg.admin_user_id, text=".status"))
    assert tg.sent
    assert "Secretary is" in tg.sent[0][1]


async def test_handle_admin_toggles_the_secretary(cfg, state):
    tg = RecordingTG()
    await main.handle_admin(cfg, state, tg, make_msg(user_id=cfg.admin_user_id, text=".secretary off"))
    assert state.is_enabled() is False
    await main.handle_admin(cfg, state, tg, make_msg(user_id=cfg.admin_user_id, text=".secretary on"))
    assert state.is_enabled() is True


async def test_handle_admin_ignores_a_non_admin(cfg, state):
    tg = RecordingTG()
    await main.handle_admin(cfg, state, tg, make_msg(user_id=1, text=".secretary off"))
    assert tg.sent == []
    assert state.is_enabled() is True


async def test_handle_admin_returns_on_a_sender_less_message(cfg, state):
    """A channel post reaching the handler must return, not raise."""
    tg = RecordingTG()
    await main.handle_admin(cfg, state, tg, make_msg(user_id=0, text=".status", sender=False))
    assert tg.sent == []


async def test_handle_admin_refuses_to_blacklist_the_admin(cfg, state):
    tg = RecordingTG()
    await main.handle_admin(
        cfg, state, tg, make_msg(user_id=cfg.admin_user_id, text=f".blacklist add {cfg.admin_user_id}")
    )
    assert tg.sent[0][1] == "Refusing to blacklist the admin account."
    assert state.blacklist_ids() == []


# ---------- the admin is told the truth about persistence ----------
# Nothing else pins handle_admin's message text, and the text is the whole
# point of the fix: a failed write used to read as a clean "Added: <id>".

NOT_SAVED = "NOT SAVED"


async def run_command(cfg, state, text, monkeypatch=None, fail=False):
    """Run one admin command and return (reply text, sent message count)."""
    if fail:
        def boom(src, dst):
            raise OSError("simulated crash before rename")

        monkeypatch.setattr("state.os.replace", boom)
    tg = RecordingTG()
    await main.handle_admin(
        cfg, state, tg, make_msg(user_id=cfg.admin_user_id, text=text)
    )
    return (tg.sent[0][1] if tg.sent else None), len(tg.sent)


@pytest.mark.parametrize(
    "command, expect_ok, expect_not_ok",
    [
        (".blacklist add 12345", "Added: 12345", "NOT blacklisted: 12345"),
        (".blacklist remove 12345", "Not blacklisted: 12345", "Removed: 12345"),
        (".secretary off", "Auto-reply is now OFF.", "Auto-reply is now ON."),
    ],
    ids=["add", "remove", "secretary"],
)
async def test_a_successful_write_reports_plain_success(
    cfg, state, command, expect_ok, expect_not_ok
):
    """No regression: the happy path says exactly what it said before."""
    reply, count = await run_command(cfg, state, command)
    assert count == 1
    assert reply == expect_ok
    assert NOT_SAVED not in reply
    assert expect_not_ok not in reply


async def test_remove_reports_success_when_there_was_something_to_remove(cfg, state):
    state.add_to_blacklist(12345)
    reply, _ = await run_command(cfg, state, ".blacklist remove 12345")
    assert reply == "Removed: 12345"
    assert NOT_SAVED not in reply


@pytest.mark.parametrize(
    "command, expect_prefix",
    [
        (".blacklist add 12345", "Added: 12345"),
        (".secretary off", "Auto-reply is now OFF."),
    ],
    ids=["add", "secretary"],
)
async def test_a_failed_write_is_flagged_in_the_confirmation(
    cfg, state, monkeypatch, command, expect_prefix
):
    """The operator must learn that the change is live but will not survive a
    restart, so they go fix the disk and re-apply."""
    reply, count = await run_command(cfg, state, command, monkeypatch, fail=True)
    assert count == 1
    assert reply.startswith(expect_prefix)
    assert NOT_SAVED in reply
    # Still in effect right now -- only persistence failed.
    assert state.blacklist_ids() == ([12345] if "blacklist" in command else [])
    assert state.is_enabled() is (not command.endswith("off"))


async def test_a_failed_write_does_not_crash_the_handler(cfg, state, monkeypatch):
    """The handler still answers, and the in-memory change is live."""
    reply, _ = await run_command(
        cfg, state, ".blacklist add 12345", monkeypatch, fail=True
    )
    assert NOT_SAVED in reply
    assert state.is_blacklisted(12345) is True


async def test_repeat_add_after_a_failed_write_says_already_blacklisted(
    cfg, state, monkeypatch
):
    """A no-op must stay a no-op. It attempts no write, so it neither claims
    success nor inherits the previous failure as a fresh alarm."""
    await run_command(cfg, state, ".blacklist add 12345", monkeypatch, fail=True)
    # Disk is broken; the id is nevertheless in memory from the first add.
    reply, count = await run_command(
        cfg, state, ".blacklist add 12345", monkeypatch, fail=True
    )
    assert count == 1
    assert reply == "Already blacklisted: 12345"
    assert NOT_SAVED not in reply
