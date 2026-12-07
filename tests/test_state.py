import json
import os
from pathlib import Path

import pytest

from state import State


def test_defaults_when_file_absent(state):
    assert state.is_enabled() is True
    assert state.blacklist_ids() == []


def test_persists_and_reloads(tmp_path):
    path = tmp_path / "state.json"
    first = State(path)
    first.set_enabled(False)
    first.add_to_blacklist(42)

    second = State(path)
    assert second.is_enabled() is False
    assert second.is_blacklisted(42) is True


def test_write_leaves_no_temp_file(tmp_path):
    path = tmp_path / "state.json"
    s = State(path)
    s.set_enabled(False)
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != "state.json"]
    assert leftovers == []


def test_a_failed_write_leaves_the_previous_file_intact(tmp_path, monkeypatch):
    """The real atomicity property: a write that dies mid-flight must not
    damage what is already on disk, and must not leave a temp file behind.
    Monkeypatching os.replace to fail is the only way to observe this from
    outside; a plain in-place write would corrupt the file here."""
    path = tmp_path / "state.json"
    s = State(path)
    s.add_to_blacklist(7)
    good = path.read_bytes()

    def boom(src, dst):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr("state.os.replace", boom)
    s.set_enabled(False)

    assert path.read_bytes() == good
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_saved_file_is_readable_json(tmp_path):
    path = tmp_path / "state.json"
    s = State(path)
    s.add_to_blacklist(7)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"enabled": True, "blacklist": [7]}


def test_corrupt_file_falls_back_to_defaults(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not valid json", encoding="utf-8")
    s = State(path)
    assert s.is_enabled() is True
    assert s.blacklist_ids() == []


@pytest.mark.parametrize(
    "raw",
    ["null", "[]", '"hello"', "5", "true", "3.5"],
    ids=["null", "list", "string", "int", "bool", "float"],
)
def test_non_object_root_falls_back_to_defaults(tmp_path, raw):
    """A state file holding valid JSON that is not an object must not stop
    startup. A truncated or tool-written file can easily look like this."""
    path = tmp_path / "state.json"
    path.write_text(raw, encoding="utf-8")
    s = State(path)
    assert s.is_enabled() is True
    assert s.blacklist_ids() == []


def test_non_integer_blacklist_entry_is_skipped(tmp_path):
    """One stray value costs that id, not the whole file and not startup."""
    path = tmp_path / "state.json"
    path.write_text('{"enabled": false, "blacklist": [1, "abc", 3]}', encoding="utf-8")
    s = State(path)
    assert s.is_enabled() is False
    assert s.blacklist_ids() == [1, 3]


def test_add_blacklist_is_idempotent(state):
    assert state.add_to_blacklist(5) is True
    assert state.add_to_blacklist(5) is False
    assert state.blacklist_ids() == [5]


def test_remove_blacklist_reports_absence(state):
    state.add_to_blacklist(5)
    assert state.remove_from_blacklist(5) is True
    assert state.remove_from_blacklist(5) is False


# ---------- failed writes are visible, but never fatal ----------

def test_last_save_ok_is_true_before_any_write(tmp_path):
    """A fresh State has attempted no write, so it has no failure to report."""
    assert State(tmp_path / "state.json").last_save_ok() is True


@pytest.mark.parametrize(
    "mutate, expect_enabled, expect_ids",
    [
        pytest.param(lambda s: s.set_enabled(False), False, [], id="set_enabled"),
        pytest.param(lambda s: s.add_to_blacklist(5), True, [5], id="add_to_blacklist"),
        pytest.param(
            lambda s: (s.add_to_blacklist(5), s.remove_from_blacklist(5)),
            True,
            [],
            id="remove_from_blacklist",
        ),
    ],
)
def test_a_failed_write_is_reported_but_still_applies(
    tmp_path, monkeypatch, mutate, expect_enabled, expect_ids
):
    """The fix for the false "Added: <id>" confirmation.

    A failed write must not raise and must not roll back the in-memory
    change -- the bot keeps running either way. What it must do is stop
    claiming the change was persisted, which is what last_save_ok is for.
    """
    def boom(src, dst):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr("state.os.replace", boom)
    s = State(tmp_path / "state.json")

    mutate(s)  # must not raise

    assert s.last_save_ok() is False
    # The in-memory change took effect regardless of the disk failure.
    assert s.is_enabled() is expect_enabled
    assert s.blacklist_ids() == expect_ids


def test_a_failed_write_leaves_nothing_on_disk(tmp_path, monkeypatch):
    """No temp file and no state file: the write died before it landed."""
    def boom(src, dst):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr("state.os.replace", boom)
    s = State(tmp_path / "state.json")
    s.add_to_blacklist(5)

    assert s.last_save_ok() is False
    assert list(tmp_path.iterdir()) == []


def test_a_failed_write_survives_its_own_failed_cleanup(tmp_path, monkeypatch):
    """The cleanup must not raise.

    Both the replace and the unlink have to fail to reach this: a filesystem
    that refuses the replace (read-only mount, full disk, permissions) may
    equally refuse the unlink. Before the fix that second OSError escaped
    _save, then the mutator, then handle_admin -- a disk error taking down a
    process that is required to keep running. The leftover .tmp is inert: the
    next write truncates and reuses the same name.
    """
    def boom_replace(src, dst):
        raise OSError("replace denied")

    def boom_unlink(self, *args, **kwargs):
        raise OSError("unlink denied")

    monkeypatch.setattr("state.os.replace", boom_replace)
    monkeypatch.setattr(Path, "unlink", boom_unlink)
    s = State(tmp_path / "state.json")

    # Must not raise.
    assert s.add_to_blacklist(5) is True
    assert s.set_enabled(False) is None

    assert s.last_save_ok() is False
    # The in-memory change is still live, so the bot keeps enforcing it.
    assert s.is_blacklisted(5) is True
    assert s.is_enabled() is False


def test_last_save_ok_recovers_after_a_later_write_succeeds(tmp_path, monkeypatch):
    """A transient disk problem must not mark every later command as unsaved."""
    path = tmp_path / "state.json"
    real_replace = os.replace
    fail = {"on": True}

    def flaky(src, dst):
        if fail["on"]:
            raise OSError("simulated crash before rename")
        real_replace(src, dst)

    monkeypatch.setattr("state.os.replace", flaky)
    s = State(path)
    s.add_to_blacklist(5)
    assert s.last_save_ok() is False

    fail["on"] = False
    s.add_to_blacklist(6)

    assert s.last_save_ok() is True
    # The recovery write serialises the whole in-memory set, so the id from the
    # failed write is captured too -- it was never lost, only never persisted.
    assert State(path).blacklist_ids() == [5, 6]


def test_a_no_op_does_not_touch_the_save_flag(tmp_path, monkeypatch):
    """A no-op attempts no write, so it must leave last_save_ok exactly as it
    found it. The flag is only observable after a failure, so the disk has to
    be broken first -- otherwise this test cannot fail.

    A no-op that cleared the flag would report a clean success for a write that
    never happened; one that invented a failure would alarm over nothing.
    """
    def boom(src, dst):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr("state.os.replace", boom)
    s = State(tmp_path / "state.json")
    s.add_to_blacklist(5)
    assert s.last_save_ok() is False

    # Both no-ops: re-add a present id, remove an absent one. Neither writes.
    assert s.add_to_blacklist(5) is False
    assert s.remove_from_blacklist(99) is False

    assert s.last_save_ok() is False, "a no-op must leave the flag untouched"
    assert s.blacklist_ids() == [5]


def test_cooldown_blocks_second_call_inside_window(flooded):
    s, clock = flooded
    assert s.allow_reply(1, now=clock["now"]) is True
    s.record_reply(1, now=clock["now"])
    clock["now"] = 29.9
    assert s.allow_reply(1, now=clock["now"]) is False


def test_cooldown_expires_after_window(flooded):
    s, clock = flooded
    s.record_reply(1, now=clock["now"])
    clock["now"] = 30.0
    assert s.allow_reply(1, now=clock["now"]) is True


def test_cooldown_is_per_user(flooded):
    s, clock = flooded
    s.record_reply(1, now=clock["now"])
    clock["now"] = 1.0
    assert s.allow_reply(2, now=clock["now"]) is True
    # user 1 is still inside their own window: a global cooldown keyed on
    # nothing would let this through.
    assert s.allow_reply(1, now=clock["now"]) is False


def test_allow_reply_does_not_consume_the_slot(flooded):
    s, clock = flooded
    for _ in range(50):
        assert s.allow_reply(1, now=clock["now"]) is True
    s.record_reply(1, now=clock["now"])
    assert s.allow_reply(1, now=clock["now"]) is False


def test_stale_cooldowns_are_pruned(flooded):
    s, clock = flooded
    for uid in range(100):
        s.record_reply(uid, now=clock["now"])
    clock["now"] = 1000.0
    assert s.prune(now=clock["now"]) == 100
    assert s.prune(now=clock["now"]) == 0


def test_in_flight_counter_tracks_begin_and_end(state):
    assert state.in_flight() == 0
    state.begin_in_flight()
    state.begin_in_flight()
    assert state.in_flight() == 2
    state.end_in_flight()
    assert state.in_flight() == 1
    state.end_in_flight()
    assert state.in_flight() == 0


def test_in_flight_never_goes_negative(state):
    state.end_in_flight()
    assert state.in_flight() == 0
