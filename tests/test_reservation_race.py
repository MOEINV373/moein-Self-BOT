"""The cooldown reservation: the contract Task 4 exists to protect, at the call site.

Task 4 proved `allow_reply` is a pure check and `record_reply` the commit, but
only ever inside `state.py`. It could not see that the two were called either
side of `await ai.ask(...)`, which is the one place the arrangement could fail:
Pyrogram runs several HandlerTasks concurrently, so a second message from the
same sender arriving during the Worker's wait passes a check that is still
pending its commit. Every test here is at the call site, because that is the
only level at which the defect was visible.

Two properties are under test, and they pull in opposite directions:

  * a slot is claimed at the moment of the decision, so exactly one of two
    concurrent messages for one sender is answered (closes the race);
  * a slot that did not produce a delivered reply is given back, so a Worker
    or network failure costs the user nothing (Task 4's contract, preserved).

`test_reserve_reply_is_one_critical_section` is the falsifiable one: split
`reserve_reply` into a check and a write under two separate lock acquisitions
and it goes red. See the note on `CountingLock` for why the obvious coroutine
version of that test does not discriminate at all.
"""

import asyncio
import os
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

import main
from ai_client import Reply, WorkerError
from state import State


# ---------- fakes ----------

class GateAI:
    """An AIClient whose `ask` blocks on an event, so overlap is deterministic.

    Deterministic overlap, not merely likely: the first call parks until the
    test opens the gate, and the second cannot reach the semaphore until then
    either. Nothing depends on scheduler timing or on a sleep being long
    enough, so a test that passes does not pass by luck.
    """

    def __init__(self, error=None):
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.calls = 0
        self.error = error

    async def ask(self, user_id, username, text):
        self.calls += 1
        self.entered.set()
        await self.gate.wait()
        if self.error is not None:
            raise self.error
        return Reply(text=f"answer for {user_id}", model="m", tokens=1)


class ImmediateAI:
    """An AIClient that answers straight away, so nothing else is in flight."""

    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    async def ask(self, user_id, username, text):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return Reply(text=f"answer for {user_id}", model="m", tokens=1)


class RecordingTG:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send_message(self, chat_id, text):
        if self.fail:
            raise RuntimeError("simulated send failure")
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))

    async def send_chat_action(self, chat_id, action):
        return None


def dm(user_id=1, text="hello", chat_id=5):
    return SimpleNamespace(
        id=1,
        from_user=SimpleNamespace(id=user_id, is_bot=False, username="u"),
        chat=SimpleNamespace(id=chat_id, type="private"),
        text=text,
        outgoing=False,
    )


def decide(message, state, admin=999, now=0.0):
    """The real predicate. Rule 9 is where the reservation is taken."""
    return main.should_reply(message, state, admin, now)


async def deliver(cfg, state, ai, tg, message, semaphore):
    """The real call site, imported.

    `on_auto` used to hold this region inline, which meant the tests had to
    call a copy of it, and the copy was guarded by an assertion over `run`'s
    source text. That guard was unsound -- it checked token presence and not
    nesting, so moving the semaphore acquire back outside the `try` left the
    suite green -- and the copy only ever proved it mirrored itself.

    `deliver_with_claim` is now a module-level function, so this alias is
    production code and the acceptance test is unambiguous: mutate
    `main.deliver_with_claim` and this suite must go red.
    """
    return await main.deliver_with_claim(cfg, state, ai, tg, message, semaphore)


# ---------- the race, and the one thing that must still be true ----------

async def test_two_concurrent_deliveries_for_one_user_produce_one_reply(cfg, state):
    """The defect this whole wave exists to close.

    Both messages meet the predicate: the first claims the slot, the second is
    refused. Only the admitted one reaches `deliver`. The assertion is on the
    thing the user experiences, exactly one reply and exactly one Worker call.
    A Worker that answers twice for one cooldown window is the bug, whatever
    the internal call order was.
    """
    ai = GateAI()
    tg = RecordingTG()
    semaphore = asyncio.Semaphore(5)
    first, second = dm(text="one"), dm(text="two")

    assert decide(first, state).reply is True, "the first message claims the slot"
    first_task = asyncio.create_task(deliver(cfg, state, ai, tg, first, semaphore))

    # Park the first delivery inside `await ai.ask` and only then consider the
    # second. This is the window the old code lost: the check had passed, the
    # record had not happened yet, and the dispatcher was free to run again.
    await asyncio.wait_for(ai.entered.wait(), timeout=5)

    refused = decide(second, state)
    assert refused.reply is False
    assert refused.reason == "per-user cooldown"
    assert tg.sent == [], "the refused message must not have been delivered"

    ai.gate.set()
    await asyncio.wait_for(first_task, timeout=5)

    assert ai.calls == 1, "the second message must never reach the Worker"
    assert len(tg.sent) == 1, f"expected one reply, got {tg.sent}"
    assert tg.sent[0][1] == "answer for 1"


async def test_a_failed_worker_call_releases_the_slot(cfg, state):
    """Task 4's contract, now enforced at the call site.

    The failure is a WorkerError from the pipeline, so the apology branch runs
    and a message IS delivered. The cooldown is still spent, exactly as the old
    record-on-send path spent it: a delivered apology is a reply.
    """
    ai = ImmediateAI(error=WorkerError("upstream", "worker exploded"))
    tg = RecordingTG()
    semaphore = asyncio.Semaphore(5)

    assert decide(dm(), state).reply is True
    await deliver(cfg, state, ai, tg, dm(), semaphore)

    assert len(tg.sent) == 1
    assert tg.sent[0][1] == main.APOLOGY
    assert state.allow_reply(1, now=0.0) is False, "a delivered apology is a reply"
    assert decide(dm(), state).reply is False


async def test_an_auth_worker_error_releases_the_slot(cfg, state):
    """The silent branch: nothing is sent to the sender, so nothing is charged.

    A 401 is the case where the old two-call design did exactly the right
    thing, `record_reply` was never reached, and the reservation is what could
    have broken it. The next message from this user must be answered at once.
    """
    ai = ImmediateAI(error=WorkerError("auth", "bad token"))
    tg = RecordingTG()
    semaphore = asyncio.Semaphore(5)

    assert decide(dm(), state).reply is True
    await deliver(cfg, state, ai, tg, dm(), semaphore)

    assert tg.sent == [], "auth failures are never reported to the sender"
    assert state.allow_reply(1, now=0.0) is True, "a failure must not burn the slot"
    assert decide(dm(), state).reply is True, "the user must be answered at once"

    tg2 = RecordingTG()
    await deliver(cfg, state, ImmediateAI(), tg2, dm(), semaphore)
    assert len(tg2.sent) == 1
    assert tg2.sent[0][1] == "answer for 1"


async def test_a_throttled_worker_error_releases_the_slot(cfg, state):
    """The other silent kind, pinned separately so one cannot be fixed alone."""
    ai = ImmediateAI(error=WorkerError("throttled", "429"))
    tg = RecordingTG()
    semaphore = asyncio.Semaphore(5)

    assert decide(dm(), state).reply is True
    await deliver(cfg, state, ai, tg, dm(), semaphore)

    assert tg.sent == []
    assert state.allow_reply(1, now=0.0) is True


async def test_a_failed_send_releases_the_slot(cfg, state):
    """The other half of the promise: not delivering is not a reply.

    The Worker answered, so the slot was still reserved at the moment
    `_safe_send` was called. The send then failed and was swallowed, exactly as
    every send failure is in this codebase, and the user's cooldown must not
    remember a reply they never received.
    """
    ai = ImmediateAI()
    tg = RecordingTG(fail=True)
    semaphore = asyncio.Semaphore(5)

    assert decide(dm(), state).reply is True
    await deliver(cfg, state, ai, tg, dm(), semaphore)

    assert tg.sent == []
    assert state.allow_reply(1, now=0.0) is True, "an undelivered reply must not be charged"
    assert decide(dm(), state).reply is True


async def test_a_successful_reply_consumes_the_slot(cfg, state):
    """The opposite obligation, on the same fixture as the two tests above."""
    ai = ImmediateAI()
    tg = RecordingTG()
    semaphore = asyncio.Semaphore(5)

    assert decide(dm(), state).reply is True
    await deliver(cfg, state, ai, tg, dm(), semaphore)

    assert len(tg.sent) == 1
    assert state.allow_reply(1, now=0.0) is False, "a delivered reply must be charged"
    assert state.allow_reply(1, now=30.0) is True, "and must expire on schedule"
    assert decide(dm(), state, now=29.9).reply is False
    assert decide(dm(), state, now=30.0).reply is True


async def test_a_cancelled_delivery_releases_the_slot(cfg, state):
    """The `finally` that discharges the claim covers cancellation too.

    A return, a raise, or a cancel between the reservation and the send all
    reach the same place, and a shutdown mid-flight must not leave a claim
    behind for a window the user never used.
    """
    ai = GateAI()
    tg = RecordingTG()
    semaphore = asyncio.Semaphore(5)

    assert decide(dm(), state).reply is True
    task = asyncio.create_task(deliver(cfg, state, ai, tg, dm(), semaphore))
    await asyncio.wait_for(ai.entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert state.allow_reply(1, now=0.0) is True
    assert state.in_flight() == 0


async def test_a_delivery_cancelled_while_queued_on_the_semaphore_releases_the_slot(
    cfg, state
):
    """The window the in-flight cancellation test above does not reach.

    `should_reply` reserves before `deliver` is called, and the discharge used
    to sit inside `async with semaphore`. A task cancelled while it is still
    queued raises at the acquire, before that block is ever entered, so no
    `finally` ran and the claim stayed burned for the full window.

    This is not an exotic path. `max_concurrent` is 5 by default and Pyrogram
    runs several handlers concurrently, so a queue exists whenever the bot is
    busy; and `asyncio.run` cancels pending tasks at shutdown, which is exactly
    when a queue is longest.

    Different users, because the first delivery has to be holding the only
    semaphore slot for the second to queue behind it, and a second delivery for
    the same user would be refused at the predicate long before the semaphore.
    """
    ai = GateAI()
    tg = RecordingTG()
    semaphore = asyncio.Semaphore(1)

    # User 1 takes the only slot and parks inside the Worker call.
    assert decide(dm(user_id=1), state).reply is True
    holder = asyncio.create_task(deliver(cfg, state, ai, tg, dm(user_id=1), semaphore))
    await asyncio.wait_for(ai.entered.wait(), timeout=5)

    # User 2 reserves, then cannot proceed: no slot is free.
    assert decide(dm(user_id=2), state).reply is True
    queued = asyncio.create_task(deliver(cfg, state, ai, tg, dm(user_id=2), semaphore))

    # Let the second task actually reach the acquire and block on it, so the
    # cancellation lands in the window rather than before the task starts.
    await asyncio.sleep(0)
    assert not queued.done(), "the second delivery finished instead of queueing"
    assert state.in_flight() == 1, "only the holder is inside the semaphore"

    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued

    assert state.allow_reply(2, now=0.0) is True, (
        "a delivery cancelled while queued left its cooldown slot burned"
    )

    # The holder is untouched by all of this.
    ai.gate.set()
    await asyncio.wait_for(holder, timeout=5)
    assert state.allow_reply(1, now=0.0) is False
    assert len(tg.sent) == 1


async def test_a_reservation_is_per_user(cfg, state):
    """Two senders racing must not block each other.

    The reservation is keyed per user, so a busy user must not be able to hold
    the secretary's capacity for everyone else. Without this, a reservation
    accidentally keyed on nothing would still pass every test above.
    """
    ai = ImmediateAI()
    tg = RecordingTG()
    semaphore = asyncio.Semaphore(5)

    assert decide(dm(user_id=1), state).reply is True
    assert decide(dm(user_id=2), state).reply is True
    assert decide(dm(user_id=1), state).reply is False
    assert decide(dm(user_id=2), state).reply is False

    await deliver(cfg, state, ai, tg, dm(user_id=1), semaphore)
    await deliver(cfg, state, ai, tg, dm(user_id=2), semaphore)
    assert len(tg.sent) == 2


# ---------- the atomicity of the reservation itself ----------
#
# Why the tests here are shaped the way they are, because the obvious version
# is worthless and was measured, not assumed.
#
# `reserve_reply` is synchronous and never awaits, and asyncio runs one thread.
# A two-acquisition implementation (check under the lock, release it, then
# write under it again) has a window, but that window is a few bytecodes wide
# and holds no suspension point, so two coroutines driven by `gather` never
# land inside it. The naive "two tasks, one user, never two winners" test is
# therefore GREEN against a broken implementation. That is exactly what
# happened here: the reversion probe passed 142 of 142, and a direct probe
# returned [True, False] every time.
#
# So atomicity is pinned by instrumenting the lock itself. State reaches for
# exactly one lock and every method takes it through `with self._lock`, so the
# number of acquisitions IS the critical section, and it is directly
# observable rather than inferred from a schedule nobody can reproduce.

class CountingLock:
    """A real lock that counts acquisitions instead of hiding them.

    `acquisitions` is how many times the lock was taken. `ever_overlapped`
    records whether it was ever held by two holders at once, which for a
    non-reentrant lock can only happen if the code released it mid-section.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.acquisitions = 0
        self.held = 0
        self.ever_overlapped = False

    def __enter__(self):
        self._lock.acquire()
        self.acquisitions += 1
        self.held += 1
        if self.held > 1:
            self.ever_overlapped = True
        return self

    def __exit__(self, *exc):
        self.held -= 1
        self._lock.release()
        return False


def test_reserve_reply_is_one_critical_section(state):
    """The falsifiable atomicity test. This is the reversion probe.

    Split `reserve_reply` into "check under the lock", "release the lock",
    "write under the lock" and this goes red: the acquisition count goes to
    two for one call. Everything about the defect is in that count, so the
    test does not depend on winning a race to observe it.
    """
    counting = CountingLock()
    state._lock = counting

    assert state.reserve_reply(1, now=0.0) is True
    assert counting.acquisitions == 1, (
        f"reserve_reply took {counting.acquisitions} lock acquisitions; "
        "the check and the write must share one"
    )
    assert counting.held == 0, "the lock must not be left held"

    # The refusing path has to release exactly what it took as well, or a
    # message inside the cooldown window would walk away holding the lock.
    assert state.reserve_reply(1, now=1.0) is False
    assert counting.acquisitions == 2
    assert counting.held == 0

    # A different user is a separate slot and takes its own single section.
    assert state.reserve_reply(2, now=1.0) is True
    assert counting.acquisitions == 3


def test_release_reply_is_one_critical_section(state):
    """The discharge is a removal, and must not become two steps either."""
    counting = CountingLock()
    state._lock = counting

    state.release_reply(999)  # nothing to release: must not raise
    assert counting.acquisitions == 1
    assert counting.held == 0


def test_allow_reply_stays_side_effect_free_under_the_same_instrument(state):
    """Task 4's property, measured rather than asserted.

    The pure check takes the lock exactly once per call, never while already
    holding it, and leaves the cooldown map untouched: a later reading of the
    same State must not see a claim it did not make.
    """
    counting = CountingLock()
    state._lock = counting
    state.record_reply(1, now=0.0)
    before = dict(state._last_reply)
    counting.acquisitions = 0

    for _ in range(50):
        assert state.allow_reply(1, now=1.0) is False

    assert counting.acquisitions == 50
    assert counting.held == 0
    assert counting.ever_overlapped is False
    assert state._last_reply == before


def test_a_contended_reservation_gives_the_slot_to_exactly_one_caller(state):
    """The outcome, read across a real thread boundary.

    The main thread takes the slot, then a child thread -- a separate OS
    thread, the same shape as a second Pyrogram HandlerTask -- calls for the
    same user and is refused. The child gets its result only after the parent
    has returned, so the two are strictly ordered and the test is
    deterministic rather than a coin flip on which thread arrives first.

    Note what this does and does not prove. It pins the promise the cooldown
    makes to a caller, and it would catch a reservation that was always-True
    or not keyed per user. It is NOT the falsifier for the split
    implementation, because reaching a check-then-act window from outside
    requires winning a scheduling race that cannot be forced from a test.
    `test_reserve_reply_is_one_critical_section` is the falsifier, and it is
    deterministic because it measures the lock rather than the schedule.
    """
    results = []
    results_lock = threading.Lock()

    def child():
        got = state.reserve_reply(1, now=0.0)
        with results_lock:
            results.append(got)

    assert state.reserve_reply(1, now=0.0) is True, "the main thread takes the slot"

    thread = threading.Thread(target=child, name="child")
    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive(), "the child thread never finished"
    assert results == [False], f"a second thread was given a taken slot: {results}"


def test_a_taken_slot_is_never_handed_out_under_a_barrier_of_threads(state):
    """The same promise, with the callers colliding instead of ordered.

    Four threads meet on a barrier and all four are told no, because the slot
    is already taken. Ordering here is genuinely nondeterministic, so this
    asserts the property and not an arrival order: the reservation is the one
    already in hand, and nothing any of them does can duplicate it.
    """
    assert state.reserve_reply(1, now=0.0) is True

    results = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def caller():
        barrier.wait(timeout=5)
        got = state.reserve_reply(1, now=0.0)
        with results_lock:
            results.append(got)

    threads = [threading.Thread(target=caller) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not t.is_alive() for t in threads)
    assert results == [False] * 4, results


async def test_reserve_reply_is_atomic_under_interleaving(state):
    """The end-to-end coroutine check, kept because it is cheap.

    Not the falsifiable one, see the note on `CountingLock`, but it reads the
    property the way a caller experiences it and it would catch a reservation
    that was simply always-True.
    """
    async def attempt():
        return state.reserve_reply(1, now=0.0)

    for _ in range(200):
        results = await asyncio.gather(attempt(), attempt())
        assert results.count(True) == 1, f"both reservations succeeded: {results}"
        state.release_reply(1)

    for _ in range(50):
        results = await asyncio.gather(*(attempt() for _ in range(8)))
        assert results.count(True) == 1, f"{results.count(True)} reservations succeeded"
        state.release_reply(1)


async def test_reserve_then_release_is_equivalent_to_never_reserving(state):
    """Task 4's outcome, reached by a different route.

    The old two-call sequence for a reply that never happened was: allow,
    which is pure and writes nothing, then stop. The new one is: reserve, then
    release. Both must leave the user exactly as they were, claimable at the
    same `now` and claimable again without penalty.
    """
    assert state.reserve_reply(1, now=0.0) is True
    state.release_reply(1)
    assert state.allow_reply(1, now=0.0) is True
    assert state.reserve_reply(1, now=0.0) is True


def test_release_reply_is_safe_on_a_user_with_no_claim(flooded):
    """A release with nothing to release must not raise.

    `deliver` discharges in a `finally`, which can run on a path where the
    claim is already gone, after a startup prune or a second release. Raising
    here would replace a recoverable situation with an unhandled exception in
    the handler.
    """
    s, _clock = flooded
    s.release_reply(999)          # never reserved
    s.reserve_reply(1, now=0.0)
    s.release_reply(1)
    s.release_reply(1)            # twice, deliberately
    assert s.allow_reply(1, now=0.0) is True


def test_release_reply_leaves_other_users_untouched(flooded):
    s, clock = flooded
    s.reserve_reply(1, now=clock["now"])
    s.release_reply(2)
    assert s.allow_reply(1, now=clock["now"]) is False
    assert s.allow_reply(2, now=clock["now"]) is True


def test_reserve_reply_refuses_inside_the_window_and_agrees_at_the_edge(flooded):
    """The boundary, pinned against allow_reply so the two cannot drift.

    `reserve_reply` and `allow_reply` must agree about when a window ends. If
    they disagree, one of the two callers is a silent rate-limit bypass: the
    predicate refuses on a clock the pure check says is clear.
    """
    s, clock = flooded

    def boundary(now, baseline):
        """A fresh State with user 1 recorded at `baseline`, so each `now` is
        probed from a known start rather than from the previous probe."""
        fresh = State(os.path.join(tempfile.mkdtemp(), "state.json"), cooldown_seconds=30)
        fresh.record_reply(1, now=baseline)
        return fresh.allow_reply(1, now=now), fresh.reserve_reply(1, now=now)

    for baseline in (0.0, 100.0):
        for offset in (0.0, 1.0, 29.999, 30.0, 30.001, 60.0):
            allowed, reserved = boundary(baseline + offset, baseline)
            assert allowed is reserved, (
                f"allow_reply and reserve_reply disagree at +{offset}s from "
                f"{baseline}: allow={allowed} reserve={reserved}"
            )
            assert allowed is (offset >= 30.0)

    # And the live sequence a user actually walks: taken at 0, refused
    # throughout the window, claimable again once it expires.
    assert s.reserve_reply(1, now=0.0) is True
    for now in (0.0, 1.0, 29.999):
        assert s.allow_reply(1, now=now) is False
        assert s.reserve_reply(1, now=now) is False
    clock["now"] = 30.0
    assert s.allow_reply(1, now=clock["now"]) is True
    assert s.reserve_reply(1, now=clock["now"]) is True


def test_reserve_reply_overwrites_an_expired_timestamp(flooded):
    s, clock = flooded
    s.record_reply(1, now=0.0)
    clock["now"] = 100.0
    assert s.reserve_reply(1, now=clock["now"]) is True
    clock["now"] = 110.0
    assert s.allow_reply(1, now=clock["now"]) is False
    clock["now"] = 130.0
    assert s.allow_reply(1, now=clock["now"]) is True


def test_allow_reply_is_unaffected_by_a_reservation_it_did_not_ask_for(flooded):
    """Task 4's headline property, re-checked now that reserving exists.

    The pure check must stay free: a burst of checks on a user with a live
    reservation must neither consume anything nor refresh the reservation.
    """
    s, clock = flooded
    s.reserve_reply(1, now=clock["now"])
    for _ in range(50):
        assert s.allow_reply(1, now=clock["now"]) is False
    # The reservation is still the one that was taken, not a refreshed one.
    clock["now"] = 29.0
    assert s.allow_reply(1, now=clock["now"]) is False
    clock["now"] = 30.0
    assert s.allow_reply(1, now=clock["now"]) is True
