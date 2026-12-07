import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def state(tmp_path):
    """A State bound to a tmp file, so tests never touch the real state.json."""
    from state import State

    return State(tmp_path / "state.json", cooldown_seconds=30)


@pytest.fixture
def flooded(tmp_path):
    """A State plus a mutable clock, for cooldown tests."""
    from state import State

    s = State(tmp_path / "state.json", cooldown_seconds=30)
    clock = {"now": 0.0}
    yield s, clock


@pytest.fixture
def cfg():
    """A Config with test-safe values. No .env file is read."""
    from config import Config

    return Config(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        admin_user_id=999,
        worker_url="https://example.workers.dev/chat",
        bearer_token="s3cret",
        min_typing_delay=3,
        max_typing_delay=7,
        cooldown_seconds=30,
        max_concurrent=5,
        session_name="secretary",
    )


@pytest.fixture
def make_message():
    """Build a duck-typed message. Only the attributes should_reply touches.

    `_sender_set` exists because `from_user=None` is ambiguous: it could mean
    "not supplied, use the default" or "supplied as None, i.e. no sender at
    all". Tests for the channel-post branch need the second meaning.

    `chat_type` is used verbatim, so a real `ChatType.PRIVATE` (or any
    enum-like object with a `.value`) can be passed straight through.
    `bare=True` builds a message with only `.chat` and `.from_user`, for
    checking that a missing `.text`/`.outgoing` does not raise.
    """
    from types import SimpleNamespace

    def _make(
        *,
        user_id=1,
        chat_type="private",
        is_bot=False,
        text="hello",
        outgoing=False,
        from_user=None,
        _sender_set=True,
        bare=False,
    ):
        if _sender_set:
            if from_user is None:
                from_user = SimpleNamespace(id=user_id, is_bot=is_bot)
        else:
            from_user = None
        message = SimpleNamespace()
        message.chat = SimpleNamespace(type=chat_type)
        message.from_user = from_user
        if not bare:
            message.text = text
            message.outgoing = outgoing
        return message

    return _make
