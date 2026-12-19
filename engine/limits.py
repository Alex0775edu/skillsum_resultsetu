"""
Per-client rate limiting and abuse caps.

The limiter is in-process (per server instance), which is the right level for a
single-container deployment. On a multi-instance serverless host each instance
enforces its own share of the budget; a shared store (Redis) is required for a
globally exact limit, and that is called out in the README.
"""
import threading
import time
from typing import Dict, Tuple


class SlidingWindowLimiter:
    """Counts events per (bucket, key) inside a rolling window."""

    def __init__(self) -> None:
        self._events: Dict[Tuple[str, str], list] = {}
        self._lock = threading.Lock()
        self._last_prune = time.time()

    def check(self, bucket: str, key: str, limit: int, window_seconds: int) -> Tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.time()
        cutoff = now - window_seconds
        with self._lock:
            stamps = self._events.setdefault((bucket, key), [])
            # Drop expired stamps in place
            if stamps and stamps[0] < cutoff:
                self._events[(bucket, key)] = [s for s in stamps if s >= cutoff]
                stamps = self._events[(bucket, key)]
            if len(stamps) >= limit:
                retry_after = max(1, int(window_seconds - (now - stamps[0])) + 1)
                return False, retry_after
            stamps.append(now)
            if now - self._last_prune > 300:
                self._prune(cutoff)
                self._last_prune = now
        return True, 0

    def _prune(self, cutoff: float) -> None:
        empty = [k for k, v in self._events.items() if not v or v[-1] < cutoff]
        for k in empty:
            self._events.pop(k, None)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


# bucket -> (limit, window_seconds)
RULES = {
    "start": (30, 60),          # job creation per client (a campus NAT shares one IP)
    "start_hourly": (200, 3600),
    "lookup": (40, 60),         # single-result lookups per client
    "lookup_rollonly": (10, 60),  # boards that need only a roll number (no DOB)
    "upload": (12, 60),
    "status": (300, 60),        # polling once a second stays well inside this
    "download": (90, 60),
    "mutate": (30, 60),         # cancel / retry / cleanup
    "read": (180, 60),
    "global": (900, 60),        # backstop across every endpoint per client
}

limiter = SlidingWindowLimiter()


def check(bucket: str, client_key: str) -> Tuple[bool, int]:
    """Apply the configured rule for a bucket."""
    if bucket not in RULES:
        return True, 0
    limit, window = RULES[bucket]
    return limiter.check(bucket, client_key, limit, window)
