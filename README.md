<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/logo-lockup-white.png">
    <img alt="drogue - CONTROL • DEFEND • OPTIMIZE" src="assets/brand/logo-lockup-black.png" width="520">
  </picture>
</p>

# drogue

[![GitHub stars](https://img.shields.io/github/stars/zlynv/drogue?style=social)](https://github.com/zlynv/drogue)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-369%20passing-brightgreen.svg)](https://github.com/zlynv/drogue/actions)
[![codecov](https://codecov.io/github/zlynv/drogue/graph/badge.svg?token=VVJ3EEPOD7)](https://codecov.io/github/zlynv/drogue)
[![PyPI version](https://img.shields.io/pypi/v/drogue.svg)](https://pypi.org/project/drogue/)
[![PyPI downloads](https://img.shields.io/pypi/dm/drogue.svg)](https://pypi.org/project/drogue/)
[![Supported frameworks](https://img.shields.io/badge/frameworks-FastAPI%20%7C%20Django%20%7C%20Flask-lightgrey.svg)](#features)

**Rate limiting and application-layer protection for Python. No `request: Request` in your function signatures.**

Clean APIs, WebSocket support, built-in defense layers. FastAPI, Django, Flask, Django REST Framework.

**[Read the documentation](https://zlynv.github.io/drogue/)**

---

## What problem does drogue solve?

1. **Signature pollution** -- Most Python rate limiters force `request: Request` into every function signature, coupling your business logic to the rate limiter. drogue extracts identity from the ASGI/WSGI context without polluting endpoint signatures.

2. **No WebSocket protection** -- Real-time applications using WebSockets have no built-in rate limiting.

3. **No DDoS detection** -- Simple counters catch over-use, but cannot detect distributed attacks where each client stays below the limit.

4. **No trust differentiation** -- Every request goes through the same evaluation path, even for verified users.

drogue addresses all four. It rate-limits by identity (IP, user, header) without touching your function signatures, detects anomalous traffic patterns, and fast-tracks trusted clients.

---

## Who is drogue for?

- **API developers** who need rate limiting without framework lock-in
- **Teams running FastAPI, Django, or Flask** who want a single solution across all three
- **Platforms facing DDoS or abuse** that need more than simple request counting
- **Applications with WebSocket connections** that need real-time protection

---

## How it works

```python
from fastapi import FastAPI
from drogue.adapters.fastapi import DrogueLimiter

app = FastAPI()
limiter = DrogueLimiter(app, default_limits=["100/minute"])

@app.get("/api/data")
@limiter.limit("10/minute")
async def get_data():
    return {"data": "value"}
```

No `request: Request` parameter. Rate limit headers are injected automatically. The same pattern works for Flask and Django.

**Request flow:**

1. Client sends a request
2. drogue extracts the client key (IP, user ID, or custom header)
3. Rules are matched against the route
4. The algorithm evaluates the request (Token Bucket, Sliding Window, Fixed Window, GCRA, or Leaky Bucket)
5. Protection layers run (DDoS check, trust state, probe detection)
6. Response is returned with rate limit headers

---

## Features

| Category | What you get |
|----------|-------------|
| **Rate Limiting** | Token Bucket, Sliding Window, Fixed Window, GCRA, Leaky Bucket, cost-aware limits, blocking mode, burst control |
| **Identity** | IP-based, user-based, header-based, composite extractors, anti-spoof X-Forwarded-For |
| **Frameworks** | FastAPI (ASGI), Flask (decorator), Django (middleware + decorator), Django REST Framework (throttle) |
| **DDoS Detection** | Z-score anomaly detection, streaming Sentinel Model, probe pattern detection |
| **Auto-Ban** | Progressive ban with escalating durations (1m to 24h), configurable thresholds |
| **Trust System** | State machine (UNKNOWN/EVALUATED/TRUSTED/STANDARD/SUSPICIOUS/POISONED/BANNED), 9x throughput for verified users |
| **Challenges** | CAPTCHA escalation for page traffic (Turnstile), signed pass cookies, replay-proof tokens |
| **Circuit Breaker** | Closed/Open/HalfOpen states, automatic recovery |
| **Adaptive Limits** | CPU and memory-based scaling, reduces limits under system load |
| **Defense Randomization** | Per-session variance, honeypot paths, anti-fingerprinting |
| **CIDR Filtering** | Allow/block lists from config or files, IPv4 and IPv6 |
| **Probabilistic Storage** | Count-Min Sketch (10MB for 1M keys), Bloom Filter, Cuckoo Filter, HyperLogLog |
| **Observability** | Prometheus metrics, OpenTelemetry tracing, structured JSON logging |
| **Shadow Mode** | Test rules without enforcing, collect metrics before go-live |

---

## Benchmarks

Run the full benchmark suite (see the `benchmarks/` directory):

```bash
pip install locust pytest-benchmark
pip install -e ".[fastapi]"

# Function-level benchmarks (no server needed)
pytest benchmarks/test_algorithm_latency.py -v --benchmark-only
pytest benchmarks/test_algorithm_throughput.py -v --benchmark-only
pytest benchmarks/test_memory.py -v --benchmark-only
```

## Install

```bash
pip install drogue

# With framework and backend extras
pip install drogue[fastapi]       # FastAPI + Starlette
pip install drogue[django]        # Django
pip install drogue[flask]         # Flask
pip install drogue[drf]           # Django REST Framework
pip install drogue[redis]         # Redis backend
pip install drogue[mongodb]       # MongoDB backend
pip install drogue[prometheus]    # Prometheus metrics
pip install drogue[opentelemetry] # OpenTelemetry tracing
pip install drogue[adaptive]      # CPU/memory adaptive limits
pip install drogue[turnstile]     # Cloudflare Turnstile challenges
pip install drogue[all]           # Everything
```

---

## Quick Start

**FastAPI:**

```python
from fastapi import FastAPI
from drogue.adapters.fastapi import DrogueLimiter

app = FastAPI()
limiter = DrogueLimiter(app, default_limits=["100/minute"])

@app.get("/api/data")
@limiter.limit("10/minute")
async def get_data():
    return {"data": "value"}
```

**Flask:**

```python
from flask import Flask
from drogue.adapters.flask import DrogueLimiter

app = Flask(__name__)
limiter = DrogueLimiter(app, default_limits=["100/minute"])

@app.route("/api/data")
@limiter.limit("10/minute")
def get_data():
    return {"data": "value"}
```

**Django:**

```python
# settings.py
MIDDLEWARE = [
    "drogue.adapters.django.DrogueMiddleware",
]

# views.py
from drogue.adapters.django import DrogueRateLimiter
from django.http import JsonResponse

limiter = DrogueRateLimiter()

@limiter.limit("10/minute")
def get_data(request):
    return JsonResponse({"data": "value"})
```

---

## Migration from slowapi

```python
# Before (slowapi)
from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

limiter = Limiter(key_func=get_remote_address)

@app.get("/api/data")
@limiter.limit("10/minute")
async def get_data(request: Request):
    return {"data": "value"}

# After (drogue)
from drogue.adapters.fastapi import DrogueLimiter

limiter = DrogueLimiter(app)

@app.get("/api/data")
@limiter.limit("10/minute")
async def get_data():
    return {"data": "value"}
```

---

## Advanced Defenses

Beyond rate limiting, drogue ships recon and anomaly defenses that are
off by default and enable via `DrogueConfig` (FastAPI, Flask, and Django
auto-build the pipeline for them) or through your own `ProtectionPipeline`:

- **Probe detection** (`probes_enabled`) -- flags clients scanning many
  paths with high error rates and answers 429.
- **Trust fast-path** (`trust_enabled`, `trust_limit_multiplier`) --
  consecutive successes promote keys to TRUSTED for higher limits;
  any violation poisons trust instantly.
- **Sentinel** (`sentinel_enabled`) -- sampled Half-Space-Tree anomaly
  scoring, observe-only unless `sentinel_block=True`.
- **Session jitter** (`randomizer_enabled`) -- per-session limit
  multipliers keyed by `x-session-id` so attackers can't learn exact
  thresholds.
- **Honeypots** (`honeypot_paths`) -- trap paths answer 404 and
  optionally record a ban violation.
- **Shared bans** -- `ProgressiveBanManager(storage=RedisStorage(...))`
  with the `*_async` methods enforces bans across workers and hosts.

## Known Limitations

- Ban, trust, DDoS, and probe state is per-process by default; only
  bans currently support shared storage. Multi-worker setups without
  shared storage keep separate state per worker.
- Trust never exempts a client from rate limiting, it only raises the
  limit via `trust_limit_multiplier`.
- Sentinel needs a few hundred requests of warm-up before its forest
  exists; until then everything passes.
- Adaptive limits and trust multipliers adjust the limit by switching
  counter keys, which grants a fresh quota on each adjustment.
- The probe detector can flag ordinary 404 bursts (three unique 404s
  in a minute); disable with `probes_enabled=False` if your app
  legitimately serves broken assets.

---

## Compatibility

| Component | Status | Min Version |
|-----------|--------|-------------|
| Python 3.10-3.13 | Stable | 3.10 |
| FastAPI | Stable | >=0.100.0 |
| Flask | Stable | >=3.0.0 |
| Django | Stable | >=4.2 |
| Django REST Framework | Stable | >=3.14 |
| Memory Storage | Stable | -- |
| Redis Storage | Stable | >=5.0.0 |
| MongoDB Storage | Alpha | -- |

See [full compatibility matrix](https://zlynv.github.io/drogue/getting-started/compatibility/) for details.

---

## Security

Drogue handles rate limiting and application-layer protection. It does **not** solve SQL injection, XSS, CSRF, authentication, or authorization. Use a proper security stack.

See [Security Model](https://zlynv.github.io/drogue/guides/security-model/) for details.

Report security vulnerabilities via [GitHub's private vulnerability reporting](https://github.com/zlynv/drogue/security/advisories/new). Response time: 48 hours.

---

## Real-World Examples

- [Login rate limiting](https://zlynv.github.io/drogue/guides/real-world-examples/#login-rate-limiting) -- Prevent brute force
- [API key rate limiting](https://zlynv.github.io/drogue/guides/real-world-examples/#api-key-rate-limiting) -- Per-key quotas
- [SaaS tier rate limiting](https://zlynv.github.io/drogue/guides/real-world-examples/#saas-tier-rate-limiting) -- Free vs paid plans
- [WebSocket rate limiting](https://zlynv.github.io/drogue/guides/real-world-examples/#websocket-rate-limiting) -- Real-time protection
- [Reverse proxy deployment](https://zlynv.github.io/drogue/guides/real-world-examples/#reverse-proxy-deployment) -- Nginx, Traefik, Cloudflare
- [Microservices](https://zlynv.github.io/drogue/guides/real-world-examples/#microservices-rate-limiting) -- Internal service protection

---

## Roadmap

- **v0.1 – v0.4** -- Core rate limiting (5 algorithms), FastAPI/Flask/Django/DRF adapters, Redis & MongoDB storage, distributed clocks, DDoS/Sentinel/ban/trust/challenge layers *(current)*
- **v0.5** -- WebSocket support for Django and Flask, shared-storage sync for trust/DDoS/probe state
- **v1.0** -- Production hardening, full documentation site

---

## Development

```bash
pip install -e ".[dev,fastapi,flask,drf]"
pytest
ruff check src/drogue/
```

---

## License

MIT License. See [LICENSE](LICENSE) for details.

---

Created by [Zlynv](https://github.com/Zlynv)



