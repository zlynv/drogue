"""DDoS traffic analysis using Z-score anomaly detection.

Monitors request rates per client and detects statistical outliers
that indicate DDoS attacks or scanning activity.
"""
from __future__ import annotations

import contextlib
import hashlib
import heapq
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from drogue.core.abstracts import Storage

logger = logging.getLogger("drogue.ddos")
_CAS_MAX_RETRIES = 3


@dataclass
class TrafficSample:
    """A single traffic measurement."""

    timestamp: float
    count: int


@dataclass
class DistributionStats:
    """Cross-sectional statistics of client rates using Welford's algorithm.

    Tracks mean and variance of client request rates across all active
    clients, enabling Z-score comparison of individual clients against
    the distribution of peer rates.
    """

    count: int = 0
    mean: float = 0.0
    m2: float = 0.0
    is_valid: bool = False

    @property
    def std(self) -> float:
        if self.count < 2 or not self.is_valid:
            return 0.0
        return math.sqrt(self.m2 / self.count)

    def update(self, rate: float) -> None:
        self.count += 1
        delta = rate - self.mean
        self.mean += delta / self.count
        delta2 = rate - self.mean
        self.m2 += delta * delta2

    def finalize(self) -> None:
        self.is_valid = self.count >= 2

    def stats_without(self, value: float) -> tuple[int, float, float] | None:
        """Leave-one-out statistics: (count, mean, std) excluding `value`.

        Comparing a client against a distribution that includes its own
        rate caps the achievable Z-score at ~sqrt(n) - a lone flooder among
        10 clients can never exceed it. Excluding the client under test
        removes that bias.

        Returns None if fewer than 2 samples would remain.
        """
        if not self.is_valid or self.count < 3:
            return None

        n = self.count
        total = self.mean * n
        # M2 (population) = sum(x^2) - n * mean^2  =>  sum(x^2)
        sum_sq = self.m2 + n * self.mean * self.mean

        new_n = n - 1
        new_total = total - value
        new_sum_sq = sum_sq - value * value

        if new_n < 2:
            return None

        new_mean = new_total / new_n
        variance = max(0.0, new_sum_sq / new_n - new_mean * new_mean)
        return new_n, new_mean, math.sqrt(variance)


@dataclass
class DDoSDetector:
    """Detects DDoS traffic using Z-score anomaly detection.

    Computes the distribution of request rates across all active clients
    and flags individual clients whose rate is statistically anomalous
    (high Z-score relative to the peer distribution).

    Supports both HTTP and WebSocket traffic with separate tracking.

    Algorithm:
        1. Maintain per-client request counts in time buckets
        2. Compute each client's sustained rate (req/s) over the window
        3. Compute mean and stddev across all client rates
        4. If a client's rate Z-score > threshold, flag as anomalous

    Usage:
        detector = DDoSDetector(window=60.0, z_threshold=3.0, min_clients=10)
        detector.record("192.168.1.1")
        detector.record_ws("192.168.1.1")
        is_attack = detector.is_anomalous("192.168.1.1")
    """

    window: float = 60.0
    z_threshold: float = 3.0
    min_clients: int = 10
    bucket_size: float = 1.0
    max_clients: int = 10000
    recompute_interval: float = 1.0
    min_rate_samples: int = 3
    rate_floor: float = 0.1
    storage: Storage | None = None
    max_shared_peers: int = 500

    # HTTP state
    _client_buckets: dict[str, deque[TrafficSample]] = field(default_factory=dict)
    _global_buckets: deque[TrafficSample] = field(default_factory=deque)
    _http_dist: DistributionStats = field(default_factory=DistributionStats)

    # WebSocket state
    _ws_client_buckets: dict[str, deque[TrafficSample]] = field(default_factory=dict)
    _ws_global_buckets: deque[TrafficSample] = field(default_factory=deque)
    _ws_dist: DistributionStats = field(default_factory=DistributionStats)

    # Timing & local dist cache for shared storage
    _last_cleanup: float = field(default_factory=time.monotonic)
    _last_recompute: float = field(default_factory=time.monotonic)
    _last_shared_recompute: dict[str, float] = field(default_factory=dict)
    _cached_shared_dist: dict[str, tuple[float, DistributionStats, float]] = field(
        default_factory=dict
    )

    def record(self, client_key: str) -> None:
        """Record an HTTP request from a client."""
        now = time.monotonic()
        self._maybe_cleanup(now)
        self._maybe_recompute(now)

        client_bucket = int(now / self.bucket_size)

        # Record per-client
        if client_key not in self._client_buckets:
            self._client_buckets[client_key] = deque()
        buckets = self._client_buckets[client_key]
        if buckets and buckets[-1].timestamp == client_bucket:
            buckets[-1] = TrafficSample(
                timestamp=client_bucket, count=buckets[-1].count + 1
            )
        else:
            buckets.append(TrafficSample(timestamp=client_bucket, count=1))

        # Record global
        if self._global_buckets and self._global_buckets[-1].timestamp == client_bucket:
            self._global_buckets[-1] = TrafficSample(
                timestamp=client_bucket, count=self._global_buckets[-1].count + 1
            )
        else:
            self._global_buckets.append(
                TrafficSample(timestamp=client_bucket, count=1)
            )

    def record_ws(self, client_key: str) -> None:
        """Record a WebSocket connection/message from a client."""
        now = time.monotonic()
        self._maybe_cleanup(now)
        self._maybe_recompute(now)

        client_bucket = int(now / self.bucket_size)

        # Record per-client WebSocket
        if client_key not in self._ws_client_buckets:
            self._ws_client_buckets[client_key] = deque()
        ws_buckets = self._ws_client_buckets[client_key]
        if ws_buckets and ws_buckets[-1].timestamp == client_bucket:
            ws_buckets[-1] = TrafficSample(
                timestamp=client_bucket, count=ws_buckets[-1].count + 1
            )
        else:
            ws_buckets.append(TrafficSample(timestamp=client_bucket, count=1))

        # Record global WebSocket
        if self._ws_global_buckets and self._ws_global_buckets[-1].timestamp == client_bucket:
            self._ws_global_buckets[-1] = TrafficSample(
                timestamp=client_bucket, count=self._ws_global_buckets[-1].count + 1
            )
        else:
            self._ws_global_buckets.append(
                TrafficSample(timestamp=client_bucket, count=1)
            )

    def is_anomalous(self, client_key: str) -> bool:
        """Check if a client's request rate is anomalous (HTTP or combined)."""
        return self.is_http_anomalous(client_key) or self.is_ws_anomalous(client_key)

    def is_http_anomalous(self, client_key: str) -> bool:
        """Check if a client's HTTP request rate is anomalous.

        Compares the client's sustained rate against a leave-one-out
        distribution of peer rates (the client's own rate is excluded so
        a single flooder isn't hidden by its own contribution to the mean).
        """
        dist = self._http_dist
        if not dist.is_valid or dist.count < max(3, self.min_clients):
            return False

        now = time.monotonic()
        cutoff_bucket = int((now - self.window) / self.bucket_size)
        client_rate = self._compute_client_rate(client_key, cutoff_bucket)
        if client_rate is None:
            return False

        loo = dist.stats_without(client_rate)
        if loo is None or loo[0] < self.min_clients:
            return False
        _count, mean, std = loo

        effective_std = max(std, self.rate_floor)
        z_score = (client_rate - mean) / effective_std
        return z_score > self.z_threshold

    def is_ws_anomalous(self, client_key: str) -> bool:
        """Check if a client's WebSocket rate is anomalous.

        Compares the client's sustained rate against a leave-one-out
        distribution of peer rates (see is_http_anomalous).
        """
        dist = self._ws_dist
        if not dist.is_valid or dist.count < max(3, self.min_clients):
            return False

        now = time.monotonic()
        cutoff_bucket = int((now - self.window) / self.bucket_size)
        client_rate = self._compute_ws_client_rate(client_key, cutoff_bucket)
        if client_rate is None:
            return False

        loo = dist.stats_without(client_rate)
        if loo is None or loo[0] < self.min_clients:
            return False
        _count, mean, std = loo

        effective_std = max(std, self.rate_floor)
        z_score = (client_rate - mean) / effective_std
        return z_score > self.z_threshold

    def get_client_rate(self, client_key: str) -> float:
        """Get the current HTTP request rate (requests/second) for a client."""
        now = time.monotonic()
        cutoff_bucket = int((now - self.window) / self.bucket_size)
        rate = self._compute_client_rate(client_key, cutoff_bucket)
        return rate if rate is not None else 0.0

    def get_ws_client_rate(self, client_key: str) -> float:
        """Get the current WebSocket message rate (messages/second) for a client."""
        now = time.monotonic()
        cutoff_bucket = int((now - self.window) / self.bucket_size)
        rate = self._compute_ws_client_rate(client_key, cutoff_bucket)
        return rate if rate is not None else 0.0

    def get_global_rate(self) -> float:
        """Get the current global HTTP request rate."""
        now = time.monotonic()
        cutoff_bucket = int((now - self.window) / self.bucket_size)
        counts = [
            b.count for b in self._global_buckets if b.timestamp >= cutoff_bucket
        ]
        if not counts:
            return 0.0
        return sum(counts) / self.window

    def get_ws_global_rate(self) -> float:
        """Get the current global WebSocket message rate."""
        now = time.monotonic()
        cutoff_bucket = int((now - self.window) / self.bucket_size)
        counts = [
            b.count for b in self._ws_global_buckets if b.timestamp >= cutoff_bucket
        ]
        if not counts:
            return 0.0
        return sum(counts) / self.window

    def get_stats(self) -> dict[str, Any]:
        """Get current detector statistics."""
        http_dist = self._http_dist
        ws_dist = self._ws_dist
        return {
            "http_clients": len(self._client_buckets),
            "ws_clients": len(self._ws_client_buckets),
            "http_distribution_clients": http_dist.count,
            "http_distribution_mean": round(http_dist.mean, 4) if http_dist.is_valid else 0.0,
            "http_distribution_std": round(http_dist.std, 4) if http_dist.is_valid else 0.0,
            "ws_distribution_clients": ws_dist.count,
            "ws_distribution_mean": round(ws_dist.mean, 4) if ws_dist.is_valid else 0.0,
            "ws_distribution_std": round(ws_dist.std, 4) if ws_dist.is_valid else 0.0,
            "http_global_rate": round(self.get_global_rate(), 2),
            "ws_global_rate": round(self.get_ws_global_rate(), 2),
        }

    def _compute_client_rate(
        self, client_key: str, cutoff_bucket: int
    ) -> float | None:
        """Compute a single client's sustained rate (req/s) over the window."""
        buckets = self._client_buckets.get(client_key, deque())
        return self._compute_rate_from_buckets(buckets, cutoff_bucket)

    def _compute_ws_client_rate(
        self, client_key: str, cutoff_bucket: int
    ) -> float | None:
        """Compute a single client's sustained WebSocket rate (msg/s) over the window."""
        buckets = self._ws_client_buckets.get(client_key, deque())
        return self._compute_rate_from_buckets(buckets, cutoff_bucket)

    def _compute_rate_from_buckets(
        self, buckets: deque[TrafficSample], cutoff_bucket: int
    ) -> float | None:
        """Compute sustained rate from bucket data.

        Returns requests/second averaged over the full window duration,
        or None if insufficient data.
        """
        active_counts = [b.count for b in buckets if b.timestamp >= cutoff_bucket]
        if len(active_counts) < self.min_rate_samples:
            return None
        total = sum(active_counts)
        return total / self.window

    def _maybe_recompute(self, now: float) -> None:
        """Periodically recompute cross-sectional distribution stats."""
        if now - self._last_recompute < self.recompute_interval:
            return
        self._last_recompute = now
        self._recompute_http_distribution(now)
        self._recompute_ws_distribution(now)

    def _recompute_http_distribution(self, now: float) -> None:
        """Recompute the distribution of HTTP client rates."""
        cutoff_bucket = int((now - self.window) / self.bucket_size)
        dist = DistributionStats()

        for buckets in self._client_buckets.values():
            rate = self._compute_rate_from_buckets(buckets, cutoff_bucket)
            if rate is not None:
                dist.update(rate)

        dist.finalize()
        self._http_dist = dist

    def _recompute_ws_distribution(self, now: float) -> None:
        """Recompute the distribution of WebSocket client rates."""
        cutoff_bucket = int((now - self.window) / self.bucket_size)
        dist = DistributionStats()

        for buckets in self._ws_client_buckets.values():
            rate = self._compute_rate_from_buckets(buckets, cutoff_bucket)
            if rate is not None:
                dist.update(rate)

        dist.finalize()
        self._ws_dist = dist

    def _maybe_cleanup(self, now: float) -> None:
        """Clean up expired data every 10 seconds."""
        if now - self._last_cleanup < 10.0:
            return
        self._last_cleanup = now
        cutoff_bucket = int((now - self.window) / self.bucket_size)

        # Evict expired global buckets
        while self._global_buckets and self._global_buckets[0].timestamp < cutoff_bucket:
            self._global_buckets.popleft()
        while self._ws_global_buckets and self._ws_global_buckets[0].timestamp < cutoff_bucket:
            self._ws_global_buckets.popleft()

        # Evict expired per-client buckets, remove EMPTY clients only
        empty_http = []
        for key, buckets in self._client_buckets.items():
            while buckets and buckets[0].timestamp < cutoff_bucket:
                buckets.popleft()
            if not buckets:
                empty_http.append(key)
        for key in empty_http:
            del self._client_buckets[key]

        empty_ws = []
        for key, buckets in self._ws_client_buckets.items():
            while buckets and buckets[0].timestamp < cutoff_bucket:
                buckets.popleft()
            if not buckets:
                empty_ws.append(key)
        for key in empty_ws:
            del self._ws_client_buckets[key]

        # Hard cap eviction (heap selection avoids a full sort)
        if len(self._client_buckets) > self.max_clients:
            excess = len(self._client_buckets) - self.max_clients
            for key in heapq.nsmallest(
                excess,
                self._client_buckets.keys(),
                key=lambda k: len(self._client_buckets[k]),
            ):
                del self._client_buckets[key]

        if len(self._ws_client_buckets) > self.max_clients:
            excess = len(self._ws_client_buckets) - self.max_clients
            for key in heapq.nsmallest(
                excess,
                self._ws_client_buckets.keys(),
                key=lambda k: len(self._ws_client_buckets[k]),
            ):
                del self._ws_client_buckets[key]

    # ------------------------------------------------------------------
    # Shared-storage async API (multi-worker best-effort detection)
    # ------------------------------------------------------------------

    @staticmethod
    def _client_key_part(client_key: str) -> str:
        clean = str(client_key or "unknown").strip() or "unknown"
        if len(clean) > 128 or " " in clean:
            digest = hashlib.sha256(clean.encode("utf-8", errors="replace")).hexdigest()[:32]
            return f"sha256:{digest}"
        return clean

    def _counter_key(self, channel: str, client_key: str, window_id: int) -> str:
        return f"drogue:ddos:{channel}:c:{self._client_key_part(client_key)}:{window_id}"

    @staticmethod
    def _peers_key(channel: str) -> str:
        return f"drogue:ddos:{channel}:peers"

    @staticmethod
    def _dist_key(channel: str) -> str:
        return f"drogue:ddos:{channel}:dist"

    async def _shared_client_rate(
        self, channel: str, client_key: str, now: float
    ) -> tuple[float, int] | None:
        """Compute client's sustained rate and total observations from 2-window counters."""
        assert self.storage is not None
        win_id = int(now / self.window)
        elapsed = now - (win_id * self.window)
        weight = max(0.0, (self.window - elapsed) / self.window)
        curr_raw = await self.storage.get(self._counter_key(channel, client_key, win_id))
        prev_raw = await self.storage.get(self._counter_key(channel, client_key, win_id - 1))
        curr = int(curr_raw) if isinstance(curr_raw, int) and curr_raw > 0 else 0
        prev = int(prev_raw) if isinstance(prev_raw, int) and prev_raw > 0 else 0
        total_obs = curr + prev
        if total_obs < self.min_rate_samples:
            return None
        estimated = prev * weight + curr
        return estimated / self.window, total_obs

    async def _update_shared_peers_and_dist(
        self, channel: str, client_key: str, now: float
    ) -> None:
        """Merge client's rate into bounded shared peers list and refresh dist."""
        assert self.storage is not None
        rate_info = await self._shared_client_rate(channel, client_key, now)
        if rate_info is None:
            return
        client_rate, obs_count = rate_info
        cpart = self._client_key_part(client_key)
        pkey = self._peers_key(channel)
        ttl = self.window * 2

        for _ in range(_CAS_MAX_RETRIES):
            raw = await self.storage.get(pkey)
            peers: dict[str, tuple[float, float, int]] = {}
            expected: Any = None
            if isinstance(raw, list):
                expected = raw
                for item in raw:
                    if isinstance(item, (list, tuple)) and len(item) == 4:
                        try:
                            pk = str(item[0])
                            pr = float(item[1])
                            pts = float(item[2])
                            pobs = int(item[3])
                            if (now - pts) <= self.window:
                                peers[pk] = (pr, pts, pobs)
                        except (TypeError, ValueError):
                            continue
            elif raw is not None:
                with contextlib.suppress(Exception):
                    await self.storage.delete(pkey)

            peers[cpart] = (client_rate, now, obs_count)
            # Evict oldest peers if over max_shared_peers (LRU)
            if len(peers) > self.max_shared_peers:
                sorted_items = sorted(peers.items(), key=lambda kv: kv[1][1], reverse=True)
                peers = dict(sorted_items[: self.max_shared_peers])

            new_raw = [[k, v[0], v[1], v[2]] for k, v in peers.items()]
            if await self.storage.compare_and_swap(pkey, expected, new_raw, ttl):
                dist = DistributionStats()
                for pr, _pts, pobs in peers.values():
                    if pobs >= self.min_rate_samples:
                        dist.update(pr)
                dist.finalize()
                dist_payload = [dist.count, dist.mean, dist.m2, dist.is_valid, now]
                await self.storage.set(self._dist_key(channel), dist_payload, ttl)
                self._cached_shared_dist[channel] = (now, dist, now)
                return

    async def record_async(self, client_key: str) -> None:
        """Record an HTTP request in shared storage (best-effort)."""
        await self._record_channel_async("http", client_key)

    async def record_ws_async(self, client_key: str) -> None:
        """Record a WebSocket event in shared storage (best-effort)."""
        await self._record_channel_async("ws", client_key)

    async def _record_channel_async(self, channel: str, client_key: str) -> None:
        if self.storage is None:
            if channel == "ws":
                self.record_ws(client_key)
            else:
                self.record(client_key)
            return

        now = time.time()
        win_id = int(now / self.window)
        ckey = self._counter_key(channel, client_key, win_id)
        try:
            count, _ = await self.storage.increment_by(ckey, 1, self.window * 2)
            last_rec = self._last_shared_recompute.get(channel, 0.0)
            if (now - last_rec) >= self.recompute_interval or count == self.min_rate_samples:
                self._last_shared_recompute[channel] = now
                await self._update_shared_peers_and_dist(channel, client_key, now)
        except Exception as exc:
            logger.warning("ddos_record_storage_error channel=%s err=%s", channel, exc)

    async def _get_shared_dist(
        self, channel: str, now: float
    ) -> tuple[DistributionStats, float] | None:
        """Fetch shared distribution snapshot, using short local cache."""
        assert self.storage is not None
        cached = self._cached_shared_dist.get(channel)
        if cached is not None and (now - cached[0]) < self.recompute_interval:
            return cached[1], cached[2]

        raw = await self.storage.get(self._dist_key(channel))
        if not isinstance(raw, (list, tuple)) or len(raw) != 5:
            return None
        try:
            dist = DistributionStats(
                count=int(raw[0]),
                mean=float(raw[1]),
                m2=float(raw[2]),
                is_valid=bool(raw[3]),
            )
            updated_at = float(raw[4])
        except (TypeError, ValueError):
            return None
        self._cached_shared_dist[channel] = (now, dist, updated_at)
        return dist, updated_at

    async def is_anomalous_async(self, client_key: str) -> bool:
        """Check HTTP or WS anomaly in shared storage (best-effort)."""
        return (await self.is_http_anomalous_async(client_key)) or (
            await self.is_ws_anomalous_async(client_key)
        )

    async def is_http_anomalous_async(self, client_key: str) -> bool:
        return await self._is_channel_anomalous_async("http", client_key)

    async def is_ws_anomalous_async(self, client_key: str) -> bool:
        return await self._is_channel_anomalous_async("ws", client_key)

    async def _is_channel_anomalous_async(self, channel: str, client_key: str) -> bool:
        if self.storage is None:
            return (
                self.is_ws_anomalous(client_key)
                if channel == "ws"
                else self.is_http_anomalous(client_key)
            )

        now = time.time()
        max_stale = min(self.window, max(self.recompute_interval * 5.0, 10.0))
        try:
            dist_info = await self._get_shared_dist(channel, now)
            if dist_info is None:
                return False
            dist, updated_at = dist_info
            if (
                not dist.is_valid
                or dist.count < max(3, self.min_clients)
                or (now - updated_at) > max_stale
            ):
                return False

            rate_info = await self._shared_client_rate(channel, client_key, now)
            if rate_info is None:
                return False
            client_rate, _ = rate_info
        except Exception as exc:
            logger.warning("ddos_check_storage_error channel=%s err=%s", channel, exc)
            return False

        loo = dist.stats_without(client_rate)
        if loo is None or loo[0] < self.min_clients:
            return False
        _count, mean, std = loo
        effective_std = max(std, self.rate_floor)
        z_score = (client_rate - mean) / effective_std
        return z_score > self.z_threshold
