"""Per-IP sliding-window rate limiter with trusted-proxy-aware client IP resolution."""

from collections import defaultdict, deque
import math
import threading
import time

from fastapi import Request, status

from app.core.errors import AppError


def get_client_ip(request: Request, trusted_proxy_ips: frozenset[str]) -> str:
    """Resolve client IP without trusting arbitrary X-Forwarded-For headers.

    X-Forwarded-For is consulted ONLY when the direct socket peer IP is explicitly
    listed in trusted_proxy_ips. When trusted, walks right-to-left to pick the
    first untrusted client hop.
    """
    peer_ip = request.client.host if request.client and request.client.host else "unknown"
    if peer_ip not in trusted_proxy_ips:
        return peer_ip

    xff = request.headers.get("x-forwarded-for", "")
    if not xff:
        return peer_ip

    hops = [part.strip() for part in xff.split(",") if part.strip()]
    for hop in reversed(hops):
        if hop not in trusted_proxy_ips:
            return hop
    return hops[0] if hops else peer_ip


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window per-key rate limiter."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check_or_raise(self, key: str, *, now: float | None = None) -> None:
        """Record a request for key or raise HTTP 429 RATE_LIMIT_EXCEEDED."""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds

        with self._lock:
            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                retry_after = max(1, math.ceil(bucket[0] + self.window_seconds - ts))
                raise AppError(
                    code="RATE_LIMIT_EXCEEDED",
                    message="Rate limit exceeded. Please try again later.",
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(retry_after)},
                )

            bucket.append(ts)
