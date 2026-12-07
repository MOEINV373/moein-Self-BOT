import copy
import os
import tempfile
from functools import partial
from types import SimpleNamespace

import pytest
from pyrogram.enums import ChatType

from main import should_reply
from state import State

ADMIN = 999


@pytest.fixture
def s(tmp_path):
    return State(tmp_path / "state.json", cooldown_seconds=30)


# ---------- happy path and chat type ----------

def test_plain_dm_is_answered(s, make_message):
    assert should_reply(make_message(), s, ADMIN, 0.0).reply is True


def test_real_chat_type_private_enum_is_answered(s, make_message):
    """A genuine DM carries ChatType.PRIVATE, not the string "private".

    ChatType is a plain Enum: AutoName sets the member's .value to the
    lowercase name but does not make the member a str, so
    ChatType.PRIVATE == "private" is False. Comparing the raw enum against
    the literal would reject every real message in production.
    """
    assert isinstance(ChatType.PRIVATE, str) is False
    assert (ChatType.PRIVATE == "private") is False
    assert should_reply(make_message(chat_type=ChatType.PRIVATE), s, ADMIN, 0.0).reply is True


def test_enum_like_chat_type_with_private_value_is_answered(s, make_message):
    """Any enum-like object whose .value is "private" is accepted."""
    message = make_message(chat_type=SimpleNamespace(value="private"))
    assert should_reply(message, s, ADMIN, 0.0).reply is True


def test_real_chat_type_non_private_enum_is_rejected(s, make_message):
    for chat_type in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
        decision = should_reply(make_message(chat_type=chat_type), s, ADMIN, 0.0)
        assert decision.reply is False
        assert decision.reason == "not a private chat"


def test_group_is_rejected(s, make_message):
    assert should_reply(make_message(chat_type="group"), s, ADMIN, 0.0).reply is False


def test_supergroup_is_rejected(s, make_message):
    assert should_reply(make_message(chat_type="supergroup"), s, ADMIN, 0.0).reply is False


def test_channel_is_rejected(s, make_message):
    assert should_reply(make_message(chat_type="channel"), s, ADMIN, 0.0).reply is False


def test_missing_chat_type_is_rejected(s):
    """A message whose .chat has no .type must not raise."""
    message = SimpleNamespace(chat=SimpleNamespace(), from_user=SimpleNamespace(id=1))
    assert should_reply(message, s, ADMIN, 0.0).reason == "not a private chat"


# ---------- duck typing ----------

def test_message_without_text_or_outgoing_attributes_does_not_raise(s, make_message):
    """getattr defaults must absorb a bare object, not raise AttributeError.

    A message with no .text has no text content, so rule 6 rejects it. The
    point is that getattr supplies None and the predicate returns a Decision
    rather than exploding.
    """
    decision = should_reply(make_message(bare=True), s, ADMIN, 0.0)
    assert decision.reply is False
    assert decision.reason == "no text content"


def test_message_without_outgoing_attribute_is_answered(s):
    """Text present, .outgoing absent: eligible via the getattr default."""
    message = SimpleNamespace(
        chat=SimpleNamespace(type="private"),
        from_user=SimpleNamespace(id=1, is_bot=False),
        text="hello",
    )
    decision = should_reply(message, s, ADMIN, 0.0)
    assert decision.reply is True
    assert decision.reason == "eligible"


def test_whitespace_only_text_is_rejected(s, make_message):
    decision = should_reply(make_message(text="   "), s, ADMIN, 0.0)
    assert decision.reply is False
    assert decision.reason == "no text content"


# ---------- individual rules ----------

def test_bot_sender_is_rejected(s, make_message):
    assert should_reply(make_message(is_bot=True), s, ADMIN, 0.0).reply is False


def test_admin_is_rejected(s, make_message):
    assert should_reply(make_message(user_id=ADMIN), s, ADMIN, 0.0).reply is False


def test_blacklisted_user_is_rejected(s, make_message):
    s.add_to_blacklist(7)
    assert should_reply(make_message(user_id=7), s, ADMIN, 0.0).reply is False


def test_missing_from_user_is_rejected(s, make_message):
    assert should_reply(make_message(_sender_set=False), s, ADMIN, 0.0).reply is False


def test_empty_text_is_rejected(s, make_message):
    assert should_reply(make_message(text=""), s, ADMIN, 0.0).reply is False


def test_none_text_is_rejected(s, make_message):
    assert should_reply(make_message(text=None), s, ADMIN, 0.0).reply is False


def test_outgoing_is_rejected(s, make_message):
    assert should_reply(make_message(outgoing=True), s, ADMIN, 0.0).reply is False


def test_disabled_secretary_rejects_everything(s, make_message):
    s.set_enabled(False)
    assert should_reply(make_message(), s, ADMIN, 0.0).reply is False


def test_cooldown_exhausted_is_rejected(s, make_message):
    s.record_reply(1, now=0.0)
    assert should_reply(make_message(user_id=1), s, ADMIN, 1.0).reply is False


# ---------- reason strings, pinned exactly ----------

def test_reason_string_per_rule(s, make_message):
    """Pin every reason string. These land in a downstream log line, so a
    wrong or reworded string is a real regression, not a cosmetic one.
    """
    disabled = State(os.path.join(tempfile.mkdtemp(), "state.json"), cooldown_seconds=30)
    disabled.set_enabled(False)

    blacklisted = State(os.path.join(tempfile.mkdtemp(), "state.json"), cooldown_seconds=30)
    blacklisted.add_to_blacklist(7)

    cooled = State(os.path.join(tempfile.mkdtemp(), "state.json"), cooldown_seconds=30)
    cooled.record_reply(1, now=0.0)

    cases = [
        (make_message(chat_type="group"), s, 0.0, False, "not a private chat"),
        (make_message(chat_type=ChatType.SUPERGROUP), s, 0.0, False, "not a private chat"),
        (make_message(_sender_set=False), s, 0.0, False,
         "no sender (channel post or anonymous admin)"),
        (make_message(is_bot=True), s, 0.0, False, "sender is a bot"),
        (make_message(user_id=ADMIN), s, 0.0, False, "sender is the admin"),
        (make_message(user_id=7), blacklisted, 0.0, False, "sender is blacklisted"),
        (make_message(text=""), s, 0.0, False, "no text content"),
        (make_message(text=None), s, 0.0, False, "no text content"),
        (make_message(text="  \n "), s, 0.0, False, "no text content"),
        (make_message(outgoing=True), s, 0.0, False, "outgoing message"),
        (make_message(), disabled, 0.0, False, "secretary is disabled"),
        (make_message(user_id=1), cooled, 1.0, False, "per-user cooldown"),
        (make_message(), s, 0.0, True, "eligible"),
    ]
    for message, state, now, reply, reason in cases:
        decision = should_reply(message, state, ADMIN, now)
        assert (decision.reply, decision.reason) == (reply, reason)


def test_decision_always_carries_a_reason(s, make_message):
    for msg in (
        make_message(chat_type="group"),
        make_message(is_bot=True),
        make_message(user_id=ADMIN),
        make_message(outgoing=True),
        make_message(),
    ):
        assert should_reply(msg, s, ADMIN, 0.0).reason


# ---------- rule order, pinned by conflict ----------

def test_bot_sender_outranks_disabled_secretary(s, make_message):
    """Order is not cosmetic: it decides which reason a skipped message logs.

    A disabled secretary and a bot sender are both true at once here. Bot
    check is rule 3 and disabled is rule 8, so the log must say the sender is
    a bot. Hoisting the disabled check -- the cheapest possible "optimisation"
    -- would silently relabel every skip as "secretary is disabled" and hide
    the actual cause.
    """
    s.set_enabled(False)
    decision = should_reply(make_message(is_bot=True), s, ADMIN, 0.0)
    assert decision.reply is False
    assert decision.reason == "sender is a bot"


def test_admin_outranks_disabled_secretary(s, make_message):
    """Rule 4 beats rule 8. The admin exclusion is the safety property that
    stops the operator being answered by their own assistant, so it must be
    reported as such and not masked by a generic disabled skip."""
    s.set_enabled(False)
    decision = should_reply(make_message(user_id=ADMIN), s, ADMIN, 0.0)
    assert decision.reply is False
    assert decision.reason == "sender is the admin"


# ---------- purity ----------
#
# should_reply is pure for every REJECTING path: a refused message must leave
# State exactly as it found it, on every one of rules 1 through 9. The
# ACCEPTING path is the deliberate exception -- rule 9 reserves the cooldown
# slot so two messages from one sender cannot both be answered inside the
# window -- and that is pinned separately, in
# test_reservation_happens_exactly_when_the_message_is_accepted, and
# end-to-end in tests/test_reservation_race.py.

def _snapshot(state):
    """Everything observable about a State, minus the unpicklable lock."""
    return copy.deepcopy({k: v for k, v in state.__dict__.items() if k != "_lock"})


def test_should_reply_has_no_side_effects_when_it_rejects(s, make_message):
    """One message per rule, so every branch is exercised, not just the last.

    A rejected message must leave State untouched, and must not mutate the
    message or the sender it was handed. This includes the cooldown rejection:
    asking to reserve and being told the slot is taken writes nothing, so even
    the refusing branch of the one mutating rule is side-effect free.
    """
    disabled = State(os.path.join(tempfile.mkdtemp(), "state.json"), cooldown_seconds=30)
    disabled.set_enabled(False)

    blacklisted = State(os.path.join(tempfile.mkdtemp(), "state.json"), cooldown_seconds=30)
    blacklisted.add_to_blacklist(7)

    cooled = State(os.path.join(tempfile.mkdtemp(), "state.json"), cooldown_seconds=30)
    cooled.record_reply(1, now=0.0)

    cases = [
        (make_message(chat_type="group"), s, 0.0, False),
        (make_message(chat_type=ChatType.GROUP), s, 0.0, False),
        (make_message(_sender_set=False), s, 0.0, False),
        (make_message(is_bot=True), s, 0.0, False),
        (make_message(user_id=ADMIN), s, 0.0, False),
        (make_message(user_id=7), blacklisted, 0.0, False),
        (make_message(text=""), s, 0.0, False),
        (make_message(text="   "), s, 0.0, False),
        (make_message(outgoing=True), s, 0.0, False),
        (make_message(bare=True), s, 0.0, False),
        (make_message(), disabled, 0.0, False),
        (make_message(user_id=1), cooled, 1.0, False),
    ]

    for message, state, now, expected_reply in cases:
        predicate = partial(should_reply, message=message, state=state,
                            admin_user_id=ADMIN, now=now)
        state_before = _snapshot(state)
        message_before = copy.deepcopy(message)
        sender_before = copy.deepcopy(getattr(message, "from_user", None))

        for _ in range(20):
            assert predicate().reply is expected_reply

        assert _snapshot(state) == state_before, "should_reply mutated state"
        assert copy.deepcopy(message) == message_before, "should_reply mutated message"
        assert copy.deepcopy(getattr(message, "from_user", None)) == sender_before, \
            "should_reply mutated sender"


def test_reservation_happens_exactly_when_the_message_is_accepted(s, make_message):
    """The one mutation the predicate is allowed, stated as a contract.

    Accepted: the slot is claimed, so a second message inside the window is
    refused. Rejected: the slot is untouched and still claimable by the very
    next attempt, so a rejected message is never a user's loss.
    """
    accepted = should_reply(make_message(user_id=1), s, ADMIN, 0.0)
    assert accepted.reply is True
    assert s.allow_reply(1, now=0.0) is False
    assert should_reply(make_message(user_id=1), s, ADMIN, 0.0).reply is False
    assert s.allow_reply(1, now=30.0) is True

