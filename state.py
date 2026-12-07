"""Mutable application state: enabled flag, blacklist, per-user cooldowns.

`enabled` and `blacklist` persist to disk so admin commands survive a restart.
Cooldowns are deliberately in-memory only: a restart clearing them is harmless,
and persisting them would add a failure mode for no benefit.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger(__name__)


class State:
    def __init__(self, path: str | Path, cooldown_seconds: int = 30) -> None:
        self._path = Path(path)
        self._cooldown_seconds = cooldown_seconds
        self._lock = threading.Lock()
        self._enabled = True
        self._blacklist: set[int] = set()
        self._last_reply: dict[int, float] = {}
        self._in_flight = 0
        self._last_save_ok = True
        self._load()

    # ---------- persistence ----------

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.error("state file unreadable, using defaults: %s", exc)
            return
        if not isinstance(data, dict):
            log.error(
                "state file root is %s, not an object, using defaults", type(data).__name__
            )
            return
        self._enabled = bool(data.get("enabled", True))
        raw = data.get("blacklist", [])
        if not isinstance(raw, list):
            log.error("state file blacklist malformed, using empty set")
            return
        # One bad element must not cost the whole file: a single stray value
        # from a partial or hand-edited write should drop that id, not the
        # rest of the blacklist and not the startup.
        for entry in raw:
            try:
                self._blacklist.add(int(entry))
            except (TypeError, ValueError):
                log.error("state file blacklist entry %r is not an id, skipping", entry)

    def _save(self) -> None:
        """Write state to disk. A failed write is logged, never raised.

        The in-memory state is already correct when this returns, so the only
        thing a caller can be wrong about is the *confirmation* it sends. Rather
        than encode persistence in the mutators' return values -- which are
        pinned to mean "the set membership changed" -- the outcome is recorded
        in `last_save_ok` for the caller to read straight after the mutator.
        """
        payload = {"enabled": self._enabled, "blacklist": sorted(self._blacklist)}
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            log.error("could not persist state: %s", exc)
            self._last_save_ok = False
            # Cleanup is best-effort and must not raise. A filesystem that
            # refused the replace may equally refuse the unlink (read-only
            # mount, full disk, permissions), and that second failure would
            # escape _save, the mutator, and handle_admin. Swallowing the
            # first error is only honest if the error path cannot produce
            # another one. A leftover .tmp is inert: the next write truncates
            # and reuses the same name.
            try:
                tmp.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                log.error("could not remove temp file %s: %s", tmp, cleanup_exc)
        else:
            self._last_save_ok = True

    # ---------- persistence outcome ----------

    def last_save_ok(self) -> bool:
        """Whether the most recent attempted write reached disk.

        True until a write fails, and True again once a later write succeeds.
        A mutator that made no change (re-adding a blacklisted id, removing an
        absent one) attempts no write and therefore leaves this value alone,
        so a stale False from an earlier failure is not reported against an
        unrelated no-op.

        Read this immediately after the mutator you care about. It describes
        the last write attempt, not the last write attempt *you* caused: a
        concurrent writer landing in between can make the answer stale or,
        in the failure case, make the caveat get omitted. The admin command
        surface is single-user, so that window is narrow.
        """
        with self._lock:
            return self._last_save_ok

    # ---------- toggle ----------

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, flag: bool) -> None:
        with self._lock:
            self._enabled = bool(flag)
            self._save()

    # ---------- blacklist ----------

    def is_blacklisted(self, user_id: int) -> bool:
        with self._lock:
            return user_id in self._blacklist

    def add_to_blacklist(self, user_id: int) -> bool:
        with self._lock:
            if user_id in self._blacklist:
                return False
            self._blacklist.add(user_id)
            self._save()
            return True

    def remove_from_blacklist(self, user_id: int) -> bool:
        with self._lock:
            if user_id not in self._blacklist:
                return False
            self._blacklist.discard(user_id)
            self._save()
            return True

    def blacklist_ids(self) -> list[int]:
        with self._lock:
            return sorted(self._blacklist)

    # ---------- cooldown ----------

    def allow_reply(self, user_id: int, now: float) -> bool:
        """Return whether a reply is permitted. Has NO side effects."""
        with self._lock:
            last = self._last_reply.get(user_id)
            if last is None:
                return True
            return (now - last) >= self._cooldown_seconds

    def record_reply(self, user_id: int, now: float) -> None:
        """Commit the cooldown slot. Call only when a reply is actually being sent."""
        with self._lock:
            self._last_reply[user_id] = now

    def reserve_reply(self, user_id: int, now: float) -> bool:
        """Atomically test-and-set the cooldown slot. Returns whether it was free.

        This is the answer to a question that spans an `await`. `allow_reply`
        is a pure predicate and `record_reply` a separate commit, and the
        window between them is the whole reply pipeline: two messages from one
        sender arriving while the first is still waiting on the Worker both pass
        the check, both get dispatched, and the second is answered inside the
        cooldown window. Pyrogram runs several `HandlerTask`s concurrently, so
        that window is routinely open.

        Putting the test and the write in ONE critical section is what closes
        it. The lock is already the mechanism this class uses for every other
        mutation, and `threading.Lock` is not reentrant, so the two halves
        cannot both be taken as `with self._lock:` blocks -- the second would
        deadlock. The check and the write therefore share a single acquisition.
        Splitting them across two acquisitions is not a slower correct version,
        it is the original bug with extra steps.

        Task 4's contract survives unchanged, and is the reason the naming is
        "reserve" and not "reply": reserving happens BEFORE the reply exists,
        so on its own a reserve WOULD burn the slot of a reply that then fails
        to be produced. The caller discharges that debt with `release_reply`
        on every path that sends nothing. Reserved-and-then-released is
        equivalent to the old never-recorded outcome; reserved-and-kept is
        equivalent to the old record-on-success outcome.
        """
        with self._lock:
            last = self._last_reply.get(user_id)
            if last is not None and (now - last) < self._cooldown_seconds:
                return False
            self._last_reply[user_id] = now
            return True

    def release_reply(self, user_id: int) -> None:
        """Give a reserved slot back. Call when the reserved reply never happened.

        The reserved timestamp is not a record of a reply, only a claim on the
        window, so a claim that was never honoured must not be left behind as
        if it had been. Without this, a Worker outage would cost every user
        who hit it a full cooldown on top of the failure itself.

        Removes the entry outright rather than writing an old timestamp, so a
        release immediately after a reserve leaves `allow_reply` True even at
        the same `now` -- the exact state the pure-check design had.
        """
        with self._lock:
            self._last_reply.pop(user_id, None)

    def prune(self, now: float) -> int:
        """Drop cooldown entries older than the window. Returns how many were removed."""
        with self._lock:
            stale = [uid for uid, last in self._last_reply.items() if now - last >= self._cooldown_seconds]
            for uid in stale:
                del self._last_reply[uid]
            return len(stale)

    # ---------- metrics ----------

    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def begin_in_flight(self) -> None:
        with self._lock:
            self._in_flight += 1

    def end_in_flight(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
