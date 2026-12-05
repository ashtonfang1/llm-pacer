"""Strict FIFO Queue + Sliding-Window RPM/TPM/RPD Rate Limiter with Adaptive 429 Cooldown."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Coroutine, Deque, Dict, Optional, Tuple

from .config import ProviderLimits


class QueueFullError(Exception):
    """Raised when the bounded FIFO queue is at maximum capacity."""


class QueueTimeoutError(Exception):
    """Raised when a queued request waits longer than max_queue_wait_sec."""


class DailyQuotaExhaustedError(Exception):
    """Raised immediately when local RPD limit is exhausted (waiting minutes won't fix a daily cap)."""


@dataclass
class ReservationLease:
    provider: str
    reservation_id: int
    reserved_tokens: int
    timestamp: float


@dataclass
class _Waiter:
    est_tokens: int
    enqueued_at: float
    future: asyncio.Future
    on_heartbeat: Optional[Callable[[], Coroutine]] = None


class ProviderLane:
    """Single-provider strict FIFO scheduler enforcing concurrency, RPM, TPM, RPD, and 429 cooldowns."""

    def __init__(
        self,
        name: str,
        limits: ProviderLimits,
        max_queue_size: int = 128,
        max_queue_wait_sec: float = 300.0,
        heartbeat_interval_sec: float = 8.0,
        clock: Callable[[], float] = time.monotonic,
        credential: Optional[str] = None,
    ) -> None:
        self.name = name
        self.limits = limits
        # Short salted key fingerprint when this lane is dedicated to one credential.
        self.credential = credential
        self.max_queue_size = max_queue_size
        self.max_queue_wait_sec = max_queue_wait_sec
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self._clock = clock

        self.effective_rpm = max(1, math.floor(limits.rpm * limits.safety_margin))
        self.effective_tpm = max(1, math.floor(limits.tpm * limits.safety_margin))
        self.effective_rpd = max(1, limits.rpd)

        self._req_minute_window: Deque[float] = deque()
        self._req_day_window: Deque[float] = deque()
        self._token_minute_window: Deque[Tuple[int, float, int]] = deque()  # (res_id, ts, tokens)
        self._next_res_id = 1

        self._active_in_flight = 0
        self._cooldown_until: float = 0.0
        self._queue: Deque[_Waiter] = deque()
        self._lock = asyncio.Lock()
        self._wakeup = asyncio.Event()
        self._scheduler_task: Optional[asyncio.Task] = None

        # Metrics
        self.total_admitted = 0
        self.total_queued = 0
        self.total_rejected_full = 0
        self.total_timeouts = 0
        self.total_upstream_429s = 0

    @property
    def label(self) -> str:
        """Provider name plus credential binding, so a local 429 names the key's lane."""
        return f"{self.name} [{self.credential}]" if self.credential else self.name

    def ensure_started(self) -> None:
        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    async def shutdown(self) -> None:
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        while self._queue:
            w = self._queue.popleft()
            if not w.future.done():
                w.future.cancel()

    def _prune_windows(self, now: float) -> None:
        minute_ago = now - 60.0
        day_ago = now - 86_400.0
        while self._req_minute_window and self._req_minute_window[0] <= minute_ago:
            self._req_minute_window.popleft()
        while self._token_minute_window and self._token_minute_window[0][1] <= minute_ago:
            self._token_minute_window.popleft()
        while self._req_day_window and self._req_day_window[0] <= day_ago:
            self._req_day_window.popleft()

    def _current_tpm_used(self) -> int:
        return sum(tok for _, _, tok in self._token_minute_window)

    def _wait_time_until_slot(self, now: float, needed_tokens: int) -> float:
        """Return 0.0 if request can be dispatched immediately, else seconds until next possible check."""
        self._prune_windows(now)

        if now < self._cooldown_until:
            return self._cooldown_until - now

        if self._active_in_flight >= self.limits.concurrency:
            return 0.05  # Wait for an in-flight request to finish and trigger wakeup

        if len(self._req_minute_window) >= self.effective_rpm:
            oldest = self._req_minute_window[0]
            return max(0.01, (oldest + 60.02) - now)

        # Cap single-request check at effective_tpm so an oversized single prompt doesn't deadlock forever
        capped_needed = min(needed_tokens, self.effective_tpm)
        used_tokens = self._current_tpm_used()
        if used_tokens + capped_needed > self.effective_tpm and self._token_minute_window:
            freed = 0
            target_to_free = (used_tokens + capped_needed) - self.effective_tpm
            for _, ts, tok in self._token_minute_window:
                freed += tok
                if freed >= target_to_free:
                    return max(0.01, (ts + 60.02) - now)
            return max(0.01, (self._token_minute_window[-1][1] + 60.02) - now)

        return 0.0

    async def acquire(
        self,
        estimated_tokens: int,
        on_heartbeat: Optional[Callable[[], Coroutine]] = None,
    ) -> ReservationLease:
        """Enqueue caller in strict FIFO order and block until rate-limit window admits it."""
        self.ensure_started()
        now = self._clock()

        async with self._lock:
            self._prune_windows(now)
            if len(self._req_day_window) >= self.effective_rpd:
                raise DailyQuotaExhaustedError(
                    f"Provider '{self.label}' local daily request limit ({self.effective_rpd} RPD) reached."
                )

            if len(self._queue) >= self.max_queue_size:
                self.total_rejected_full += 1
                raise QueueFullError(
                    f"Provider '{self.label}' FIFO queue is full ({self.max_queue_size} pending requests)."
                )

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[ReservationLease] = loop.create_future()
            waiter = _Waiter(
                est_tokens=max(1, estimated_tokens),
                enqueued_at=now,
                future=fut,
                on_heartbeat=on_heartbeat,
            )
            if self._queue or self._wait_time_until_slot(now, waiter.est_tokens) > 0.0:
                self.total_queued += 1
            self._queue.append(waiter)
            self._wakeup.set()

        # While waiting in queue, optionally fire periodic SSE keep-alive heartbeats
        try:
            if on_heartbeat is None:
                return await asyncio.wait_for(fut, timeout=self.max_queue_wait_sec)

            deadline = self._clock() + self.max_queue_wait_sec
            while True:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                step = min(self.heartbeat_interval_sec, remaining)
                try:
                    return await asyncio.wait_for(asyncio.shield(fut), timeout=step)
                except asyncio.TimeoutError:
                    if fut.done():
                        return fut.result()
                    if self._clock() >= deadline:
                        raise
                    await on_heartbeat()
        except asyncio.TimeoutError as exc:
            await self._drop_waiter(waiter, fut)
            async with self._lock:
                self.total_timeouts += 1
            raise QueueTimeoutError(
                f"Timed out after {self.max_queue_wait_sec:.1f}s waiting in '{self.label}' FIFO queue."
            ) from exc
        except BaseException:
            # The caller went away (Ctrl-C, shutdown) or a keep-alive write failed.
            # Never leave a phantom waiter or a granted lease behind: the scheduler
            # would admit a request nobody awaits and permanently cost a slot.
            await self._drop_waiter(waiter, fut)
            raise

    async def _drop_waiter(self, waiter: "_Waiter", fut: "asyncio.Future") -> None:
        """Dequeue a waiter and hand back a lease it was granted in the same tick."""
        granted: Optional[ReservationLease] = None
        async with self._lock:
            try:
                self._queue.remove(waiter)
            except ValueError:
                pass
            if fut.done() and not fut.cancelled():
                try:
                    granted = fut.result()
                except BaseException:
                    granted = None
            elif not fut.done():
                fut.cancel()
        if granted is not None:
            try:
                await self.release(granted)
            except Exception:
                pass

    async def _scheduler_loop(self) -> None:
        while True:
            sleep_for: Optional[float] = None
            async with self._lock:
                # Drop cancelled waiters from head
                while self._queue and self._queue[0].future.done():
                    self._queue.popleft()

                if self._queue:
                    now = self._clock()
                    head = self._queue[0]
                    wait_sec = self._wait_time_until_slot(now, head.est_tokens)
                    if wait_sec <= 0.0:
                        self._queue.popleft()
                        res_id = self._next_res_id
                        self._next_res_id += 1
                        capped_toks = min(head.est_tokens, self.effective_tpm)
                        self._req_minute_window.append(now)
                        self._req_day_window.append(now)
                        self._token_minute_window.append((res_id, now, capped_toks))
                        self._active_in_flight += 1
                        self.total_admitted += 1
                        lease = ReservationLease(
                            provider=self.name,
                            reservation_id=res_id,
                            reserved_tokens=capped_toks,
                            timestamp=now,
                        )
                        if not head.future.done():
                            head.future.set_result(lease)
                        # Loop immediately to check if next waiter also fits!
                        continue
                    else:
                        sleep_for = min(wait_sec, 1.0)
                else:
                    self._wakeup.clear()

            if sleep_for is not None:
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=sleep_for)
                except asyncio.TimeoutError:
                    pass
            else:
                await self._wakeup.wait()

    async def release(
        self,
        lease: ReservationLease,
        actual_tokens: Optional[int] = None,
    ) -> None:
        """Release active concurrency slot and reconcile actual token usage from upstream metadata."""
        async with self._lock:
            self._active_in_flight = max(0, self._active_in_flight - 1)
            if actual_tokens is not None and actual_tokens >= 0:
                for idx, (rid, ts, _) in enumerate(self._token_minute_window):
                    if rid == lease.reservation_id:
                        self._token_minute_window[idx] = (rid, ts, actual_tokens)
                        break
            self._wakeup.set()

    async def report_upstream_429(self, retry_after_sec: float) -> None:
        """Bench the entire provider lane for Retry-After (plus jitter) so queued callers don't slam the wall."""
        async with self._lock:
            now = self._clock()
            self.total_upstream_429s += 1
            target = now + max(0.5, retry_after_sec)
            if target > self._cooldown_until:
                self._cooldown_until = target
            self._wakeup.set()

    def snapshot(self) -> Dict[str, object]:
        now = self._clock()
        self._prune_windows(now)
        return {
            "provider": self.label,
            "credential": self.credential,
            "queued": len(self._queue),
            "in_flight": self._active_in_flight,
            "concurrency_limit": self.limits.concurrency,
            "rpm_used": len(self._req_minute_window),
            "rpm_effective_limit": self.effective_rpm,
            "tpm_used": self._current_tpm_used(),
            "tpm_effective_limit": self.effective_tpm,
            "rpd_used": len(self._req_day_window),
            "rpd_limit": self.effective_rpd,
            "cooldown_remaining_sec": round(max(0.0, self._cooldown_until - now), 2),
            "stats": {
                "admitted": self.total_admitted,
                "queued_events": self.total_queued,
                "rejected_queue_full": self.total_rejected_full,
                "queue_timeouts": self.total_timeouts,
                "upstream_429s": self.total_upstream_429s,
            },
        }
