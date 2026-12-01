"""Stage 2 tests: shared-storage ProtectionPipeline streak synchronization."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from drogue.core.errors import BackendFailure
from drogue.core.storage.memory import MemoryStorage
from drogue.protection.pipeline import ProtectionPipeline
from drogue.protection.trust import TrustLevel, TrustManager


class TestPipelineSharedStreaks:
    async def test_streak_accumulates_across_two_workers_and_promotes(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            p1 = ProtectionPipeline(
                trust=TrustManager(storage=storage),
                trust_success_threshold=3,
            )
            p2 = ProtectionPipeline(
                trust=TrustManager(storage=storage),
                trust_success_threshold=3,
            )

            await p1.record_success_async("client-1")
            assert await p2.trust.is_trusted_async("client-1") is False

            await p2.record_success_async("client-1")
            assert await p1.trust.is_trusted_async("client-1") is False

            # 3rd success on worker 1 promotes across both workers
            await p1.record_success_async("client-1")
            assert await p1.trust.is_trusted_async("client-1") is True
            assert await p2.trust.is_trusted_async("client-1") is True
        finally:
            await storage.close()

    async def test_violation_resets_streak_and_blocks_stale_promotion(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            p1 = ProtectionPipeline(
                trust=TrustManager(storage=storage),
                trust_success_threshold=3,
            )
            p2 = ProtectionPipeline(
                trust=TrustManager(storage=storage),
                trust_success_threshold=3,
            )

            # 2 successes -> streak=2
            await p1.record_success_async("client-2")
            await p2.record_success_async("client-2")

            # Violation on worker 2 resets streak and poisons trust
            await p2.record_violation_async("client-2")
            assert await p1.trust.check_async("client-2") == TrustLevel.POISONED

            # Next single success on worker 1 must NOT promote (needs 3 fresh successes)
            await p1.record_success_async("client-2")
            assert await p1.trust.is_trusted_async("client-2") is False
            await p2.record_success_async("client-2")
            assert await p2.trust.is_trusted_async("client-2") is False

            # 3rd consecutive clean success promotes again
            await p1.record_success_async("client-2")
            assert await p2.trust.is_trusted_async("client-2") is True
        finally:
            await storage.close()

    async def test_concurrent_success_and_violation_races(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            p1 = ProtectionPipeline(
                trust=TrustManager(storage=storage),
                trust_success_threshold=2,
            )
            p2 = ProtectionPipeline(
                trust=TrustManager(storage=storage),
                trust_success_threshold=2,
            )

            await asyncio.gather(
                p1.record_success_async("race-client"),
                p1.record_success_async("race-client"),
                p2.record_violation_async("race-client"),
            )
            # Regardless of ordering, state must be valid and consistent across workers
            level1 = await p1.trust.check_async("race-client")
            level2 = await p2.trust.check_async("race-client")
            assert level1 == level2
            assert level1 in (TrustLevel.UNKNOWN, TrustLevel.POISONED, TrustLevel.TRUSTED)
        finally:
            await storage.close()

    async def test_corrupt_streak_and_storage_failure_behavior(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            p = ProtectionPipeline(
                trust=TrustManager(storage=storage),
                trust_success_threshold=2,
            )
            await storage.set(p._streak_key("bad-streak"), "corrupt", 60.0)
            await p.record_success_async("bad-streak")
            assert await p.trust.is_trusted_async("bad-streak") is False

            # Storage outage: success must fail closed (no promotion), violation raises
            storage.get = AsyncMock(side_effect=ConnectionError("redis down"))  # type: ignore[method-assign]
            await p.record_success_async("bad-streak")
            assert await p.trust.is_trusted_async("bad-streak") is False

            with pytest.raises(BackendFailure):
                await p.record_violation_async("bad-streak")
        finally:
            await storage.close()
