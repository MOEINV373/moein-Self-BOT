"""The string-session branch of the client builder.

`build_client` picks between two storage backends on whether
TELEGRAM_STRING_SESSION is set. The decision is what matters here, not the
client: constructing a real Client would open no connection but does read
the environment, so the assertions below stay on the kwargs it was handed.
"""

import pytest

import main
from config import Config


def make_cfg(**overrides):
    values = dict(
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
        telegram_string_session="",
    )
    values.update(overrides)
    return Config(**values)


def test_string_session_takes_precedence_over_the_file(monkeypatch):
    """The string wins whenever it is set, and no workdir is requested.

    Requesting a workdir as well would make Pyrogram consider the file path
    at all, which is the mistake this branch exists to avoid.
    """
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(main, "Client", FakeClient)
    main.build_client(make_cfg(telegram_string_session="AgACAgEAAxk"))

    assert captured["session_string"] == "AgACAgEAAxk"
    assert "workdir" not in captured


def test_absent_string_session_falls_back_to_the_file(monkeypatch, tmp_path):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(main, "Client", FakeClient)
    monkeypatch.setattr(main, "APP_DIR", tmp_path)
    main.build_client(make_cfg())

    assert "session_string" not in captured
    assert captured["workdir"] == str(tmp_path)


def test_blank_string_session_is_treated_as_absent(monkeypatch, tmp_path):
    """Whitespace must not select the in-memory backend.

    A blank value in a Koyeb variable is an easy mistake, and selecting the
    in-memory branch with an empty string would fail at Pyrogram's struct
    unpack with an error that names neither the cause nor the fix.
    """
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(main, "Client", FakeClient)
    monkeypatch.setattr(main, "APP_DIR", tmp_path)
    main.build_client(make_cfg(telegram_string_session="   "))

    assert "session_string" not in captured
    assert captured["workdir"] == str(tmp_path)


def test_either_branch_carries_the_same_credentials(monkeypatch, tmp_path):
    """api_id, api_hash and name must not depend on which branch is taken."""
    seen = []

    class FakeClient:
        def __init__(self, **kwargs):
            seen.append(kwargs)

    monkeypatch.setattr(main, "Client", FakeClient)
    monkeypatch.setattr(main, "APP_DIR", tmp_path)

    main.build_client(make_cfg(telegram_string_session="AgACAgEAAxk"))
    main.build_client(make_cfg())

    for kwargs in seen:
        assert kwargs["api_id"] == 12345
        assert kwargs["api_hash"] == "0123456789abcdef0123456789abcdef"
        assert kwargs["name"] == "secretary"
