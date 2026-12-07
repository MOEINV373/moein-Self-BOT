import asyncio

import pytest

from main import run_typing, typing_delay


@pytest.fixture
def fake_monotonic(monkeypatch):
    """Pin main.time.monotonic to the same clock the fake client advances."""
    import main

    def install(clock):
        monkeypatch.setattr(main.time, "monotonic", clock)

    return install


def test_delay_is_within_configured_bounds(cfg):
    for _ in range(200):
        delay = typing_delay(cfg)
        assert cfg.min_typing_delay <= delay <= cfg.max_typing_delay


def test_delay_varies_between_calls(cfg):
    values = {typing_delay(cfg) for _ in range(50)}
    assert len(values) > 1


class InstantClock:
    """Fake monotonic clock advanced only by run_typing's own sleeps.

    Real time never passes inside the loop, so a 3-second typing delay costs
    the test no wall-clock time while still proving the refresh count.
    """

    def __init__(self):
        self.value = 0.0
        self.sleeps = []

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds

        async def _done():
            return None

        return _done()


class FakeActionClient:
    def __init__(self, clock=None):
        self.actions = []
        self.clock = clock or InstantClock()
        self.sleep = self.clock.sleep

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, str(action)))


async def test_typing_sends_at_least_one_action(fake_monotonic):
    client = FakeActionClient()
    fake_monotonic(client.clock)
    await run_typing(client, chat_id=5, delay=0.0, refresh=4.0)
    assert client.actions


async def test_typing_refreshes_during_a_long_delay(fake_monotonic):
    client = FakeActionClient()
    fake_monotonic(client.clock)
    await run_typing(client, chat_id=5, delay=3.0, refresh=0.5)
    # 3.0s at 0.5s refresh, plus the final call at the deadline
    assert len(client.actions) >= 6


async def test_typing_sleep_never_exceeds_the_deadline(fake_monotonic):
    client = FakeActionClient()
    fake_monotonic(client.clock)
    await run_typing(client, chat_id=5, delay=1.0, refresh=5.0)
    assert sum(client.clock.sleeps) <= 1.0


async def test_typing_swallows_floodwait_and_keeps_going(fake_monotonic):
    from pyrogram.errors import FloodWait

    class FloodingClient(FakeActionClient):
        def __init__(self):
            super().__init__()
            self.raised = False

        async def send_chat_action(self, chat_id, action):
            await super().send_chat_action(chat_id, action)
            if not self.raised:
                self.raised = True
                raise FloodWait(2)

    client = FloodingClient()
    fake_monotonic(client.clock)
    await run_typing(client, chat_id=5, delay=0.0, refresh=4.0)
    assert client.raised is True
    assert len(client.actions) >= 2


async def test_typing_stops_when_the_coroutine_is_cancelled(fake_monotonic):
    class BlockingClient:
        """Sleeps for an hour, so only cancellation can end the loop."""

        def __init__(self):
            self.actions = 0

        async def send_chat_action(self, chat_id, action):
            self.actions += 1

        async def sleep(self, seconds):
            await asyncio.sleep(3600)

    client = BlockingClient()
    task = asyncio.create_task(run_typing(client, chat_id=5, delay=100.0, refresh=0.01))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.actions == 1
