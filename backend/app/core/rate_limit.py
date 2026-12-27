"""Sliding-window rate limiters: atomic Redis Lua (F-09) and bounded in-memory fallback.

Provides:
- Trusted-proxy-aware client IP resolution (`get_client_ip`).
- `SlidingWindowRateLimiter`: bounded LRU/TTL-evicting in-memory sliding-window
  limiter for local development, unit tests, and explicit degraded fallback.
- `RedisSlidingWindowRateLimiter`: multi-worker atomic sliding-window limiter
  using Redis server `TIME` inside a single Lua script with automatic `PEXPIRE`
  TTL and configurable failure mode (`fail_closed` production default -> HTTP 503;
  `fallback_local` explicit degraded fallback with structured warning log).
"""

import asyncio
from collections import OrderedDict, deque
import ipaddress
import logging
import math
import os
import threading
import time
from typing import Literal, Protocol
import uuid

from fastapi import Request, status
from redis.asyncio import Redis
from redis.asyncio.sentinel import Sentinel
from redis.exceptions import OutOfMemoryError, ReadOnlyError, RedisError

from app.core.errors import AppError

logger = logging.getLogger(__name__)


def _classify_redis_error(exc: BaseException) -> str:
    """Classify a Redis client exception into a bounded failure reason."""
    if isinstance(exc, OutOfMemoryError):
        return "oom"
    if isinstance(exc, ReadOnlyError):
        return "readonly"
    msg = str(exc).upper()
    if "OOM" in msg:
        return "oom"
    if "READONLY" in msg:
        return "readonly"
    return "connection_error"


class RateLimiterMetrics:
    """Thread-safe counters and passive Redis write-health state for Prometheus metrics (O-2, Wave 4A.1)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests_allowed_total: int = 0
        self.requests_rejected_429_total: int = 0
        self.redis_errors_total: int = 0
        self.fail_closed_503_total: int = 0
        self.degraded_fallback_total: int = 0
        self._namespace_errors: dict[str, int] = {}
        self.last_redis_write_error_reason: str | None = None

    def record_allowed(self) -> None:
        with self._lock:
            self.requests_allowed_total += 1
            self.last_redis_write_error_reason = None

    def record_rejected_429(self) -> None:
        with self._lock:
            self.requests_rejected_429_total += 1
            self.last_redis_write_error_reason = None

    def record_redis_error(
        self,
        namespace: str,
        *,
        degraded: bool,
        reason: str | None = None,
    ) -> None:
        with self._lock:
            self.redis_errors_total += 1
            self._namespace_errors[namespace] = self._namespace_errors.get(namespace, 0) + 1
            if degraded:
                self.degraded_fallback_total += 1
            else:
                self.fail_closed_503_total += 1
            if reason is not None:
                self.last_redis_write_error_reason = reason

    def record_write_readiness(self, ok: bool, reason: str | None = None) -> None:
        with self._lock:
            if ok:
                self.last_redis_write_error_reason = None
            else:
                self.last_redis_write_error_reason = reason or "connection_error"

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "requests_allowed_total": self.requests_allowed_total,
                "requests_rejected_429_total": self.requests_rejected_429_total,
                "redis_errors_total": self.redis_errors_total,
                "fail_closed_503_total": self.fail_closed_503_total,
                "degraded_fallback_total": self.degraded_fallback_total,
                "namespace_errors": dict(self._namespace_errors),
                "last_redis_write_error_reason": self.last_redis_write_error_reason,
            }

# Atomic sliding-window Lua script using Redis server TIME (immune to worker clock skew).
# The `#!lua` shebang (with default flags — NO `allow-oom` and NO `no-writes`) exits
# Redis 7 legacy EVAL_COMPAT_MODE so Redis enforces `maxmemory` OOM rejection UPFRONT
# before executing any script line (even though `ZREMRANGEBYSCORE` runs before `ZADD`).
# KEYS[1] = sorted-set key
# ARGV[1] = max_requests
# ARGV[2] = window_ms
# ARGV[3] = unique member nonce
# Returns: {allowed (0|1), retry_after_seconds}
_REDIS_SLIDING_WINDOW_LUA = """#!lua
local key = KEYS[1]
local max_requests = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local nonce = ARGV[3]

local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cutoff = now_ms - window_ms

redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)

if count >= max_requests then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_ms = window_ms
    if oldest and oldest[2] then
        retry_ms = math.max(1000, (tonumber(oldest[2]) + window_ms) - now_ms)
    end
    redis.call('PEXPIRE', key, window_ms + 1000)
    return {0, math.ceil(retry_ms / 1000)}
end

local member = tostring(now_ms) .. ':' .. nonce
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms + 1000)
return {1, 0}
"""


def is_trusted_proxy_ip(
    ip_str: str,
    trusted_proxy_ips: frozenset[str],
) -> bool:
    """Return True if `ip_str` matches an exact IP or CIDR network in `trusted_proxy_ips` (F-23)."""
    if not ip_str or not trusted_proxy_ips:
        return False
    if ip_str in trusted_proxy_ips:
        return True
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for entry in trusted_proxy_ips:
        if "/" not in entry:
            continue
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if addr in network:
            return True
    return False


def is_vercel_edge_trusted(trusted_proxy_platform: str = "") -> bool:
    """Return True strictly when running on Vercel with explicit vercel proxy opt-in."""
    return trusted_proxy_platform == "vercel" and os.environ.get("VERCEL") == "1"


def get_client_ip(request: Request, trusted_proxy_ips: frozenset[str]) -> str:
    """Resolve client IP without trusting arbitrary X-Forwarded-For headers (F-23).

    On Vercel (`VERCEL=1` with `TRUSTED_PROXY_PLATFORM=vercel`), reads Vercel's
    edge-overwritten `x-vercel-forwarded-for` header (falling back to
    `x-forwarded-for`). Elsewhere, X-Forwarded-For is consulted ONLY when the
    direct socket peer IP matches an exact IP or CIDR range in `trusted_proxy_ips`.
    """
    app_settings = getattr(
        getattr(getattr(request, "app", None), "state", None), "settings", None
    )
    platform = getattr(app_settings, "trusted_proxy_platform", "") if app_settings else ""
    if is_vercel_edge_trusted(platform):
        vercel_xff = request.headers.get("x-vercel-forwarded-for", "")
        if vercel_xff:
            first_hop = vercel_xff.split(",")[0].strip()
            if first_hop:
                return first_hop
        xff_vercel = request.headers.get("x-forwarded-for", "")
        if xff_vercel:
            first_hop = xff_vercel.split(",")[0].strip()
            if first_hop:
                return first_hop

    peer_ip = request.client.host if request.client and request.client.host else "unknown"
    if not is_trusted_proxy_ip(peer_ip, trusted_proxy_ips):
        return peer_ip

    xff = request.headers.get("x-forwarded-for", "")
    if not xff:
        return peer_ip

    hops = [part.strip() for part in xff.split(",") if part.strip()]
    for hop in reversed(hops):
        if not is_trusted_proxy_ip(hop, trusted_proxy_ips):
            return hop
    return hops[0] if hops else peer_ip


class AsyncRateLimiter(Protocol):
    """Common async protocol implemented by both local and Redis rate limiters."""

    async def check_or_raise_async(self, key: str, *, now: float | None = None) -> None: ...


class SlidingWindowRateLimiter:
    """Thread-safe, memory-bounded in-memory sliding-window per-key rate limiter.

    Enforces `max_keys` with automatic expired-bucket pruning and LRU eviction so
    attacker-generated rotating keys can never grow memory unboundedly (F-09).
    """

    def __init__(
        self,
        max_requests: int,
        window_seconds: int,
        *,
        max_keys: int = 10_000,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max(1, max_keys)
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()
        self._ops_since_prune = 0

    def _prune_expired_locked(self, cutoff: float) -> None:
        """Evict keys whose newest timestamp is already outside the sliding window."""
        stale_keys = [
            k for k, bucket in self._buckets.items() if not bucket or bucket[-1] <= cutoff
        ]
        for k in stale_keys:
            self._buckets.pop(k, None)

    def check_or_raise(self, key: str, *, now: float | None = None) -> None:
        """Record a request for key or raise HTTP 429 RATE_LIMIT_EXCEEDED."""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds

        with self._lock:
            self._ops_since_prune += 1
            if self._ops_since_prune >= 256:
                self._prune_expired_locked(cutoff)
                self._ops_since_prune = 0

            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self.max_keys:
                    self._prune_expired_locked(cutoff)
                while len(self._buckets) >= self.max_keys:
                    self._buckets.popitem(last=False)
                bucket = deque()
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)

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

    async def check_or_raise_async(self, key: str, *, now: float | None = None) -> None:
        self.check_or_raise(key, now=now)

    @property
    def tracked_key_count(self) -> int:
        with self._lock:
            return len(self._buckets)


class RedisSlidingWindowRateLimiter:
    """Atomic multi-worker Redis sliding-window rate limiter using Redis server TIME."""

    def __init__(
        self,
        *,
        redis_client: Redis,
        namespace: str,
        max_requests: int,
        window_seconds: int,
        failure_mode: Literal["fail_closed", "fallback_local"] = "fail_closed",
        fallback_max_keys: int = 10_000,
        metrics: RateLimiterMetrics | None = None,
    ) -> None:
        self._redis = redis_client
        self._namespace = namespace.strip() or "default"
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.failure_mode = failure_mode
        self._metrics = metrics
        self._script = self._redis.register_script(_REDIS_SLIDING_WINDOW_LUA)
        self._fallback = (
            SlidingWindowRateLimiter(
                max_requests=max_requests,
                window_seconds=window_seconds,
                max_keys=fallback_max_keys,
            )
            if failure_mode == "fallback_local"
            else None
        )

    def redis_key(self, key: str) -> str:
        return f"twiggy:rl:{self._namespace}:{key}"

    async def check_or_raise_async(self, key: str, *, now: float | None = None) -> None:
        _ = now  # Authoritative Redis server TIME is used inside Lua.
        full_key = self.redis_key(key)
        window_ms = self.window_seconds * 1000
        nonce = uuid.uuid4().hex

        try:
            result = await self._script(
                keys=[full_key],
                args=[self.max_requests, window_ms, nonce],
            )
        except (RedisError, TimeoutError, asyncio.TimeoutError, OSError) as exc:
            err_reason = _classify_redis_error(exc)
            if self.failure_mode == "fallback_local" and self._fallback is not None:
                if self._metrics is not None:
                    self._metrics.record_redis_error(
                        self._namespace, degraded=True, reason=err_reason
                    )
                logger.warning(
                    "Redis rate limiter unavailable; using degraded per-worker local fallback",
                    extra={
                        "event": "degraded_rate_limit_protection",
                        "namespace": self._namespace,
                        "failure_mode": "fallback_local",
                        "error_type": type(exc).__name__,
                    },
                )
                self._fallback.check_or_raise(key)
                return

            if self._metrics is not None:
                self._metrics.record_redis_error(
                    self._namespace, degraded=False, reason=err_reason
                )
            logger.error(
                "Redis rate limiter unavailable; failing closed with 503",
                extra={
                    "event": "rate_limiter_unavailable",
                    "namespace": self._namespace,
                    "failure_mode": "fail_closed",
                    "error_type": type(exc).__name__,
                },
            )
            raise AppError(
                code="RATE_LIMITER_UNAVAILABLE",
                message="Rate limiting service is temporarily unavailable. Please retry shortly.",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        allowed = int(result[0]) if isinstance(result, (list, tuple)) and len(result) >= 2 else 0
        retry_after = (
            max(1, int(result[1]))
            if isinstance(result, (list, tuple)) and len(result) >= 2
            else 1
        )
        if allowed != 1:
            if self._metrics is not None:
                self._metrics.record_rejected_429()
            raise AppError(
                code="RATE_LIMIT_EXCEEDED",
                message="Rate limit exceeded. Please try again later.",
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(retry_after)},
            )
        if self._metrics is not None:
            self._metrics.record_allowed()


def build_redis_client(
    redis_url: str,
    *,
    socket_timeout_seconds: float = 1.5,
    connect_timeout_seconds: float = 2.0,
    tls_ca_cert: str = "",
    tls_certfile: str = "",
    tls_keyfile: str = "",
    tls_cert_reqs: str = "required",
    sentinel_nodes: list[tuple[str, int]] | None = None,
    sentinel_master_name: str = "mymaster",
    sentinel_password: str = "",
    redis_password: str = "",
    redis_db: int = 0,
) -> Redis:
    """Create a configured async Redis client supporting standalone, TLS (`rediss://`), and Sentinel HA (O-2)."""
    ssl_kwargs: dict[str, object] = {}
    uses_tls = redis_url.strip().lower().startswith("rediss://") or bool(tls_ca_cert.strip())
    if uses_tls:
        ssl_kwargs["ssl_cert_reqs"] = tls_cert_reqs
        if tls_ca_cert.strip():
            ssl_kwargs["ssl_ca_certs"] = tls_ca_cert.strip()
        if tls_certfile.strip():
            ssl_kwargs["ssl_certfile"] = tls_certfile.strip()
        if tls_keyfile.strip():
            ssl_kwargs["ssl_keyfile"] = tls_keyfile.strip()

    if sentinel_nodes:
        sentinel_kwargs: dict[str, object] = {
            "socket_timeout": socket_timeout_seconds,
            "socket_connect_timeout": connect_timeout_seconds,
        }
        if sentinel_password.strip():
            sentinel_kwargs["password"] = sentinel_password.strip()
        if uses_tls:
            sentinel_kwargs["ssl"] = True
            sentinel_kwargs.update(ssl_kwargs)

        master_kwargs: dict[str, object] = {
            "db": redis_db,
            "encoding": "utf-8",
            "decode_responses": True,
            "socket_timeout": socket_timeout_seconds,
            "socket_connect_timeout": connect_timeout_seconds,
            "retry_on_timeout": False,
        }
        if redis_password.strip():
            master_kwargs["password"] = redis_password.strip()
        if uses_tls:
            master_kwargs["ssl"] = True
            master_kwargs.update(ssl_kwargs)

        sentinel = Sentinel(
            sentinel_nodes,
            sentinel_kwargs=sentinel_kwargs,
            **master_kwargs,
        )
        return sentinel.master_for(sentinel_master_name)

    return Redis.from_url(
        redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_timeout=socket_timeout_seconds,
        socket_connect_timeout=connect_timeout_seconds,
        retry_on_timeout=False,
        **ssl_kwargs,
    )


async def collect_redis_telemetry(
    redis_client: Redis,
    *,
    timeout_seconds: float = 2.0,
    warn_ratio: float = 0.80,
) -> dict[str, object] | None:
    """Collect strictly read-only Redis memory, eviction, and replication telemetry (O-2, Wave 4A.1).

    Performs ZERO Redis writes so Prometheus `/metrics` scrapes remain safe and
    operational during Redis OOM, READONLY replica states, or connection loss.
    """
    try:
        mem_info = await asyncio.wait_for(
            redis_client.info("memory"), timeout=timeout_seconds
        )
        stats_info = await asyncio.wait_for(
            redis_client.info("stats"), timeout=timeout_seconds
        )
        repl_info = await asyncio.wait_for(
            redis_client.info("replication"), timeout=timeout_seconds
        )
    except Exception:
        return None

    mem_dict = mem_info if isinstance(mem_info, dict) else {}
    stats_dict = stats_info if isinstance(stats_info, dict) else {}
    repl_dict = repl_info if isinstance(repl_info, dict) else {}

    used_memory = int(mem_dict.get("used_memory", 0) or 0)
    maxmemory = int(mem_dict.get("maxmemory", 0) or 0)
    policy = str(mem_dict.get("maxmemory_policy", "unknown") or "unknown")
    evicted_keys = int(stats_dict.get("evicted_keys", 0) or 0)
    ratio = round(used_memory / maxmemory, 4) if maxmemory > 0 else 0.0
    memory_pressure = bool(maxmemory > 0 and ratio >= warn_ratio)

    raw_role = repl_dict.get("role")
    role = str(raw_role).strip().lower() if isinstance(raw_role, str) and raw_role.strip() else None
    slave_read_only = (
        int(repl_dict.get("slave_read_only", 1) if repl_dict.get("slave_read_only") is not None else 1)
        if role == "slave"
        else 0
    )
    is_readonly_replica = bool(role == "slave" and slave_read_only != 0)
    is_oom_saturated = bool(policy == "noeviction" and maxmemory > 0 and used_memory >= maxmemory)
    write_capable = (not is_readonly_replica) and (not is_oom_saturated)

    if memory_pressure:
        logger.warning(
            "Redis memory utilization exceeds warning threshold",
            extra={
                "event": "redis_memory_pressure",
                "used_memory_bytes": used_memory,
                "maxmemory_bytes": maxmemory,
                "memory_utilization_ratio": ratio,
                "evicted_keys": evicted_keys,
                "maxmemory_policy": policy,
            },
        )

    return {
        "used_memory_bytes": used_memory,
        "maxmemory_bytes": maxmemory,
        "memory_utilization_ratio": ratio,
        "maxmemory_policy": policy,
        "evicted_keys": evicted_keys,
        "memory_pressure": memory_pressure,
        "role": role,
        "is_readonly_replica": is_readonly_replica,
        "is_oom_saturated": is_oom_saturated,
        "write_capable": write_capable,
    }


async def check_redis_health(
    redis_client: Redis,
    *,
    timeout_seconds: float = 2.0,
) -> tuple[bool, float | None]:
    """Verify basic Redis connectivity with a bounded PING timeout."""
    start = time.perf_counter()
    try:
        pong = await asyncio.wait_for(redis_client.ping(), timeout=timeout_seconds)
        if not pong:
            return False, None
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return True, elapsed_ms
    except Exception:
        return False, None


async def check_redis_write_readiness(
    redis_client: Redis,
    *,
    timeout_seconds: float = 2.0,
) -> tuple[bool, float | None, str | None]:
    """Verify Redis can accept required rate-limiter writes (detects OOM and READONLY replicas) (A-04).

    Uses an isolated temporary key (`twiggy:health:probe:<uuid>`) with `NX` and
    a 5-second TTL (`PX 5000`), immediately cleaned up via `DELETE` so it never
    overwrites existing keys and causes zero net memory growth.
    Returns `(is_ready, latency_ms, failure_reason)`.
    """
    probe_key = f"twiggy:health:probe:{uuid.uuid4().hex}"
    start = time.perf_counter()
    wrote_key = False
    try:
        set_ok = await asyncio.wait_for(
            redis_client.set(probe_key, "1", px=5000, nx=True),
            timeout=timeout_seconds,
        )
        if not set_ok:
            return False, None, "write_probe_failed"
        wrote_key = True
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return True, elapsed_ms, None
    except OutOfMemoryError:
        return False, None, "oom"
    except ReadOnlyError:
        return False, None, "readonly"
    except (RedisError, TimeoutError, asyncio.TimeoutError, OSError) as exc:
        msg = str(exc).upper()
        if "OOM" in msg:
            return False, None, "oom"
        if "READONLY" in msg:
            return False, None, "readonly"
        return False, None, "connection_error"
    except Exception:
        return False, None, "connection_error"
    finally:
        if wrote_key:
            try:
                await asyncio.wait_for(
                    redis_client.delete(probe_key),
                    timeout=min(1.0, timeout_seconds),
                )
            except Exception:
                # 5-second PX TTL guarantees automatic cleanup even if DELETE fails.
                pass
