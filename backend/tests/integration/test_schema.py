"""PostgreSQL schema, relationship, and constraint verification tests."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Cart,
    CartItem,
    Conversation,
    ConversationMessage,
    Dish,
    Order,
    OrderConfirmation,
    OrderItem,
    OrderStatusEvent,
    Restaurant,
    ToolAuditLog,
    User,
    UserAddress,
)

EXPECTED_TABLES = {
    "users",
    "user_addresses",
    "restaurants",
    "dishes",
    "carts",
    "cart_items",
    "order_confirmations",
    "orders",
    "order_items",
    "order_status_events",
    "conversations",
    "conversation_messages",
    "tool_audit_logs",
}


def _make_restaurant(rest_id: str = "R901", price_band: int = 2) -> Restaurant:
    return Restaurant(
        id=rest_id,
        name="Test Kitchen",
        city="Bengaluru",
        cuisine="South Indian",
        description="Test description.",
        lat=12.9716,
        lng=77.5946,
        rating=Decimal("4.5"),
        open_hours="10:00-23:00",
        is_open=True,
        price_band=price_band,
    )


def _make_dish(
    dish_id: str,
    restaurant_id: str = "R901",
    *,
    name: str = "Test Dish",
    veg_type: str = "veg",
    jain_friendly: bool | None = False,
    spice_level: int = 2,
    allergens: list[str] | None = None,
    price: int = 200,
) -> Dish:
    return Dish(
        id=dish_id,
        restaurant_id=restaurant_id,
        name=name,
        veg_type=veg_type,
        jain_friendly=jain_friendly,
        spice_level=spice_level,
        allergens=allergens,
        price=price,
        prep_minutes=15,
        rating=Decimal("4.2"),
        is_available=True,
    )


def _make_user(email: str = "alice@example.com", diet: str = "veg") -> User:
    return User(
        email=email,
        password_hash="hashed-password-placeholder",
        full_name="Alice",
        diet=diet,
        allergens=["peanut"],
        unsupported_allergens=[],
        city="Bengaluru",
        budget_inr=500,
        max_spice_level=3,
        is_eval_user=False,
    )


async def test_all_expected_tables_and_pg_trgm_exist(db_session: AsyncSession) -> None:
    res = await db_session.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    )
    existing = {row[0] for row in res.all()}
    assert EXPECTED_TABLES.issubset(existing)

    ext = await db_session.execute(
        text("SELECT extname FROM pg_extension WHERE extname = 'pg_trgm'")
    )
    assert ext.scalar_one() == "pg_trgm"


async def test_user_diet_accepts_four_approved_values_and_rejects_invalid(
    db_session: AsyncSession,
) -> None:
    for idx, diet in enumerate(("veg", "jain", "eggetarian", "nonveg")):
        db_session.add(_make_user(email=f"u{idx}@example.com", diet=diet))
    await db_session.commit()

    # 'egg' is a dish.veg_type classification, NOT a valid user.diet value.
    for invalid_diet in ("egg", "vegan", "pescatarian"):
        db_session.add(_make_user(email=f"bad_{invalid_diet}@example.com", diet=invalid_diet))
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()


async def test_user_unique_email_and_review_correction_fields(
    db_session: AsyncSession,
) -> None:
    u1 = User(
        email="eval@example.com",
        password_hash="hash",
        full_name="Eval User",
        diet="eggetarian",
        allergens=["peanut"],
        unsupported_allergens=["fish", "sesame"],
        city="Hyderabad",
        budget_inr=500,
        is_eval_user=True,
    )
    db_session.add(u1)
    await db_session.commit()

    fetched = (await db_session.execute(select(User).where(User.id == u1.id))).scalar_one()
    assert fetched.diet == "eggetarian"
    assert fetched.unsupported_allergens == ["fish", "sesame"]
    assert fetched.is_eval_user is True
    assert fetched.budget_inr == 500

    # Duplicate email must fail unique constraint.
    db_session.add(_make_user(email="eval@example.com", diet="veg"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_restaurant_pk_and_price_band_constraints(db_session: AsyncSession) -> None:
    # price_band=4 must be accepted per spec even though seed uses 1..3.
    db_session.add(_make_restaurant("R901", price_band=4))
    await db_session.commit()

    # Duplicate primary key must fail.
    db_session.add(_make_restaurant("R901", price_band=2))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # Invalid price_band (0 and 5) must fail.
    for bad_band in (0, 5):
        db_session.add(_make_restaurant(f"R99{bad_band}", price_band=bad_band))
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()


async def test_dish_constraints_veg_type_spice_duplicates_null_allergens_and_jain(
    db_session: AsyncSession,
) -> None:
    db_session.add(_make_restaurant("R901"))
    await db_session.commit()

    # veg_type='egg' accepted; spice_level=0 accepted; duplicate (restaurant_id, name) accepted;
    # NULL allergens and NULL jain_friendly accepted alongside empty array [].
    db_session.add_all(
        [
            _make_dish(
                "D9001",
                name="Rava Upma",
                veg_type="veg",
                jain_friendly=None,
                spice_level=0,
                allergens=None,
                price=250,
            ),
            _make_dish(
                "D9002",
                name="Rava Upma",
                veg_type="egg",
                jain_friendly=False,
                spice_level=5,
                allergens=[],
                price=280,
            ),
        ]
    )
    await db_session.commit()

    # Verify PostgreSQL distinguishes NULL allergens from empty array [].
    null_count = (
        await db_session.execute(
            text("SELECT COUNT(*) FROM dishes WHERE id = 'D9001' AND allergens IS NULL")
        )
    ).scalar_one()
    empty_count = (
        await db_session.execute(
            text(
                "SELECT COUNT(*) FROM dishes "
                "WHERE id = 'D9002' AND allergens IS NOT NULL AND cardinality(allergens) = 0"
            )
        )
    ).scalar_one()
    jain_null = (
        await db_session.execute(
            text("SELECT COUNT(*) FROM dishes WHERE id = 'D9001' AND jain_friendly IS NULL")
        )
    ).scalar_one()
    assert null_count == 1
    assert empty_count == 1
    assert jain_null == 1

    # spice_level=6 must be rejected.
    db_session.add(_make_dish("D9003", spice_level=6))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # Foreign key to nonexistent restaurant must fail.
    db_session.add(_make_dish("D9004", restaurant_id="R999"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # 'eggetarian' is invalid on dish.veg_type (must remain distinct from user.diet).
    db_session.add(_make_dish("D9005", veg_type="eggetarian"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_cart_quantity_and_unique_dish_constraints(db_session: AsyncSession) -> None:
    user = _make_user()
    rest = _make_restaurant("R901")
    dish = _make_dish("D9001", allergens=[])
    db_session.add_all([user, rest, dish])
    await db_session.flush()

    cart = Cart(user_id=user.id, restaurant_id=rest.id)
    db_session.add(cart)
    await db_session.flush()
    cart_id = cart.id
    dish_id = dish.id

    # Boundary quantities 1 and 50 accepted (test 1 first, then update to 50).
    item = CartItem(cart_id=cart_id, dish_id=dish_id, quantity=1)
    db_session.add(item)
    await db_session.commit()

    item.quantity = 50
    await db_session.commit()

    # Duplicate (cart_id, dish_id) must fail.
    db_session.add(CartItem(cart_id=cart_id, dish_id=dish_id, quantity=2))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # Quantities 0, -1, and 51 must fail.
    dish2 = _make_dish("D9002", allergens=[])
    db_session.add(dish2)
    await db_session.commit()
    dish2_id = dish2.id
    for bad_qty in (0, -1, 51):
        db_session.add(CartItem(cart_id=cart_id, dish_id=dish2_id, quantity=bad_qty))
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()


async def test_confirmation_uniqueness_per_order_and_conversation_fields(
    db_session: AsyncSession,
) -> None:
    user = _make_user()
    rest = _make_restaurant("R901")
    dish = _make_dish("D9001", allergens=[], price=200)
    db_session.add_all([user, rest, dish])
    await db_session.flush()

    addr = UserAddress(
        user_id=user.id,
        label="Home",
        address_line="MG Road",
        city="Bengaluru",
        lat=12.9716,
        lng=77.5946,
        is_default=True,
    )
    cart = Cart(user_id=user.id, restaurant_id=rest.id)
    db_session.add_all([addr, cart])
    await db_session.flush()

    conf = OrderConfirmation(
        user_id=user.id,
        cart_id=cart.id,
        restaurant_id=rest.id,
        delivery_address_id=addr.id,
        cart_snapshot_hash="sha256:test",
        snapshot_payload={"items": [{"dish_id": "D9001", "qty": 1}]},
        subtotal_inr=200,
        delivery_fee_inr=0,
        tax_inr=0,
        grand_total_inr=200,
        request_max_total_inr=300,
        eta_minutes=20,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db_session.add(conf)
    await db_session.flush()

    order = Order(
        user_id=user.id,
        restaurant_id=rest.id,
        confirmation_id=conf.id,
        delivery_address_snapshot="MG Road, Bengaluru",
        delivery_lat=12.9716,
        delivery_lng=77.5946,
        subtotal_inr=200,
        delivery_fee_inr=0,
        tax_inr=0,
        grand_total_inr=200,
        eta_minutes=20,
        status="PLACED",
    )
    db_session.add(order)
    await db_session.flush()

    db_session.add_all(
        [
            OrderItem(
                order_id=order.id,
                dish_id=dish.id,
                dish_name_snapshot=dish.name,
                unit_price_inr=200,
                quantity=1,
                line_total_inr=200,
                veg_type_snapshot="veg",
                jain_friendly_snapshot=False,
                allergens_snapshot=[],
            ),
            OrderStatusEvent(order_id=order.id, status="PLACED", note="Order created"),
        ]
    )

    conv = Conversation(
        user_id=user.id,
        active_confirmation_id=conf.id,
        active_max_total_inr=300,
        active_unsupported_allergens=["sesame"],
    )
    db_session.add(conv)
    await db_session.flush()

    db_session.add_all(
        [
            ConversationMessage(
                conversation_id=conv.id,
                turn_id=uuid.uuid4(),
                role="user",
                content="veg under 300",
                message_metadata={"input_tokens": 12},
            ),
            ToolAuditLog(
                user_id=user.id,
                conversation_id=conv.id,
                channel="mcp",
                tool_name="preview_order",
                args_redacted={"max_total_inr": 300},
                outcome_code="OK",
                latency_ms=14,
            ),
        ]
    )
    await db_session.commit()

    # Reusing the exact same confirmation_id on a second order must fail UNIQUE constraint.
    duplicate_order = Order(
        user_id=user.id,
        restaurant_id=rest.id,
        confirmation_id=conf.id,
        delivery_address_snapshot="MG Road, Bengaluru",
        delivery_lat=12.9716,
        delivery_lng=77.5946,
        subtotal_inr=200,
        delivery_fee_inr=0,
        tax_inr=0,
        grand_total_inr=200,
        eta_minutes=20,
        status="PLACED",
    )
    db_session.add(duplicate_order)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_cascade_deletion_user_cleanup_and_address_removal(
    db_session: AsyncSession,
) -> None:
    """Verify user cascade cleanup and saved-address deletion work cleanly without breaking confirmation integrity."""
    user = _make_user(email="eval_cleanup@example.com", diet="eggetarian")
    rest = _make_restaurant("R901")
    dish = _make_dish("D9001", allergens=[], price=200)
    db_session.add_all([user, rest, dish])
    await db_session.flush()

    addr = UserAddress(
        user_id=user.id,
        label="Office",
        address_line="Hitech City",
        city="Hyderabad",
        lat=17.4483,
        lng=78.3915,
        is_default=True,
    )
    cart = Cart(user_id=user.id, restaurant_id=rest.id)
    db_session.add_all([addr, cart])
    await db_session.flush()

    conf = OrderConfirmation(
        user_id=user.id,
        cart_id=cart.id,
        restaurant_id=rest.id,
        delivery_address_id=addr.id,
        cart_snapshot_hash="sha256:cascade",
        snapshot_payload={"items": [{"dish_id": "D9001", "qty": 1}]},
        subtotal_inr=200,
        delivery_fee_inr=0,
        tax_inr=0,
        grand_total_inr=200,
        eta_minutes=20,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db_session.add(conf)
    await db_session.flush()

    order = Order(
        user_id=user.id,
        restaurant_id=rest.id,
        confirmation_id=conf.id,
        delivery_address_snapshot="Hitech City, Hyderabad",
        delivery_lat=17.4483,
        delivery_lng=78.3915,
        subtotal_inr=200,
        delivery_fee_inr=0,
        tax_inr=0,
        grand_total_inr=200,
        eta_minutes=20,
        status="PLACED",
    )
    db_session.add(order)
    await db_session.commit()

    user_id = user.id
    addr_id = addr.id
    conf_id = conf.id

    # 1. Direct deletion of an OrderConfirmation referenced by an Order must still be rejected.
    with pytest.raises(IntegrityError):
        await db_session.execute(
            text("DELETE FROM order_confirmations WHERE id = :cid"),
            {"cid": conf_id},
        )
        await db_session.commit()
    await db_session.rollback()

    # 2. Deleting a saved UserAddress referenced by an OrderConfirmation must SET NULL, not fail.
    await db_session.execute(
        text("DELETE FROM user_addresses WHERE id = :aid"),
        {"aid": addr_id},
    )
    await db_session.commit()
    refreshed_conf = (
        await db_session.execute(
            select(OrderConfirmation).where(OrderConfirmation.id == conf_id)
        )
    ).scalar_one()
    assert refreshed_conf.delivery_address_id is None

    # 3. Deleting the User (e.g., eval user cleanup) must cascade cleanly across carts, confirmations, and orders.
    await db_session.execute(
        text("DELETE FROM users WHERE id = :uid"),
        {"uid": user_id},
    )
    await db_session.commit()
    remaining_orders = (
        await db_session.execute(select(Order).where(Order.user_id == user_id))
    ).scalars().all()
    remaining_confs = (
        await db_session.execute(
            select(OrderConfirmation).where(OrderConfirmation.user_id == user_id)
        )
    ).scalars().all()
    assert remaining_orders == []
    assert remaining_confs == []
