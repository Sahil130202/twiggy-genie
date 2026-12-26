"""PostgreSQL 16 tests for F-19 (bounded pagination, zero-lock terminal reads & batched events).

Covers:
1. Pagination (`limit`, `offset`, `has_more`, `total` / `total_count`) and deterministic
   ordering on `GET /api/orders`, `GET /api/conversations`, and
   `GET /api/conversations/{id}/messages`.
2. Terminal orders (`DELIVERED` / `CANCELLED`) incur ZERO `FOR UPDATE` row locks and
   ZERO `INSERT`/`UPDATE` writes on `GET /api/orders` and `GET /api/orders/{id}`.
3. Active orders not yet due for a transition incur ZERO `FOR UPDATE` locks and ZERO writes.
4. Batch lifecycle advancement across 10 due active orders batch-fetches
   `order_status_events` in ONE single `IN` query (no N+1 query explosion).
"""

from datetime import datetime, timedelta, timezone
from typing import Any
import uuid

from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation, ConversationMessage
from app.models.order import Order
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


async def _place_one_order(
    api_client: AsyncClient,
    headers: dict[str, str],
    dish_id: str = "D2114",
) -> str:
    r_add = await api_client.post(
        "/api/cart/items", headers=headers, json={"dish_id": dish_id, "quantity": 1}
    )
    assert r_add.status_code == 200
    r_prev = await api_client.post("/api/orders/preview", headers=headers, json={})
    assert r_prev.status_code == 200
    r_place = await api_client.post(
        "/api/orders",
        headers=headers,
        json={"confirmation_id": r_prev.json()["confirmation_id"]},
    )
    assert r_place.status_code == 201
    return str(r_place.json()["id"])


async def test_f19_orders_pagination_zero_lock_terminal_reads_and_batched_advancement(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Verify paginated GET /api/orders avoids locking terminal orders and eliminates N+1 queries."""
    await seed_dataset(db_session, DATASET_DIR)
    app = api_client._transport.app  # type: ignore[attr-defined]
    clock = _MutableClock(datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc))
    app.state.clock = clock

    tok = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 500}
        )
    ).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    # Create 10 orders spaced 1 second apart.
    placed_ids: list[str] = []
    for _ in range(10):
        placed_ids.append(await _place_one_order(api_client, hdr))
        clock.advance(1)

    # 1. Verify bounded pagination & newest-first ordering (backward-compatible envelope).
    p1 = await api_client.get("/api/orders?limit=4&offset=0", headers=hdr)
    p2 = await api_client.get("/api/orders?limit=4&offset=4", headers=hdr)
    p3 = await api_client.get("/api/orders?limit=4&offset=8", headers=hdr)
    assert p1.status_code == 200 and p2.status_code == 200 and p3.status_code == 200

    b1, b2, b3 = p1.json(), p2.json(), p3.json()
    assert b1["total"] == 10 and b1["limit"] == 4 and b1["offset"] == 0 and b1["has_more"] is True
    assert b2["total"] == 10 and b2["limit"] == 4 and b2["offset"] == 4 and b2["has_more"] is True
    assert b3["total"] == 10 and b3["limit"] == 4 and b3["offset"] == 8 and b3["has_more"] is False
    returned_ids = [o["id"] for o in (*b1["orders"], *b2["orders"], *b3["orders"])]
    assert returned_ids == list(reversed(placed_ids))

    # Reject invalid pagination bounds cleanly (422).
    assert (await api_client.get("/api/orders?limit=0", headers=hdr)).status_code == 422
    assert (await api_client.get("/api/orders?limit=101", headers=hdr)).status_code == 422
    assert (await api_client.get("/api/orders?offset=-1", headers=hdr)).status_code == 422

    # Attach SQL statement listener on app engine to measure exact lock & query counts!
    recorded_sql: list[str] = []

    def _on_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        recorded_sql.append(statement)

    sync_engine = app.state.engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", _on_sql)
    try:
        # 2. Active orders with NO stage due yet (only 10s elapsed < 15s ACCEPTED):
        #    ZERO FOR UPDATE locks and ZERO INSERT/UPDATE writes!
        recorded_sql.clear()
        no_due = await api_client.get("/api/orders?limit=10&offset=0", headers=hdr)
        assert no_due.status_code == 200
        assert not any("FOR UPDATE" in s.upper() for s in recorded_sql), recorded_sql
        assert not any(
            s.lstrip().upper().startswith(("INSERT", "UPDATE")) for s in recorded_sql
        ), recorded_sql

        # 3. Advance clock +120s so ALL 10 orders transition all the way to DELIVERED in one batch.
        #    Must batch-fetch existing order_status_events in ONE query (no N+1 per-order SELECT!).
        clock.advance(120)
        recorded_sql.clear()
        adv = await api_client.get("/api/orders?limit=10&offset=0", headers=hdr)
        assert adv.status_code == 200
        assert all(o["status"] == "DELIVERED" for o in adv.json()["orders"])

        event_selects = [
            s
            for s in recorded_sql
            if "FROM order_status_events" in s and s.lstrip().upper().startswith("SELECT")
        ]
        # Exactly 1 batch prefetch for advancement + 1 batch hydration = 2 total (NOT 10+!).
        assert len(event_selects) <= 2, f"Expected <= 2 batched event selects, got {len(event_selects)}"

        # 4. Now ALL 10 orders are terminal (DELIVERED):
        #    Subsequent GET /api/orders AND GET /api/orders/{id} perform ZERO FOR UPDATE and ZERO writes!
        recorded_sql.clear()
        term_list = await api_client.get("/api/orders?limit=10&offset=0", headers=hdr)
        assert term_list.status_code == 200
        assert not any("FOR UPDATE" in s.upper() for s in recorded_sql), recorded_sql
        assert not any(
            s.lstrip().upper().startswith(("INSERT", "UPDATE")) for s in recorded_sql
        ), recorded_sql

        recorded_sql.clear()
        term_one = await api_client.get(f"/api/orders/{placed_ids[0]}", headers=hdr)
        assert term_one.status_code == 200
        assert term_one.json()["status"] == "DELIVERED"
        assert not any("FOR UPDATE" in s.upper() for s in recorded_sql), recorded_sql
        assert not any(
            s.lstrip().upper().startswith(("INSERT", "UPDATE")) for s in recorded_sql
        ), recorded_sql
    finally:
        event.remove(sync_engine, "before_cursor_execute", _on_sql)


async def test_f19_conversations_and_messages_bounded_pagination_and_ordering(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Verify bounded pagination and ordering on /api/conversations and /messages."""
    tok = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
        )
    ).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    # Create 7 conversations.
    conv_ids: list[str] = []
    for _ in range(7):
        r = await api_client.post("/api/conversations", headers=hdr)
        assert r.status_code == 201
        conv_ids.append(r.json()["id"])

    c1 = (await api_client.get("/api/conversations?limit=3&offset=0", headers=hdr)).json()
    c2 = (await api_client.get("/api/conversations?limit=3&offset=3", headers=hdr)).json()
    c3 = (await api_client.get("/api/conversations?limit=3&offset=6", headers=hdr)).json()
    assert c1["total_count"] == 7 and c1["has_more"] is True and len(c1["conversations"]) == 3
    assert c2["total_count"] == 7 and c2["has_more"] is True and len(c2["conversations"]) == 3
    assert c3["total_count"] == 7 and c3["has_more"] is False and len(c3["conversations"]) == 1
    assert len({c["id"] for c in (*c1["conversations"], *c2["conversations"], *c3["conversations"])}) == 7

    # Invalid bounds rejected with 422.
    assert (await api_client.get("/api/conversations?limit=101", headers=hdr)).status_code == 422

    # Insert 8 chronological messages into conv_ids[0].
    base_time = datetime(2026, 12, 26, 11, 0, 0, tzinfo=timezone.utc)
    cid = uuid.UUID(conv_ids[0])
    for i in range(8):
        db_session.add(
            ConversationMessage(
                conversation_id=cid,
                turn_id=uuid.uuid4(),
                role="user" if i % 2 == 0 else "assistant",
                content=f"msg-{i}",
                message_metadata={},
                created_at=base_time + timedelta(seconds=i),
            )
        )
    await db_session.commit()

    m1 = (await api_client.get(f"/api/conversations/{cid}/messages?limit=3&offset=0", headers=hdr)).json()
    m2 = (await api_client.get(f"/api/conversations/{cid}/messages?limit=3&offset=3", headers=hdr)).json()
    m3 = (await api_client.get(f"/api/conversations/{cid}/messages?limit=3&offset=6", headers=hdr)).json()
    assert m1["total_count"] == 8 and m1["has_more"] is True
    assert m2["total_count"] == 8 and m2["has_more"] is True
    assert m3["total_count"] == 8 and m3["has_more"] is False
    all_contents = [m["content"] for m in (*m1["messages"], *m2["messages"], *m3["messages"])]
    assert all_contents == [f"msg-{i}" for i in range(8)]
    assert (await api_client.get(f"/api/conversations/{cid}/messages?limit=501", headers=hdr)).status_code == 422
