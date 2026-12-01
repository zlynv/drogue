"""End-to-end multi-worker FastAPI integration tests with shared storage."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from drogue.adapters.fastapi import DrogueLimiter
from drogue.core.config import DrogueConfig
from drogue.core.rules.rule import AlgorithmType
from drogue.core.storage.memory import MemoryStorage
from drogue.protection.trust import TrustLevel


def _make_worker(storage: MemoryStorage, config: DrogueConfig) -> tuple[FastAPI, DrogueLimiter]:
    app = FastAPI()
    limiter = DrogueLimiter(app, storage=storage, config=config)

    @app.get("/work")
    @limiter.limit("2/minute", algorithm=AlgorithmType.FIXED_WINDOW)
    async def work() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/missing-a")
    @limiter.limit("20/minute", algorithm=AlgorithmType.FIXED_WINDOW)
    async def missing_a() -> JSONResponse:
        return JSONResponse({"error": "not found"}, status_code=404)

    @app.get("/missing-b")
    @limiter.limit("20/minute", algorithm=AlgorithmType.FIXED_WINDOW)
    async def missing_b() -> JSONResponse:
        return JSONResponse({"error": "not found"}, status_code=404)

    @app.get("/missing-c")
    @limiter.limit("20/minute", algorithm=AlgorithmType.FIXED_WINDOW)
    async def missing_c() -> JSONResponse:
        return JSONResponse({"error": "not found"}, status_code=404)

    return app, limiter


class TestMultiWorkerFastAPI:
    async def test_trust_promotion_and_poison_across_two_fastapi_workers(self) -> None:
        storage = MemoryStorage()
        await storage.initialize()
        config = DrogueConfig(
            trust_enabled=True,
            trust_success_threshold=2,
            trust_limit_multiplier=2.0,
        )
        app1, limiter1 = _make_worker(storage, config)
        app2, _limiter2 = _make_worker(storage, config)

        c1 = TestClient(app1)
        c2 = TestClient(app2)

        # Request 1 on worker 1, Request 2 on worker 2 -> promotes across both
        r1 = c1.get("/work")
        assert r1.status_code == 200
        assert r1.headers["X-RateLimit-Limit"] == "2"

        r2 = c2.get("/work")
        assert r2.status_code == 200

        # Request 3 on worker 1 sees promoted limit=4 (and only 2 remaining)
        r3 = c1.get("/work")
        assert r3.status_code == 200
        assert r3.headers["X-RateLimit-Limit"] == "4"

        # Request 4 on worker 2 uses the last slot, Request 5 triggers 429 & poisons trust
        assert c2.get("/work").status_code == 200
        assert c2.get("/work").status_code == 429

        # Worker 1 now sees POISONED (not TRUSTED) in shared storage
        assert await limiter1.get_trust_manager().check_async("testclient") == TrustLevel.POISONED
        assert await limiter1.get_trust_manager().is_trusted_async("testclient") is False
        await storage.close()

    def test_probe_detection_across_two_fastapi_workers(self) -> None:
        storage = MemoryStorage()
        config = DrogueConfig(probes_enabled=True)
        app1, _ = _make_worker(storage, config)
        app2, _ = _make_worker(storage, config)

        c1 = TestClient(app1)
        c2 = TestClient(app2)

        assert c1.get("/missing-a").status_code == 404
        assert c2.get("/missing-b").status_code == 404
        assert c1.get("/missing-c").status_code == 404

        # 4th request on worker 2 is blocked by shared probe signal
        r4 = c2.get("/work")
        assert r4.status_code == 429
