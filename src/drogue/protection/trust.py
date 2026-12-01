"""Trust State Machine for tiered processing pipeline.

Implements the tiered processing concept where trusted users skip
expensive evaluation steps, dramatically improving throughput.

Trust State Machine:
  UNKNOWN → [first request, full evaluation] → EVALUATED
  EVALUATED → [score < 0.2] → TRUSTED (cached 4h)
  EVALUATED → [score 0.2-0.5] → STANDARD (cached 30min)
  EVALUATED → [score > 0.5] → SUSPICIOUS (never cached)

  TRUSTED → [any anomaly] → POISONED → UNKNOWN
  TRUSTED → [4h elapsed] → UNKNOWN (re-evaluate)
  TRUSTED → [global fingerprint ban received] → BANNED

Impact: 60-70% of requests go from ~43μs to ~5μs (9x improvement).
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from drogue.core.errors import BackendFailure

if TYPE_CHECKING:
    from drogue.core.abstracts import Storage

logger = logging.getLogger("drogue.trust")

# Long-duration TTL used for shared-storage bans (10 years). Storage backends
# require a finite numeric TTL; this is a long-duration ban, not permanent.
_LONG_BAN_TTL = 315360000.0
_CAS_MAX_RETRIES = 5


class TrustLevel(Enum):
    """Trust levels for the tiered processing pipeline."""

    UNKNOWN = "unknown"
    EVALUATED = "evaluated"
    TRUSTED = "trusted"
    STANDARD = "standard"
    SUSPICIOUS = "suspicious"
    POISONED = "poisoned"
    BANNED = "banned"


@dataclass
class TrustState:
    """State of a fingerprint in the trust cache."""

    level: TrustLevel
    created_at: float
    expires_at: float | None
    score: float = 0.0
    request_count: int = 0
    anomaly_count: int = 0

    @property
    def expired(self) -> bool:
        if self.expires_at is None:
            return False
        return time.monotonic() >= self.expires_at

    @property
    def age(self) -> float:
        return time.monotonic() - self.created_at


class TrustManager:
    """In-process trust cache with poison-pill invalidation.

    Manages trust states for fingerprints, enabling tiered processing
    where trusted users skip expensive evaluation steps.

    Usage:
        trust = TrustManager()

        # Check trust level
        level = trust.check("fingerprint_abc123")
        if level == TrustLevel.TRUSTED:
            # Skip expensive checks (~5μs)
            return RateLimitResult(allowed=True, tier=0)

        # After full evaluation, update trust
        score = compute_trust_score(context, result)
        trust.update("fingerprint_abc123", score)

        # Instant invalidation on anomaly
        trust.poison("fingerprint_abc123")
    """

    def __init__(
        self,
        max_fingerprints: int = 100_000,
        trusted_ttl: float = 14400.0,  # 4 hours
        standard_ttl: float = 1800.0,  # 30 minutes
        score_threshold_trusted: float = 0.2,
        score_threshold_standard: float = 0.5,
        storage: Storage | None = None,
    ):
        """Initialize the trust manager.

        Args:
            max_fingerprints: Maximum number of fingerprints to cache.
            trusted_ttl: TTL for TRUSTED fingerprints (seconds).
            standard_ttl: TTL for STANDARD fingerprints (seconds).
            score_threshold_trusted: Score below which fingerprint is TRUSTED.
            score_threshold_standard: Score below which fingerprint is STANDARD.
            storage: Optional shared Storage backend for multi-worker deployments.
        """
        self.max_fingerprints = max_fingerprints
        self.trusted_ttl = trusted_ttl
        self.standard_ttl = standard_ttl
        self.score_threshold_trusted = score_threshold_trusted
        self.score_threshold_standard = score_threshold_standard
        self.storage = storage

        self._lock = threading.RLock()
        self._states: dict[str, TrustState] = {}
        self._access_order: OrderedDict[str, None] = OrderedDict()

        # Statistics
        self._stats = {
            "total_checks": 0,
            "trusted_hits": 0,
            "standard_hits": 0,
            "unknown_misses": 0,
            "poison_count": 0,
        }

    def check(self, fingerprint: str) -> TrustLevel:
        """Check the trust level of a fingerprint.

        Args:
            fingerprint: The client fingerprint to check.

        Returns:
            The current trust level.
        """
        if self.storage is not None:
            from drogue.utils.async_utils import run_async

            return run_async(self.check_async(fingerprint))
        with self._lock:
            self._stats["total_checks"] += 1

            state = self._states.get(fingerprint)
            if state is None:
                self._stats["unknown_misses"] += 1
                return TrustLevel.UNKNOWN

            if state.expired:
                del self._states[fingerprint]
                if fingerprint in self._access_order:
                    del self._access_order[fingerprint]
                self._stats["unknown_misses"] += 1
                return TrustLevel.UNKNOWN

            # Update access order (LRU)
            if fingerprint in self._access_order:
                self._access_order.move_to_end(fingerprint)
            else:
                self._access_order[fingerprint] = None

            if state.level == TrustLevel.TRUSTED:
                self._stats["trusted_hits"] += 1
            elif state.level == TrustLevel.STANDARD:
                self._stats["standard_hits"] += 1

            return state.level

    def is_trusted(self, fingerprint: str) -> bool:
        """Check if a fingerprint is trusted (shortcut for tier 0)."""
        return self.check(fingerprint) == TrustLevel.TRUSTED

    def update(self, fingerprint: str, score: float) -> TrustLevel:
        """Update trust level after full evaluation.

        Args:
            fingerprint: The client fingerprint.
            score: Trust score (0.0 = fully trusted, 1.0 = fully suspicious).

        Returns:
            The new trust level.
        """
        with self._lock:
            now = time.monotonic()

            if score < self.score_threshold_trusted:
                level = TrustLevel.TRUSTED
                ttl = self.trusted_ttl
            elif score < self.score_threshold_standard:
                level = TrustLevel.STANDARD
                ttl = self.standard_ttl
            else:
                level = TrustLevel.SUSPICIOUS
                # Suspicious clients are re-evaluated on every request -
                # never cached (a permanent entry would occupy LRU capacity
                # and freeze a stale verdict).
                return level

            state = TrustState(
                level=level,
                created_at=now,
                expires_at=now + ttl if ttl else None,
                score=score,
            )

            self._states[fingerprint] = state

            # Update access order
            if fingerprint in self._access_order:
                self._access_order.move_to_end(fingerprint)
            else:
                self._access_order[fingerprint] = None

            # Evict if over capacity
            self._evict_if_needed()

            logger.debug(
                "trust_update fingerprint=%s score=%.3f level=%s ttl=%s",
                fingerprint,
                score,
                level.value,
                ttl,
            )

            return level

    def poison(self, fingerprint: str) -> bool:
        """Instant invalidation on anomaly detection.

        Args:
            fingerprint: The fingerprint to poison.

        Returns:
            True if there was a state to poison.
        """
        with self._lock:
            state = self._states.pop(fingerprint, None)
            if fingerprint in self._access_order:
                del self._access_order[fingerprint]

            if state and state.level == TrustLevel.TRUSTED:
                self._stats["poison_count"] += 1
                logger.info(
                    "trust_poison fingerprint=%s previous_level=%s score=%.3f",
                    fingerprint,
                    state.level.value,
                    state.score,
                )
                return True

            return False

    def ban(self, fingerprint: str) -> None:
        """Permanently ban a fingerprint."""
        with self._lock:
            self._states[fingerprint] = TrustState(
                level=TrustLevel.BANNED,
                created_at=time.monotonic(),
                expires_at=None,
                score=1.0,
            )

    def is_banned(self, fingerprint: str) -> bool:
        """Check if a fingerprint is banned."""
        if self.storage is not None:
            from drogue.utils.async_utils import run_async

            return run_async(self.is_banned_async(fingerprint))
        return self.check(fingerprint) == TrustLevel.BANNED

    def get_state(self, fingerprint: str) -> TrustState | None:
        """Get the full trust state for a fingerprint."""
        with self._lock:
            state = self._states.get(fingerprint)
            if state and state.expired:
                del self._states[fingerprint]
                if fingerprint in self._access_order:
                    del self._access_order[fingerprint]
                return None
            return state

    def get_stats(self) -> dict[str, Any]:
        """Get trust manager statistics."""
        with self._lock:
            total = self._stats["total_checks"]
            return {
                "total_checks": total,
                "trusted_hits": self._stats["trusted_hits"],
                "standard_hits": self._stats["standard_hits"],
                "unknown_misses": self._stats["unknown_misses"],
                "poison_count": self._stats["poison_count"],
                "trusted_rate": (
                    self._stats["trusted_hits"] / total if total > 0 else 0.0
                ),
                "cached_fingerprints": len(self._states),
                "max_fingerprints": self.max_fingerprints,
            }

    def clear(self) -> int:
        """Clear all trust states. Returns count of states cleared."""
        with self._lock:
            count = len(self._states)
            self._states.clear()
            self._access_order.clear()
            return count

    def _evict_if_needed(self) -> None:
        """Evict oldest entries if over capacity."""
        while len(self._states) > self.max_fingerprints:
            if not self._access_order:
                break
            oldest_key, _ = self._access_order.popitem(last=False)
            self._states.pop(oldest_key, None)

    # ------------------------------------------------------------------
    # Shared-storage async API (multi-worker safe)
    # ------------------------------------------------------------------

    @staticmethod
    def _state_key(fingerprint: str) -> str:
        return f"drogue:trust:state:{fingerprint}"

    @staticmethod
    def _parse_shared_state(
        raw: Any, now: float
    ) -> tuple[TrustLevel, float, float | None, int, int] | None:
        """Parse [level, score, expires_at, version, epoch] from shared storage.

        Returns None if absent, corrupt, or expired.
        """
        if raw is None:
            return None
        if not isinstance(raw, (list, tuple)) or len(raw) != 5:
            return None
        level_str, score_raw, expires_raw, version_raw, epoch_raw = raw
        try:
            level = TrustLevel(str(level_str))
            score = float(score_raw)
            expires_at = float(expires_raw) if expires_raw is not None else None
            version = int(version_raw)
            epoch = int(epoch_raw)
        except (ValueError, TypeError):
            return None
        if expires_at is not None and now >= expires_at:
            return None
        return level, score, expires_at, version, epoch

    async def _cleanup_invalid_key(self, key: str) -> None:
        """Best-effort deletion of corrupt or expired shared trust records."""
        assert self.storage is not None
        with contextlib.suppress(Exception):
            await self.storage.delete(key)

    async def check_async(self, fingerprint: str) -> TrustLevel:
        """Check trust level in shared storage (fail-closed to UNKNOWN on error)."""
        if self.storage is None:
            return self.check(fingerprint)

        key = self._state_key(fingerprint)
        try:
            raw = await self.storage.get(key)
        except Exception as exc:
            logger.warning("trust_check_storage_error fingerprint=%s err=%s", fingerprint, exc)
            return TrustLevel.UNKNOWN

        now = time.time()
        parsed = self._parse_shared_state(raw, now)
        if parsed is None:
            if raw is not None:
                await self._cleanup_invalid_key(key)
            return TrustLevel.UNKNOWN
        return parsed[0]

    async def is_trusted_async(self, fingerprint: str) -> bool:
        """Check if fingerprint is TRUSTED in shared storage (fail-closed False on error)."""
        return await self.check_async(fingerprint) == TrustLevel.TRUSTED

    async def is_banned_async(self, fingerprint: str) -> bool:
        """Check if fingerprint is BANNED in shared storage.

        Propagates BackendFailure on storage outages so callers can apply
        their configured fail-closed policy.
        """
        if self.storage is None:
            return self.is_banned(fingerprint)

        key = self._state_key(fingerprint)
        try:
            raw = await self.storage.get(key)
        except BackendFailure:
            raise
        except Exception as exc:
            raise BackendFailure(
                message=f"Trust ban check storage error: {exc}",
                backend=self.storage.__class__.__name__,
                original_error=exc,
            ) from exc

        parsed = self._parse_shared_state(raw, time.time())
        if parsed is None:
            if raw is not None:
                await self._cleanup_invalid_key(key)
            return False
        return parsed[0] == TrustLevel.BANNED

    async def update_async(
        self,
        fingerprint: str,
        score: float,
        expected_epoch: int | None = None,
    ) -> TrustLevel:
        """Atomically update trust level in shared storage via bounded CAS.

        Never overwrites BANNED state or advances past a newer violation epoch.
        Fails closed to UNKNOWN on storage error or CAS exhaustion.
        """
        if self.storage is None:
            return self.update(fingerprint, score)

        if score < self.score_threshold_trusted:
            target_level = TrustLevel.TRUSTED
            ttl = self.trusted_ttl
        elif score < self.score_threshold_standard:
            target_level = TrustLevel.STANDARD
            ttl = self.standard_ttl
        else:
            return TrustLevel.SUSPICIOUS

        key = self._state_key(fingerprint)
        for _ in range(_CAS_MAX_RETRIES):
            try:
                raw = await self.storage.get(key)
            except Exception as exc:
                logger.warning("trust_update_storage_error fingerprint=%s err=%s", fingerprint, exc)
                return TrustLevel.UNKNOWN

            now = time.time()
            parsed = self._parse_shared_state(raw, now)
            if parsed is not None:
                cur_level, _, _, version, epoch = parsed
                if cur_level == TrustLevel.BANNED:
                    return TrustLevel.BANNED
                if expected_epoch is not None and epoch > expected_epoch:
                    # A violation/poison happened after the caller's streak read.
                    return cur_level
                expected = raw
                new_version = version + 1
                new_epoch = epoch
            else:
                # Key is absent, corrupt, or expired. If corrupt/expired, delete first
                # so create-if-absent CAS (expected=None) can succeed cleanly.
                if raw is not None:
                    await self._cleanup_invalid_key(key)
                expected = None
                new_version = 1
                new_epoch = expected_epoch or 0

            new_payload = [
                target_level.value,
                float(score),
                now + ttl if ttl else None,
                new_version,
                new_epoch,
            ]
            try:
                if await self.storage.compare_and_swap(key, expected, new_payload, ttl):
                    return target_level
            except Exception as exc:
                logger.warning("trust_update_cas_error fingerprint=%s err=%s", fingerprint, exc)
                return TrustLevel.UNKNOWN

        logger.warning("trust_update_cas_exhausted fingerprint=%s", fingerprint)
        return TrustLevel.UNKNOWN

    async def poison_async(
        self, fingerprint: str, min_epoch: int | None = None
    ) -> bool:
        """Atomically write a POISONED tombstone so stale updates cannot resurrect TRUSTED.

        Raises BackendFailure if shared storage fails or CAS retries exhaust.
        """
        if self.storage is None:
            return self.poison(fingerprint)

        key = self._state_key(fingerprint)
        for _ in range(_CAS_MAX_RETRIES):
            try:
                raw = await self.storage.get(key)
            except Exception as exc:
                raise BackendFailure(
                    message=f"Trust poison storage error: {exc}",
                    backend=self.storage.__class__.__name__,
                    original_error=exc,
                ) from exc

            now = time.time()
            parsed = self._parse_shared_state(raw, now)
            if parsed is not None:
                cur_level, _, _, version, epoch = parsed
                if cur_level == TrustLevel.BANNED:
                    return False
                was_trusted = cur_level == TrustLevel.TRUSTED
                expected = raw
                new_version = version + 1
                new_epoch = max(epoch + 1, min_epoch or 0)
            else:
                if raw is not None:
                    await self._cleanup_invalid_key(key)
                was_trusted = False
                expected = None
                new_version = 1
                new_epoch = max(1, min_epoch or 0)

            tombstone = [
                TrustLevel.POISONED.value,
                1.0,
                now + self.standard_ttl,
                new_version,
                new_epoch,
            ]
            try:
                if await self.storage.compare_and_swap(
                    key, expected, tombstone, self.standard_ttl
                ):
                    if was_trusted:
                        self._stats["poison_count"] += 1
                    return was_trusted
            except Exception as exc:
                raise BackendFailure(
                    message=f"Trust poison CAS error: {exc}",
                    backend=self.storage.__class__.__name__,
                    original_error=exc,
                ) from exc

        raise BackendFailure(
            message=f"Trust poison CAS retries exhausted for {fingerprint}",
            backend=self.storage.__class__.__name__,
        )

    async def ban_async(self, fingerprint: str) -> None:
        """Atomically apply a long-duration ban in shared storage.

        Raises BackendFailure if shared storage fails or CAS retries exhaust;
        never silently reports success on write failure.
        """
        if self.storage is None:
            self.ban(fingerprint)
            return

        key = self._state_key(fingerprint)
        for _ in range(_CAS_MAX_RETRIES):
            try:
                raw = await self.storage.get(key)
            except Exception as exc:
                raise BackendFailure(
                    message=f"Trust ban storage error: {exc}",
                    backend=self.storage.__class__.__name__,
                    original_error=exc,
                ) from exc

            now = time.time()
            parsed = self._parse_shared_state(raw, now)
            if parsed is not None:
                cur_level, _, _, version, epoch = parsed
                if cur_level == TrustLevel.BANNED:
                    return
                expected = raw
                new_version = version + 1
                new_epoch = epoch + 1
            else:
                if raw is not None:
                    await self._cleanup_invalid_key(key)
                expected = None
                new_version = 1
                new_epoch = 1

            ban_payload = [
                TrustLevel.BANNED.value,
                1.0,
                None,
                new_version,
                new_epoch,
            ]
            try:
                if await self.storage.compare_and_swap(
                    key, expected, ban_payload, _LONG_BAN_TTL
                ):
                    return
            except Exception as exc:
                raise BackendFailure(
                    message=f"Trust ban CAS error: {exc}",
                    backend=self.storage.__class__.__name__,
                    original_error=exc,
                ) from exc

        raise BackendFailure(
            message=f"Trust ban CAS retries exhausted for {fingerprint}",
            backend=self.storage.__class__.__name__,
        )
