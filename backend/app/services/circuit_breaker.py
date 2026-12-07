"""Thread-safe sliding-window circuit breakers with cross-worker Redis coordination.

Prevents cascading timeouts when Groq, OpenAI, OpenRouter, Cohere, or Pinecone
experience transient outages by failing fast after repeated failures in a short
window and automatically probing recovery once `recovery_timeout` elapses.
When Redis is configured (multi-worker deployments), open state is replicated
best-effort via `cb:{name}:open` so sibling workers also fast-fail instead of
hammering an impaired provider independently.
"""

from __future__ import annotations

from collections import deque
import logging
import os
import threading
import time

_logger = logging.getLogger("wrennon")

_SYNC_REDIS_LOCK = threading.Lock()
_SYNC_REDIS_CLIENT = None
_SYNC_REDIS_URL: str | None = None


def _get_sync_redis():
    """Return a tight-timeout sync Redis client or None if unavailable / memory:// / pytest."""
    global _SYNC_REDIS_CLIENT, _SYNC_REDIS_URL
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    from app.config import settings

    url = settings.redis_url or ""
    if not url or url.startswith("memory://"):
        return None
    with _SYNC_REDIS_LOCK:
        if _SYNC_REDIS_CLIENT is None or _SYNC_REDIS_URL != url:
            try:
                import redis

                _SYNC_REDIS_CLIENT = redis.from_url(
                    url,
                    decode_responses=True,
                    socket_connect_timeout=0.25,
                    socket_timeout=0.25,
                )
                _SYNC_REDIS_URL = url
            except Exception:
                _SYNC_REDIS_CLIENT = None
                return None
        return _SYNC_REDIS_CLIENT


class CircuitBreakerOpenError(RuntimeError):
    """Raised when a protected dependency's circuit breaker is open."""


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        window_seconds: float = 60.0,
        recovery_timeout: float = 30.0,
    ) -> None:
        self.name = name
        self.failure_threshold = max(1, int(failure_threshold))
        self.window_seconds = max(1.0, float(window_seconds))
        self.recovery_timeout = max(1.0, float(recovery_timeout))
        self._lock = threading.Lock()
        self._failure_times: deque[float] = deque()
        self._state = "closed"
        self._open_until = 0.0
        self._half_open_probe_inflight = False
        self._remote_open_cache_until = 0.0
        self._remote_poll_after = 0.0

    def _redis_key(self) -> str:
        return f"cb:{self.name}:open"

    def _sync_remote_open(self) -> None:
        r = _get_sync_redis()
        if r is None:
            return
        try:
            r.setex(self._redis_key(), max(2, int(self.recovery_timeout)), "1")
        except Exception as exc:  # noqa: BLE001
            _logger.debug("CircuitBreaker remote open sync skipped (%s)", type(exc).__name__)

    def _clear_remote_open(self) -> None:
        r = _get_sync_redis()
        if r is None:
            return
        try:
            r.delete(self._redis_key())
        except Exception as exc:  # noqa: BLE001
            _logger.debug("CircuitBreaker remote clear skipped (%s)", type(exc).__name__)

    def _is_remote_open(self, now: float) -> bool:
        if now < self._remote_open_cache_until:
            return True
        if now < self._remote_poll_after:
            return False
        self._remote_poll_after = now + 1.0
        r = _get_sync_redis()
        if r is None:
            return False
        try:
            ttl = r.ttl(self._redis_key())
            if isinstance(ttl, int) and ttl > 0:
                self._remote_open_cache_until = now + min(float(ttl), 3.0)
                return True
        except Exception as exc:  # noqa: BLE001
            _logger.debug("CircuitBreaker remote poll skipped (%s)", type(exc).__name__)
        self._remote_open_cache_until = 0.0
        return False

    @property
    def state(self) -> str:
        with self._lock:
            now = time.monotonic()
            if self._state == "open" and now >= self._open_until:
                return "half_open"
            if self._state == "closed" and self._is_remote_open(now):
                return "open"
            return self._state

    def allow_request(self) -> bool:
        with self._lock:
            now = time.monotonic()
            if self._state == "closed":
                if self._is_remote_open(now):
                    return False
                return True
            if self._state == "open":
                if now < self._open_until:
                    return False
                self._state = "half_open"
                self._half_open_probe_inflight = True
                return True
            # half_open: allow one concurrent probe request at a time
            if not self._half_open_probe_inflight:
                self._half_open_probe_inflight = True
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            was_non_closed = self._state != "closed" or self._remote_open_cache_until > 0.0
            self._failure_times.clear()
            self._state = "closed"
            self._open_until = 0.0
            self._remote_open_cache_until = 0.0
            self._half_open_probe_inflight = False
        if was_non_closed:
            self._clear_remote_open()

    def record_failure(self) -> None:
        opened = False
        with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_seconds
            while self._failure_times and self._failure_times[0] < cutoff:
                self._failure_times.popleft()
            self._failure_times.append(now)

            if self._state == "half_open" or len(self._failure_times) >= self.failure_threshold:
                self._state = "open"
                self._open_until = now + self.recovery_timeout
                self._half_open_probe_inflight = False
                opened = True
            else:
                self._half_open_probe_inflight = False
        if opened:
            self._sync_remote_open()

    def reset(self) -> None:
        with self._lock:
            self._failure_times.clear()
            self._state = "closed"
            self._open_until = 0.0
            self._remote_open_cache_until = 0.0
            self._remote_poll_after = 0.0
            self._half_open_probe_inflight = False
        self._clear_remote_open()


groq_breaker = CircuitBreaker("groq", failure_threshold=4, window_seconds=60.0, recovery_timeout=30.0)
openrouter_breaker = CircuitBreaker("openrouter", failure_threshold=4, window_seconds=60.0, recovery_timeout=45.0)
cohere_breaker = CircuitBreaker("cohere", failure_threshold=3, window_seconds=60.0, recovery_timeout=30.0)
pinecone_breaker = CircuitBreaker("pinecone", failure_threshold=4, window_seconds=60.0, recovery_timeout=20.0)


def reset_all_breakers() -> None:
    """Reset all provider circuit breakers (intended for test isolation)."""
    for br in (groq_breaker, openrouter_breaker, cohere_breaker, pinecone_breaker):
        br.reset()
