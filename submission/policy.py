"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. Every hook only reacts to the signals the gateway
passes in (status code, retry-after, inflight count, recent p95 TTFT); nothing
here knows which lab scenario is running.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; each value is justified in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # 12 slots, faster TTFT; used when main fails / breaker open
    "max_attempts": 3,               # total tries per model: 1 + 2 retries
    "request_timeout_s": 2.0,        # socket timeout per provider call: a hung call fails fast and is retried
    "max_inflight": 12,              # 6 decode slots + 6 queued (~0.4 s of queue at ~0.37 s/request)
    "tenant_rate_per_s": 10.0,       # > shop normal load (8 req/s); ~60% of the ~16 req/s capacity
    "tenant_burst": 20,              # 2 s of the tenant rate: absorbs Poisson bursts
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker
    "breaker_reset_s": 2.0,          # how long the breaker stays open before a half-open probe
}

# Retry delay shape (seconds). Small base/cap: one retry must not eat the 800 ms TTFT budget.
BACKOFF_BASE_S = 0.05
BACKOFF_CAP_S = 0.4
# Longest provider `retry-after` we are willing to honour inside one client request.
RETRY_AFTER_MAX_S = 2.0
# Latency-based shedding: once recent p95 TTFT is near the SLO, stop admitting above this inflight.
SLO_TTFT_MS = 800.0
LATENCY_SHED_MS = 0.9 * SLO_TTFT_MS
LATENCY_SHED_INFLIGHT = 8


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    * Provider sent `retry-after` (429): wait that long (plus a little jitter so
      queued retries do not land on the same instant), capped at
      RETRY_AFTER_MAX_S. Retrying earlier would only earn another 429.
    * Otherwise: exponential backoff with full jitter,
      U(0, min(cap, base * 2**(attempt-1))).
    """
    if retry_after_s is not None and retry_after_s > 0:
        return min(RETRY_AFTER_MAX_S, retry_after_s) + rng.uniform(0.0, 0.1)
    ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** max(0, attempt - 1)))
    return rng.uniform(0.0, ceiling)


# 408 request timeout, 429 rate limited, 500/502/503/504 transient server/gateway errors.
RETRYABLE = frozenset({408, 429, 500, 502, 503, 504})


def is_retryable(status: int) -> bool:
    """Only transient failures. 400/401/403/404/422 fail the same way every time."""
    return status in RETRYABLE


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after `reset_s`
    (exactly one probe in flight) -> closed on probe success / open on failure."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = max(1, int(failure_threshold))
        self.reset_s = float(reset_s)
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at < self.reset_s:
                    return False
                self.state = "half_open"
                self.probe_in_flight = False
            # half-open: let exactly one probe through
            if self.probe_in_flight:
                return False
            self.probe_in_flight = True
            return True

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.probe_in_flight = False
                return
            if self.state == "half_open":
                self._open()
                return
            self.failures += 1
            if self.state == "closed" and self.failures >= self.failure_threshold:
                self._open()

    def _open(self) -> None:
        self.state = "open"
        self.opened_at = now()
        self.failures = 0
        self.probe_in_flight = False


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Refill `rate_per_s` tokens per second up to `burst`; one token per
    request. Thread-safe: refill + take happen under one lock."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.ts = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.ts) * self.rate_per_s)
            self.ts = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Answer 503 now instead of queueing a request that will miss the SLO.

    * Hard cap: `inflight` at CONFIG["max_inflight"] means the provider queue
      already holds ~0.5 s of work; one more request would wait past the SLO.
    * Soft cap: when recent p95 TTFT is already close to the SLO, admit only
      up to LATENCY_SHED_INFLIGHT so the queue drains.
    """
    if inflight >= CONFIG["max_inflight"]:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > LATENCY_SHED_MS:
        return inflight >= LATENCY_SHED_INFLIGHT
    return False


def now() -> float:
    return time.monotonic()
