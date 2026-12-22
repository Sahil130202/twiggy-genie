"""FastAPI lifespan, /health database connectivity, and error-handler tests."""

from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app


async def test_health_returns_200_when_database_connected(test_db_url: str) -> None:
    app = create_app(
        Settings(
            database_url=test_db_url,
            environment="test",
            log_level="WARNING",
        )
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.get("/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    assert body["database"]["status"] == "connected"
    assert isinstance(body["database"]["latency_ms"], (int, float))


async def test_health_returns_503_when_database_unreachable() -> None:
    bad_url = "postgresql+asyncpg://twiggy:secret_pw@127.0.0.1:59999/nonexistent"
    app = create_app(
        Settings(
            database_url=bad_url,
            db_health_timeout_seconds=0.5,
            environment="test",
            log_level="WARNING",
        )
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.get("/health")

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "unhealthy"
    assert body["database"]["status"] == "disconnected"
    assert "secret_pw" not in resp.text


async def test_unknown_route_uses_centralized_error_envelope(test_db_url: str) -> None:
    app = create_app(
        Settings(
            database_url=test_db_url,
            environment="test",
            log_level="WARNING",
        )
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.get("/does-not-exist")

    assert resp.status_code == 404
    body = resp.json()
    assert body["error"]["code"] == "HTTP_404"
    assert "message" in body["error"]
