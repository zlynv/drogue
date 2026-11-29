from __future__ import annotations

import asyncio
import random
import time

from drogue.core.abstracts import AcquireResult, Algorithm, Storage
from drogue.core.errors import BackendFailure
from drogue.utils.time import Clock, MonotonicClock, SystemClock


class LeakyBucketAlgorithm(Algorithm):
    """Leaky Bucket rate limiting algorithm.

    Smooths traffic by queuing requests and processing them at a fixed rate.
    Best for: APIs requiring perfectly smooth traffic with no bursts.

    How it works:
    - Bucket has fixed capacity (limit)
    - Requests fill the bucket
    - Bucket leaks at a constant rate (limit / window per second)
    - If bucket is full, request is denied (or blocked)
    - Uses timestamps to calculate how much has leaked

    This is different from Token Bucket:
    - Token Bucket allows bursts up to capacity
    - Leaky Bucket processes at constant rate (smoother)

    Used by: NGINX, HAProxy, AWS WAF rate-based rules
    """

    def __init__(
        self,
        storage: Storage,
        limit: int,
        window: float,
        clock: Clock | None = None,
    ) -> None:
        self.storage = storage
        if limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit}")
        self.limit = limit
        self.window = window
        self.leak_rate = limit / window  # requests leaked per second
        if clock is not None:
            self.clock = clock
        elif storage.__class__.__name__ in ("RedisStorage", "MongoDBStorage"):
            self.clock = SystemClock()
        else:
            self.clock = MonotonicClock()

    def _make_key(self, key: str) -> str:
        return f"drogue:lb:{key}"

    def _time_to_empty(self, water: float) -> float:
        """Time in seconds until bucket is empty."""
        if water <= 0:
            return 0.0
        return water / self.leak_rate

    async def acquire(
        self,
        key: str,
        cost: int = 1,
        block: bool = False,
        timeout: float | None = None,
    ) -> AcquireResult:
        storage_key = self._make_key(key)
        now = self.clock.now()

        try:
            if block:
                return await self._acquire_blocking(storage_key, cost, timeout, now)
            else:
                return await self._acquire_non_blocking(storage_key, cost, now)
        except BackendFailure:
            raise
        except Exception as e:
            raise BackendFailure(
                message=f"Leaky bucket storage error: {e}",
                backend=self.storage.__class__.__name__,
                original_error=e,
            ) from e

    async def _acquire_non_blocking(
        self, storage_key: str, cost: int, now: float
    ) -> AcquireResult:
        """Try to acquire without blocking using CAS."""
        max_retries = 3
        for _attempt in range(max_retries):
            state = await self.storage.get(storage_key)

            if state is None:
                # First request: bucket is empty. Initialize atomically
                # (CAS against absent key) so concurrent first requests
                # can't each over-admit.
                water = float(cost)
                if water > self.limit:
                    wait_time = (water - self.limit) / self.leak_rate
                    return AcquireResult(
                        allowed=False,
                        remaining=0,
                        limit=self.limit,
                        retry_after=wait_time,
                    )
                if await self.storage.compare_and_swap(
                    storage_key, None, (water, now), self.window
                ):
                    return AcquireResult(
                        allowed=True,
                        remaining=self.limit - water,
                        limit=self.limit,
                        reset_at=time.time() + self._time_to_empty(water),
                    )
                # Another request initialized the bucket first; retry
                continue

            # Unpack stored state
            stored_water: float
            last_leak: float
            try:
                stored_water, last_leak = state
            except (TypeError, ValueError):
                continue

            # Leak based on elapsed time
            elapsed = max(0.0, now - last_leak)
            leaked = elapsed * self.leak_rate
            water = max(0.0, stored_water - leaked)

            # Add new request
            new_water = water + cost

            if new_water <= self.limit:
                new_state: tuple[float, float] = (new_water, now)
                if await self.storage.compare_and_swap(
                    storage_key, state, new_state, self.window
                ):
                    return AcquireResult(
                        allowed=True,
                        remaining=self.limit - new_water,
                        limit=self.limit,
                        reset_at=time.time() + self._time_to_empty(new_water),
                    )
                # CAS failed - another request modified the bucket, retry
                await asyncio.sleep(random.uniform(0, 0.001))
                continue
            else:
                # Bucket would overflow
                wait_time = (new_water - self.limit) / self.leak_rate
                return AcquireResult(
                    allowed=False,
                    remaining=max(0, self.limit - water),
                    limit=self.limit,
                    retry_after=wait_time,
                    reset_at=time.time() + wait_time,
                )

        return AcquireResult(
            allowed=False,
            remaining=0,
            limit=self.limit,
            retry_after=0.0,
        )

    async def _acquire_blocking(
        self, storage_key: str, cost: int, timeout: float | None, now: float
    ) -> AcquireResult:
        """Try to acquire, blocking until available or timeout."""
        start = self.clock.now()
        max_wait = timeout or float("inf")

        while True:
            result = await self._acquire_non_blocking(storage_key, cost, self.clock.now())
            if result.allowed:
                return result

            if result.retry_after is None:
                return result

            elapsed = self.clock.now() - start
            remaining_wait = min(result.retry_after, max_wait - elapsed)

            if remaining_wait <= 0:
                return result

            await asyncio.sleep(min(remaining_wait, 0.01))

    async def peek(self, key: str) -> AcquireResult:
        """Check state without consuming."""
        storage_key = self._make_key(key)
        state = await self.storage.get(storage_key)
        now = self.clock.now()

        if state is None:
            return AcquireResult(
                allowed=True,
                remaining=self.limit,
                limit=self.limit,
                reset_at=time.time(),
            )

        try:
            stored_water, last_leak = state
        except (TypeError, ValueError):
            return AcquireResult(
                allowed=True,
                remaining=self.limit,
                limit=self.limit,
                reset_at=time.time(),
            )

        elapsed = max(0.0, now - last_leak)
        leaked = elapsed * self.leak_rate
        water = max(0.0, stored_water - leaked)
        remaining = max(0, self.limit - water)

        return AcquireResult(
            allowed=remaining > 0,
            remaining=remaining,
            limit=self.limit,
            reset_at=time.time() + self._time_to_empty(water),
        )

    async def reset(self, key: str) -> None:
        storage_key = self._make_key(key)
        await self.storage.delete(storage_key)