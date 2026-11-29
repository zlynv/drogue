from __future__ import annotations

import asyncio
import random
import time

from drogue.core.abstracts import AcquireResult, Algorithm, Storage
from drogue.core.errors import BackendFailure
from drogue.utils.time import Clock, MonotonicClock, SystemClock


class FixedWindowAlgorithm(Algorithm):
    """Fixed Window Counter rate limiting algorithm.

    Simplest algorithm. Counts requests in fixed time windows.
    Has a boundary burst problem: up to 2x limit at window edges.
    Best for: simple use cases, low-memory, analytics.

    Uses compare-and-swap (CAS) for atomic read-modify-write to prevent
    race conditions that cause over-admission.
    """

    def __init__(
        self,
        storage: Storage,
        limit: int,
        window: float,
        clock: Clock | None = None,
    ) -> None:
        if limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit}")
        if window <= 0:
            raise ValueError(f"window must be > 0, got {window}")
        self.storage = storage
        self.limit = limit
        self.window = window
        if clock is not None:
            self.clock = clock
        elif storage.__class__.__name__ in ("RedisStorage", "MongoDBStorage"):
            self.clock = SystemClock()
        else:
            self.clock = MonotonicClock()

    def _make_key(self, key: str, window_id: int) -> str:
        return f"drogue:fw:{key}:{window_id}"

    def _get_window_id(self, now: float) -> int:
        return int(now / self.window)

    async def acquire(
        self,
        key: str,
        cost: int = 1,
        block: bool = False,
        timeout: float | None = None,
    ) -> AcquireResult:
        max_retries = 5
        block_start = time.monotonic()
        attempt = 0

        try:
            while attempt < max_retries:
                now = self.clock.now()
                window_id = self._get_window_id(now)
                storage_key = self._make_key(key, window_id)

                # Read current count and attempt CAS increment
                state = await self.storage.get(storage_key)
                count = state if isinstance(state, int) and state > 0 else 0
                new_count = count + cost

                if new_count <= self.limit:
                    # Try to atomically increment (use expected=None for create-if-absent)
                    expected = count if count > 0 else None
                    if await self.storage.compare_and_swap(
                        storage_key, expected, new_count, self.window * 2
                    ):
                        remaining = self.limit - new_count
                        next_window = (window_id + 1) * self.window
                        retry_after = next_window - now
                        return AcquireResult(
                            allowed=True,
                            remaining=max(0, remaining),
                            limit=self.limit,
                            reset_at=time.time() + retry_after,
                        )
                    # CAS failed - another request modified the counter, retry
                    attempt += 1
                    await asyncio.sleep(random.uniform(0, 0.001))
                    continue

                # Over limit - don't increment
                next_window = (window_id + 1) * self.window
                retry_after = next_window - now

                if block and timeout is not None:
                    remaining_wait = min(
                        retry_after, timeout - (time.monotonic() - block_start)
                    )
                    if remaining_wait <= 0:
                        remaining = max(0, self.limit - (new_count - cost))
                        return AcquireResult(
                            allowed=False,
                            remaining=remaining,
                            limit=self.limit,
                            retry_after=retry_after,
                            reset_at=time.time() + retry_after,
                        )
                    await asyncio.sleep(min(remaining_wait, 0.1))
                    continue

                remaining = max(0, self.limit - (new_count - cost))
                return AcquireResult(
                    allowed=False,
                    remaining=remaining,
                    limit=self.limit,
                    retry_after=retry_after,
                    reset_at=time.time() + retry_after,
                )

            # Exhausted retries - fail closed
            return AcquireResult(
                allowed=False,
                remaining=0,
                limit=self.limit,
                retry_after=0.0,
                reset_at=time.time() + self.window,
            )
        except BackendFailure:
            raise
        except Exception as e:
            raise BackendFailure(
                message=f"Fixed window storage error: {e}",
                backend=self.storage.__class__.__name__,
                original_error=e,
            ) from e

    async def peek(self, key: str) -> AcquireResult:
        """Check state without consuming tokens."""
        now = self.clock.now()
        window_id = self._get_window_id(now)
        storage_key = self._make_key(key, window_id)

        count = await self.storage.get(storage_key) or 0
        remaining = max(0, self.limit - count)
        next_window = (window_id + 1) * self.window

        return AcquireResult(
            allowed=remaining > 0,
            remaining=remaining,
            limit=self.limit,
            reset_at=time.time() + max(0.0, next_window - now),
        )

    async def reset(self, key: str) -> None:
        now = time.monotonic()
        window_id = self._get_window_id(now)
        await self.storage.delete(self._make_key(key, window_id))