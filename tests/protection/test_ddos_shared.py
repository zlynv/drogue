"""Stage 4 tests: shared-storage DDoSDetector across multiple workers."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

from drogue.core.storage.memory import MemoryStorage
from drogue.protection.ddos import DDoSDetector


class TestDDoSDetectorSharedTwoWorkers:
    async def test_distributed_flood_detected_across_workers(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            w1 = DDoSDetector(
                storage=storage,
                window=60.0,
                z_threshold=2.5,
                min_clients=5,
                min_rate_samples=3,
                recompute_interval=0.0,
            )
            w2 = DDoSDetector(
                storage=storage,
                window=60.0,
                z_threshold=2.5,
                min_clients=5,
                min_rate_samples=3,
                recompute_interval=0.0,
            )

            # 6 normal peers split across worker 1 and worker 2 (4 requests each)
            for i in range(6):
                worker = w1 if i % 2 == 0 else w2
                for _ in range(4):
                    await worker.record_async(f"normal-{i}")

            # Attacker splits 60 requests across worker 1 and worker 2
            for j in range(60):
                worker = w1 if j % 2 == 0 else w2
                await worker.record_async("flooder")

            # Both workers see the distributed flood as anomalous, normal peers pass
            assert await w1.is_anomalous_async("flooder") is True
            assert await w2.is_anomalous_async("flooder") is True
            assert await w1.is_anomalous_async("normal-0") is False
            assert await w2.is_anomalous_async("normal-1") is False
        finally:
            await storage.close()

    async def test_high_cardinality_peers_bounded_and_low_sample_ignored(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            d = DDoSDetector(
                storage=storage,
                max_shared_peers=10,
                min_clients=5,
                min_rate_samples=3,
                recompute_interval=0.0,
            )
            # 25 one-request bot IPs: should NOT pollute peers/dist
            for i in range(25):
                await d.record_async(f"bot-{i}")
            assert await storage.get(d._peers_key("http")) is None
            assert await d.is_anomalous_async("bot-0") is False

            # 15 active peers (>= min_rate_samples): peers list bounded to max_shared_peers=10
            for i in range(15):
                for _ in range(3):
                    await d.record_async(f"peer-{i}")
            peers_raw = await storage.get(d._peers_key("http"))
            assert isinstance(peers_raw, list)
            assert len(peers_raw) == 10
        finally:
            await storage.close()


class TestDDoSDetectorStaleOutageAndCAS:
    async def test_stale_missing_and_corrupt_dist_never_flags_anomalous(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            d = DDoSDetector(
                storage=storage,
                window=60.0,
                min_clients=5,
                min_rate_samples=3,
                recompute_interval=1.0,
            )
            for _ in range(20):
                await d.record_async("client-x")

            # Missing / insufficient peers (< min_clients)
            assert await d.is_anomalous_async("client-x") is False

            # Corrupt dist
            await storage.set(d._dist_key("http"), "bad-dist", 60.0)
            d._cached_shared_dist.clear()
            assert await d.is_anomalous_async("client-x") is False

            # Stale dist (updated_at far in the past)
            await storage.set(
                d._dist_key("http"),
                [10, 0.05, 0.01, True, time.time() - 120.0],
                60.0,
            )
            d._cached_shared_dist.clear()
            assert await d.is_anomalous_async("client-x") is False
        finally:
            await storage.close()

    async def test_storage_outage_degrades_gracefully_and_recovers(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        d = DDoSDetector(
            storage=storage,
            window=60.0,
            z_threshold=2.5,
            min_clients=5,
            min_rate_samples=3,
            recompute_interval=0.0,
        )
        for i in range(6):
            for _ in range(4):
                await d.record_async(f"n-{i}")
        for _ in range(60):
            await d.record_async("bad")
        assert await d.is_anomalous_async("bad") is True

        # Simulate outage
        orig_get = storage.get
        orig_incr = storage.increment_by
        storage.get = AsyncMock(side_effect=ConnectionError("redis down"))  # type: ignore[method-assign]
        storage.increment_by = AsyncMock(side_effect=ConnectionError("redis down"))  # type: ignore[method-assign]
        d._cached_shared_dist.clear()

        assert await d.is_anomalous_async("bad") is False
        await d.record_async("other")  # must not raise

        # Recovery
        storage.get = orig_get  # type: ignore[method-assign]
        storage.increment_by = orig_incr  # type: ignore[method-assign]
        assert await d.is_anomalous_async("bad") is True
        await storage.close()

    async def test_cas_retry_exhaustion_does_not_crash(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            d = DDoSDetector(storage=storage, recompute_interval=0.0)
            storage.compare_and_swap = AsyncMock(return_value=False)  # type: ignore[method-assign]
            for _ in range(5):
                await d.record_async("c-cas")
            assert await d.is_anomalous_async("c-cas") is False
        finally:
            await storage.close()
