"""Regression tests proving dynamic limit changes never grant a fresh quota."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from drogue.adapters.fastapi import DrogueLimiter
from drogue.core.config import DrogueConfig
from drogue.core.rules.rule import AlgorithmType, RateLimitRule
from drogue.core.storage.memory import MemoryStorage


def _make_app(config: DrogueConfig) -> tuple[FastAPI, DrogueLimiter]:
    app = FastAPI()
    limiter = DrogueLimiter(app, config=config)
    return app, limiter


class TestAdaptiveLimitNoFreshQuota:
    @pytest.mark.parametrize(
        "algorithm",
        [
            AlgorithmType.FIXED_WINDOW,
            AlgorithmType.SLIDING_WINDOW,
        ],
    )
    def test_adaptive_drop_and_recovery_never_resets_quota(
        self, algorithm: AlgorithmType
    ) -> None:
        """Exhausting 6/10, dropping limit to 5, then recovering to 10 must not grant fresh quota."""
        config = DrogueConfig(adaptive_enabled=True)
        app, limiter = _make_app(config)

        @app.get("/items")
        @limiter.limit("10/minute", algorithm=algorithm)
        async def items() -> dict[str, bool]:
            return {"ok": True}

        client = TestClient(app)

        # Normal load: effective_limit = 10; consume 6 requests
        with patch.object(limiter._adaptive, "get_effective_limit", return_value=10):
            for _ in range(6):
                assert client.get("/items").status_code == 200

        # Load spike: effective_limit drops to 5; client already used 6 -> must deny immediately
        with patch.object(limiter._adaptive, "get_effective_limit", return_value=5):
            resp = client.get("/items")
            assert resp.status_code == 429
            assert resp.headers["X-RateLimit-Limit"] == "5"

        # Load recovers: effective_limit returns to 10; only 4 remain (NOT a fresh 10)
        with patch.object(limiter._adaptive, "get_effective_limit", return_value=10):
            for _ in range(4):
                assert client.get("/items").status_code == 200
            assert client.get("/items").status_code == 429

    def test_token_bucket_adaptive_oscillation_never_mints_tokens(self) -> None:
        """Oscillating 10 -> 5 -> 10 on TokenBucket allows at most 10 total requests, never 21."""
        config = DrogueConfig(adaptive_enabled=True)
        app, limiter = _make_app(config)

        @app.get("/tb-adapt")
        @limiter.limit("10/minute", algorithm=AlgorithmType.TOKEN_BUCKET)
        async def tb_adapt() -> dict[str, bool]:
            return {"ok": True}

        client = TestClient(app)

        # Spend 6 of 10 tokens (4 remaining)
        with patch.object(limiter._adaptive, "get_effective_limit", return_value=10):
            for _ in range(6):
                assert client.get("/tb-adapt").status_code == 200

        # Drop limit to 5: only the 4 remaining tokens can be spent (not 5)
        with patch.object(limiter._adaptive, "get_effective_limit", return_value=5):
            for _ in range(4):
                assert client.get("/tb-adapt").status_code == 200
            assert client.get("/tb-adapt").status_code == 429

        # Recover limit to 10: 0 tokens remain, so still 429 (not a fresh 10)
        with patch.object(limiter._adaptive, "get_effective_limit", return_value=10):
            assert client.get("/tb-adapt").status_code == 429


class TestTrustMultiplierNoFreshQuota:
    def test_token_bucket_trust_promotion_does_not_mint_free_tokens(self) -> None:
        """Spending 2/2 tokens then promoting to 4/min must NOT grant 4 new tokens."""
        config = DrogueConfig(
            trust_enabled=True,
            trust_success_threshold=2,
            trust_limit_multiplier=2.0,
        )
        app, limiter = _make_app(config)

        @app.get("/tb")
        @limiter.limit("2/minute", algorithm=AlgorithmType.TOKEN_BUCKET)
        async def tb() -> dict[str, bool]:
            return {"ok": True}

        client = TestClient(app)
        assert client.get("/tb").status_code == 200
        assert client.get("/tb").status_code == 200  # promotes to TRUSTED
        assert limiter.get_trust_manager().is_trusted("testclient") is True

        # Same bucket still has ~0 tokens; must deny instead of granting a fresh 4-token bucket
        resp = client.get("/tb")
        assert resp.status_code == 429
        assert resp.headers["X-RateLimit-Limit"] == "4"

    @pytest.mark.parametrize(
        "algorithm",
        [AlgorithmType.FIXED_WINDOW, AlgorithmType.SLIDING_WINDOW],
    )
    def test_window_trust_promotion_preserves_prior_count(
        self, algorithm: AlgorithmType
    ) -> None:
        """2 used before promotion + 2 after promotion = 4 total, then 429."""
        config = DrogueConfig(
            trust_enabled=True,
            trust_success_threshold=2,
            trust_limit_multiplier=2.0,
        )
        app, limiter = _make_app(config)

        @app.get("/win")
        @limiter.limit("2/minute", algorithm=algorithm)
        async def win() -> dict[str, bool]:
            return {"ok": True}

        client = TestClient(app)
        assert client.get("/win").status_code == 200
        assert client.get("/win").status_code == 200  # promotes to TRUSTED

        third = client.get("/win")
        assert third.status_code == 200
        assert third.headers["X-RateLimit-Limit"] == "4"
        assert client.get("/win").status_code == 200
        # 5th request exceeds the 4/minute limit
        assert client.get("/win").status_code == 429


class TestRandomizerNoFreshQuota:
    def test_rotating_session_ids_fixed_window_cannot_bypass_limit(self) -> None:
        """Switching X-Session-ID to trigger different multipliers shares the same counter."""
        config = DrogueConfig(randomizer_enabled=True)
        app, limiter = _make_app(config)

        @app.get("/rand")
        @limiter.limit("10/minute", algorithm=AlgorithmType.FIXED_WINDOW)
        async def rand_endpoint() -> dict[str, bool]:
            return {"ok": True}

        client = TestClient(app)

        # Force session-a to get 0.5x (limit 5) and session-b to get 1.0x (limit 10)
        from types import SimpleNamespace

        def fake_params(session_id: str) -> SimpleNamespace:
            mult = 0.5 if session_id == "sess-a" else 1.0
            return SimpleNamespace(rate_limit_multiplier=mult)

        with patch.object(limiter._randomizer, "get_session_params", side_effect=fake_params):
            # Exhaust 5 requests under sess-a
            for _ in range(5):
                assert client.get("/rand", headers={"X-Session-ID": "sess-a"}).status_code == 200
            assert client.get("/rand", headers={"X-Session-ID": "sess-a"}).status_code == 429

            # Switching to sess-b (limit 10) only has 5 remaining (10 - 5), NOT a fresh 10
            for _ in range(5):
                assert client.get("/rand", headers={"X-Session-ID": "sess-b"}).status_code == 200
            assert client.get("/rand", headers={"X-Session-ID": "sess-b"}).status_code == 429

    def test_rotating_session_ids_token_bucket_cannot_mint_tokens(self) -> None:
        """Exhausting TokenBucket under sess-a and rotating to sess-b does not mint tokens."""
        config = DrogueConfig(randomizer_enabled=True)
        app, limiter = _make_app(config)

        @app.get("/rand-tb")
        @limiter.limit("10/minute", algorithm=AlgorithmType.TOKEN_BUCKET)
        async def rand_tb() -> dict[str, bool]:
            return {"ok": True}

        client = TestClient(app)
        from types import SimpleNamespace

        def fake_params(session_id: str) -> SimpleNamespace:
            mult = 0.5 if session_id == "sess-a" else 1.0
            return SimpleNamespace(rate_limit_multiplier=mult)

        with patch.object(limiter._randomizer, "get_session_params", side_effect=fake_params):
            for _ in range(5):
                assert client.get("/rand-tb", headers={"X-Session-ID": "sess-a"}).status_code == 200
            assert client.get("/rand-tb", headers={"X-Session-ID": "sess-a"}).status_code == 429

            # Switching to sess-b (limit 10) still sees 0 remaining tokens -> 429
            resp = client.get("/rand-tb", headers={"X-Session-ID": "sess-b"})
            assert resp.status_code == 429
            assert resp.headers["X-RateLimit-Limit"] == "10"


class TestTimeWindowAndConcurrency:
    async def test_fixed_window_resets_after_window_expires(self) -> None:
        """Advancing past the window resets the counter even after dynamic limit changes."""
        app = FastAPI()
        storage = MemoryStorage()
        await storage.initialize()
        limiter = DrogueLimiter(
            app,
            storage=storage,
            config=DrogueConfig(adaptive_enabled=True),
        )
        rule = RateLimitRule(limit=4, window=10, algorithm=AlgorithmType.FIXED_WINDOW)

        t = 1000.0
        with patch("drogue.utils.time.time.monotonic", side_effect=lambda: t):
            with patch.object(limiter._adaptive, "get_effective_limit", return_value=2):
                r1 = await limiter._check("1.2.3.4", rule, route_key="GET:/w")
                r2 = await limiter._check("1.2.3.4", rule, route_key="GET:/w")
                r3 = await limiter._check("1.2.3.4", rule, route_key="GET:/w")
                assert (r1.allowed, r2.allowed, r3.allowed) == (True, True, False)

            # Advance into next 10s window
            t = 1011.0
            with patch.object(limiter._adaptive, "get_effective_limit", return_value=4):
                results = [
                    await limiter._check("1.2.3.4", rule, route_key="GET:/w")
                    for _ in range(5)
                ]
                assert [r.allowed for r in results] == [True, True, True, True, False]

        await storage.close()

    async def test_concurrent_requests_during_limit_changes_cannot_over_admit(self) -> None:
        """Concurrent requests sharing a stable key cannot exceed the effective limit."""
        app = FastAPI()
        storage = MemoryStorage()
        await storage.initialize()
        limiter = DrogueLimiter(
            app,
            storage=storage,
            config=DrogueConfig(adaptive_enabled=True),
        )
        rule = RateLimitRule(limit=10, window=60, algorithm=AlgorithmType.FIXED_WINDOW)

        # First 3 requests under normal limit=10
        with patch.object(limiter._adaptive, "get_effective_limit", return_value=10):
            for _ in range(3):
                assert (await limiter._check("10.0.0.1", rule, route_key="GET:/c")).allowed

        # Drop limit to 5 and fire 20 concurrent requests -> at most 2 more allowed (5 total)
        with patch.object(limiter._adaptive, "get_effective_limit", return_value=5):
            results = await asyncio.gather(
                *[
                    limiter._check("10.0.0.1", rule, route_key="GET:/c")
                    for _ in range(20)
                ]
            )
        allowed_count = sum(1 for r in results if r.allowed)
        assert allowed_count == 2

        await storage.close()
