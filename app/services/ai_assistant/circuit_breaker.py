"""Lightweight thread- and async-safe circuit breaker for LLM providers."""

from __future__ import annotations

import threading
import time
from typing import Any

from app.core.config import settings


class ProviderCircuitBreaker:
    """Track consecutive LLM failures and fail fast during provider outages.

    States:
      - ``closed``: normal operation; requests pass through.
      - ``open``: failure threshold exceeded; requests fail fast until cooldown elapses.
      - ``half_open``: cooldown elapsed; permits a single probe request to verify recovery.
    """

    def __init__(
        self,
        *,
        threshold: int | None = None,
        cooldown_seconds: float | None = None,
        name: str = "ollama",
    ) -> None:
        self.name = name
        self.threshold = max(
            1,
            int(
                threshold
                if threshold is not None
                else getattr(settings, "AI_PROVIDER_CIRCUIT_BREAKER_THRESHOLD", 5)
            ),
        )
        self.cooldown_seconds = max(
            1.0,
            float(
                cooldown_seconds
                if cooldown_seconds is not None
                else getattr(settings, "AI_PROVIDER_CIRCUIT_BREAKER_COOLDOWN_SECONDS", 60)
            ),
        )
        self._lock = threading.RLock()
        self._consecutive_failures: int = 0
        self._opened_at: float | None = None
        self._half_open_in_flight: bool = False
        self._last_error: str | None = None

    @property
    def state(self) -> str:
        """Return current circuit state: closed | open | half_open."""
        with self._lock:
            if self._opened_at is None:
                return "closed"
            elapsed = time.monotonic() - self._opened_at
            if elapsed >= self.cooldown_seconds:
                return "half_open"
            return "open"

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive_failures

    def allow_request(self) -> bool:
        """Return True if a provider request is permitted right now."""
        with self._lock:
            if self._opened_at is None:
                return True
            elapsed = time.monotonic() - self._opened_at
            if elapsed < self.cooldown_seconds:
                return False
            if not self._half_open_in_flight:
                self._half_open_in_flight = True
                return True
            return False

    def record_success(self) -> None:
        """Reset failure counters and close the circuit after a successful call."""
        with self._lock:
            self._consecutive_failures = 0
            self._opened_at = None
            self._half_open_in_flight = False
            self._last_error = None

    def record_failure(self, error: str | Exception | None = None) -> None:
        """Record a provider failure; open or re-open the circuit when threshold is reached."""
        with self._lock:
            self._consecutive_failures += 1
            if error is not None:
                self._last_error = str(error)[:240]
            if self._opened_at is not None:
                # Half-open probe failed: restart cooldown window
                self._opened_at = time.monotonic()
                self._half_open_in_flight = False
                return
            if self._consecutive_failures >= self.threshold:
                self._opened_at = time.monotonic()
                self._half_open_in_flight = False

    def reset(self) -> None:
        """Reset breaker back to initial closed state."""
        with self._lock:
            self._consecutive_failures = 0
            self._opened_at = None
            self._half_open_in_flight = False
            self._last_error = None

    def status_snapshot(self) -> dict[str, Any]:
        """Return diagnostic snapshot without leaking sensitive details."""
        with self._lock:
            cur_state = self.state
            remaining = 0.0
            if self._opened_at is not None and cur_state == "open":
                remaining = max(0.0, self.cooldown_seconds - (time.monotonic() - self._opened_at))
            return {
                "name": self.name,
                "state": cur_state,
                "consecutive_failures": self._consecutive_failures,
                "threshold": self.threshold,
                "cooldown_seconds": self.cooldown_seconds,
                "cooldown_remaining_seconds": round(remaining, 2),
                "last_error": self._last_error,
            }


_BREAKERS_LOCK = threading.RLock()
_BREAKERS: dict[str, ProviderCircuitBreaker] = {}


def get_provider_circuit_breaker(name: str = "ollama") -> ProviderCircuitBreaker:
    """Return process-wide singleton circuit breaker for a given provider name."""
    key = (name or "ollama").strip().lower()
    with _BREAKERS_LOCK:
        breaker = _BREAKERS.get(key)
        if breaker is None:
            breaker = ProviderCircuitBreaker(name=key)
            _BREAKERS[key] = breaker
        return breaker


def reset_all_circuit_breakers() -> None:
    """Reset all registered circuit breakers (primarily for test isolation)."""
    with _BREAKERS_LOCK:
        for breaker in _BREAKERS.values():
            breaker.reset()
