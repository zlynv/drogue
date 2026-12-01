"""Stage 3 tests: shared-storage ProbeDetector across multiple workers."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

from drogue.core.storage.memory import MemoryStorage
from drogue.protection.probes import ProbeDetector


class TestProbeDetectorSharedTwoWorkers:
    async def test_probe_events_distributed_across_workers(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            w1 = ProbeDetector(storage=storage, probe_threshold=3)
            w2 = ProbeDetector(storage=storage, probe_threshold=3)

            now = time.time()
            await w1.record_async("scanner-1", "/.env", 404, timestamp=now)
            assert await w2.is_probing_async("scanner-1") is False

            await w2.record_async("scanner-1", "/wp-admin", 404, timestamp=now + 1)
            assert await w1.is_probing_async("scanner-1") is False

            # 3rd unique 404 on worker 1 triggers probe across both workers
            await w1.record_async("scanner-1", "/admin/config", 404, timestamp=now + 2)
            assert await w1.is_probing_async("scanner-1") is True
            assert await w2.is_probing_async("scanner-1") is True
        finally:
            await storage.close()

    async def test_max_tracked_paths_and_oversized_inputs_bounded(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            detector = ProbeDetector(storage=storage, max_tracked_paths=5, probe_threshold=3)
            huge_client = "c" * 500 + "\x00\n"
            now = time.time()

            for i in range(20):
                huge_path = f"/api/v1/{'x' * 500}/{i}?secret=1\r\n"
                await detector.record_async(huge_client, huge_path, 404, timestamp=now)

            # Client key is bounded (hashed)
            wkey = detector._win_key(huge_client)
            assert len(wkey) < 80
            win_state = await storage.get(wkey)
            assert isinstance(win_state, list)
            # Tracked paths capped at max_tracked_paths=5
            assert len(win_state[0]) == 5
            assert all(len(p) <= 64 for p in win_state[0])
            assert win_state[2] == 20  # total_count still accurate
        finally:
            await storage.close()


class TestProbeDetectorExpiryOutageAndCAS:
    async def test_expired_and_corrupt_probe_state_handled(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            d = ProbeDetector(storage=storage, window=10.0)
            skey = d._signal_key("c1")
            await storage.set(skey, "corrupt", 60.0)
            assert await d.is_probing_async("c1") is False
            assert await storage.get(skey) is None

            # Expired signal
            await storage.set(skey, [3, 3, 3, 1.0, time.time() - 20.0], 60.0)
            assert await d.is_probing_async("c1") is False
        finally:
            await storage.close()

    async def test_storage_outage_degrades_gracefully_and_recovers(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        d = ProbeDetector(storage=storage, probe_threshold=3)
        now = time.time()
        for p in ("/a", "/b", "/c"):
            await d.record_async("c2", p, 404, timestamp=now)
        assert await d.is_probing_async("c2") is True

        orig_get = storage.get
        storage.get = AsyncMock(side_effect=ConnectionError("redis down"))  # type: ignore[method-assign]
        # Best-effort: does not crash, returns False during outage
        assert await d.is_probing_async("c2") is False
        await d.record_async("c3", "/x", 404, timestamp=now)

        # Recovery
        storage.get = orig_get  # type: ignore[method-assign]
        assert await d.is_probing_async("c2") is True
        await storage.close()

    async def test_cas_retry_exhaustion_does_not_crash(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        try:
            d = ProbeDetector(storage=storage)
            storage.compare_and_swap = AsyncMock(return_value=False)  # type: ignore[method-assign]
            await d.record_async("c4", "/a", 404)
            assert await d.is_probing_async("c4") is False
        finally:
            await storage.close()
