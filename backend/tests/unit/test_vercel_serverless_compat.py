"""Unit tests for Vercel serverless, Neon PgBouncer, and edge proxy compatibility."""

from starlette.requests import Request

from app.core.config import Settings
from app.core.db import is_pgbouncer_pooler_url, normalize_asyncpg_url
from app.core.rate_limit import get_client_ip, is_vercel_edge_trusted
from app.mcp_server.middleware import _get_client_ip_from_scope


def test_normalize_asyncpg_url_neon_variants() -> None:
    raw = (
        "postgres://neondb_owner:secret@ep-cool-pooler.us-east-1.aws.neon.tech"
        "/neondb?sslmode=require&channel_binding=require"
    )
    normalized = normalize_asyncpg_url(raw)
    assert normalized.startswith("postgresql+asyncpg://neondb_owner:secret@")
    assert "ssl=require" in normalized
    assert "sslmode=" not in normalized
    assert "channel_binding=" not in normalized

    raw2 = "postgresql://user:pass@ep-abc.aws.neon.tech/db?sslmode=verify-full"
    assert normalize_asyncpg_url(raw2) == (
        "postgresql+asyncpg://user:pass@ep-abc.aws.neon.tech/db?ssl=verify-full"
    )

    already = "postgresql+asyncpg://twiggy:pass@localhost:5432/twiggy_genie"
    assert normalize_asyncpg_url(already) == already


def test_is_pgbouncer_pooler_url() -> None:
    assert is_pgbouncer_pooler_url(
        "postgresql+asyncpg://u:p@ep-foo-bar-pooler.us-east-1.aws.neon.tech/neondb?ssl=require"
    )
    assert is_pgbouncer_pooler_url("postgresql+asyncpg://u:p@db-pooler/neondb")
    assert not is_pgbouncer_pooler_url(
        "postgresql+asyncpg://u:p@ep-foo-bar.us-east-1.aws.neon.tech/neondb?ssl=require"
    )
    assert not is_pgbouncer_pooler_url("postgresql+asyncpg://u:p@localhost:5432/twiggy_genie")


def test_vercel_edge_proxy_gate_fails_closed(monkeypatch) -> None:
    monkeypatch.delenv("VERCEL", raising=False)
    assert not is_vercel_edge_trusted("vercel")
    assert not is_vercel_edge_trusted("")

    monkeypatch.setenv("VERCEL", "1")
    assert is_vercel_edge_trusted("vercel")
    assert not is_vercel_edge_trusted("")


def test_client_ip_uses_vercel_header_only_when_gated(monkeypatch) -> None:
    class _DummyState:
        settings = Settings(trusted_proxy_platform="vercel")

    class _DummyApp:
        state = _DummyState()

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "headers": [
            (b"x-vercel-forwarded-for", b"203.0.113.42, 10.0.0.1"),
            (b"x-forwarded-for", b"198.51.100.7"),
        ],
        "client": ("10.0.0.9", 12345),
        "app": _DummyApp(),
    }
    req = Request(scope)

    # Outside Vercel runtime, spoofed x-vercel-forwarded-for is ignored.
    monkeypatch.delenv("VERCEL", raising=False)
    assert get_client_ip(req, frozenset()) == "10.0.0.9"
    assert _get_client_ip_from_scope(scope, frozenset(), "vercel") == "10.0.0.9"

    # Inside Vercel runtime with explicit opt-in, reads edge-overwritten header.
    monkeypatch.setenv("VERCEL", "1")
    assert get_client_ip(req, frozenset()) == "203.0.113.42"
    assert _get_client_ip_from_scope(scope, frozenset(), "vercel") == "203.0.113.42"
