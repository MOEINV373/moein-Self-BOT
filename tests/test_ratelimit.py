def test_record_after_allow_is_the_only_ordering_that_burns_a_slot(flooded):
    s, clock = flooded
    assert s.allow_reply(1, now=clock["now"]) is True
    assert s.allow_reply(1, now=clock["now"]) is True  # checking twice is free
    s.record_reply(1, now=clock["now"])
    assert s.allow_reply(1, now=clock["now"]) is False  # now it is spent


def test_failed_send_does_not_burn_the_slot(flooded):
    """The property that motivates splitting the call: if record_reply is never
    reached because the reply failed, the user is not penalized."""
    s, clock = flooded
    assert s.allow_reply(1, now=clock["now"]) is True
    # ... suppose the LLM call raises and the pipeline never calls record_reply ...
    assert s.allow_reply(1, now=clock["now"]) is True


def test_rechecking_just_before_expiry_still_blocks(flooded):
    s, clock = flooded
    s.record_reply(1, now=clock["now"])
    clock["now"] = 29.999
    assert s.allow_reply(1, now=clock["now"]) is False
    clock["now"] = 30.0
    assert s.allow_reply(1, now=clock["now"]) is True


def test_record_reply_overwrites_a_stale_timestamp(flooded):
    s, clock = flooded
    s.record_reply(1, now=clock["now"])
    clock["now"] = 100.0
    s.record_reply(1, now=clock["now"])
    clock["now"] = 110.0
    assert s.allow_reply(1, now=clock["now"]) is False
    clock["now"] = 130.0
    assert s.allow_reply(1, now=clock["now"]) is True


def test_cooldown_does_not_survive_a_restart(tmp_path):
    """Cooldowns are in-memory, so a restart clears them. This test pins that
    intentional behavior so nobody 'fixes' it into persistence by accident."""
    from state import State

    path = tmp_path / "state.json"
    first = State(path, cooldown_seconds=30)
    first.record_reply(1, now=0.0)
    second = State(path, cooldown_seconds=30)
    assert second.allow_reply(1, now=1.0) is True
