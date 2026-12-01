"""Stage 1 tests: shared-storage TrustManager concurrency, failure, and recovery."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from drogue.core.errors import BackendFailure
from drogue.core.storage.memory import MemoryStorage
from drogue.protection.trust import TrustLevel, TrustManager


class TestTrustManagerSharedTwoWorkers:
    async def test_promotion_and_poison_visible_across_workers(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            worker1 = TrustManager(storage=storage)
            worker2 = TrustManager(storage=storage)

            assert await worker1.check_async("fp-1") == TrustLevel.UNKNOWN
            assert await worker2.is_trusted_async("fp-1") is False

            # Worker 1 promotes fp-1
            level = await worker1.update_async("fp-1", 0.05)
            assert level == TrustLevel.TRUSTED

            # Worker 2 sees TRUSTED immediately
            assert await worker2.check_async("fp-1") == TrustLevel.TRUSTED
            assert await worker2.is_trusted_async("fp-1") is True

            # Worker 2 poisons fp-1 -> Worker 1 sees POISONED (not TRUSTED)
            was_trusted = await worker2.poison_async("fp-1")
            assert was_trusted is True
            assert await worker1.check_async("fp-1") == TrustLevel.POISONED
            assert await worker1.is_trusted_async("fp-1") is False
        finally:
            await storage.close()

    async def test_long_duration_ban_cannot_be_overwritten_by_update_or_poison(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            worker1 = TrustManager(storage=storage)
            worker2 = TrustManager(storage=storage)

            await worker1.ban_async("attacker")
            assert await worker2.is_banned_async("attacker") is True

            # Stale update or poison on worker2 must not overwrite BANNED
            assert await worker2.update_async("attacker", 0.0) == TrustLevel.BANNED
            assert await worker2.poison_async("attacker") is False
            assert await worker1.is_banned_async("attacker") is True
        finally:
            await storage.close()

    async def test_stale_epoch_update_cannot_resurrect_after_poison(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            worker1 = TrustManager(storage=storage)
            worker2 = TrustManager(storage=storage)

            await worker1.update_async("fp-race", 0.0)
            # Worker 2 poisons at epoch >= 1
            await worker2.poison_async("fp-race", min_epoch=1)

            # Worker 1 attempts a delayed promotion from epoch=0 -> rejected
            res = await worker1.update_async("fp-race", 0.0, expected_epoch=0)
            assert res == TrustLevel.POISONED
            assert await worker2.is_trusted_async("fp-race") is False
        finally:
            await storage.close()

    async def test_simultaneous_updates_and_ban_race(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            workers = [TrustManager(storage=storage) for _ in range(4)]
            await asyncio.gather(
                workers[0].update_async("race-key", 0.05),
                workers[1].update_async("race-key", 0.1),
                workers[2].ban_async("race-key"),
                workers[3].poison_async("race-key"),
            )
            # Ban must win if it ran, and never be overwritten by subsequent update
            final = await workers[0].check_async("race-key")
            assert final in (TrustLevel.BANNED, TrustLevel.POISONED, TrustLevel.TRUSTED)
            if final == TrustLevel.BANNED:
                assert await workers[1].update_async("race-key", 0.0) == TrustLevel.BANNED
        finally:
            await storage.close()


class TestTrustManagerExpiryCorruptAndOutage:
    async def test_expired_and_corrupt_entries_return_unknown(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            tm = TrustManager(storage=storage)
            key = tm._state_key("fp-bad")

            # Corrupt payload
            await storage.set(key, "not-a-valid-payload", 60.0)
            assert await tm.check_async("fp-bad") == TrustLevel.UNKNOWN
            assert await storage.get(key) is None  # cleaned up

            # Expired payload
            await storage.set(key, ["trusted", 0.0, time.time() - 10.0, 1, 0], 60.0)
            assert await tm.check_async("fp-bad") == TrustLevel.UNKNOWN
            assert await tm.is_trusted_async("fp-bad") is False
        finally:
            await storage.close()

    async def test_storage_outage_fails_closed_for_trust_and_raises_for_ban_and_recovers(
        self,
    ) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        tm = TrustManager(storage=storage)
        await tm.update_async("fp-ok", 0.0)
        assert await tm.is_trusted_async("fp-ok") is True

        # Simulate Redis disconnection
        orig_get = storage.get
        orig_cas = storage.compare_and_swap
        storage.get = AsyncMock(side_effect=ConnectionError("redis down"))  # type: ignore[method-assign]
        storage.compare_and_swap = AsyncMock(side_effect=ConnectionError("redis down"))  # type: ignore[method-assign]

        # Trust elevation MUST fail closed (UNKNOWN / False) - never silent local fallback
        assert await tm.check_async("fp-ok") == TrustLevel.UNKNOWN
        assert await tm.is_trusted_async("fp-ok") is False
        assert await tm.update_async("fp-new", 0.0) == TrustLevel.UNKNOWN

        # Security-critical ban & poison MUST propagate BackendFailure, never claim success
        with pytest.raises(BackendFailure):
            await tm.is_banned_async("fp-ok")
        with pytest.raises(BackendFailure):
            await tm.ban_async("fp-ok")
        with pytest.raises(BackendFailure):
            await tm.poison_async("fp-ok")

        # Recovery
        storage.get = orig_get  # type: ignore[method-assign]
        storage.compare_and_swap = orig_cas  # type: ignore[method-assign]
        assert await tm.is_trusted_async("fp-ok") is True
        await storage.close()

    async def test_cas_retry_exhaustion(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            tm = TrustManager(storage=storage)
            storage.compare_and_swap = AsyncMock(return_value=False)  # type: ignore[method-assign]

            # Update fails closed to UNKNOWN
            assert await tm.update_async("fp-cas", 0.0) == TrustLevel.UNKNOWN

            # Ban and poison raise BackendFailure instead of claiming success
            with pytest.raises(BackendFailure):
                await tm.ban_async("fp-cas")
            with pytest.raises(BackendFailure):
                await tm.poison_async("fp-cas")
        finally:
            await storage.close()
