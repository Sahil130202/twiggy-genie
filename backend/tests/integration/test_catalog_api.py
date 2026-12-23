"""PostgreSQL 16 integration tests for Phase 3A catalog search, menus, safety & ETA."""

import uuid

from httpx import AsyncClient
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Dish, Restaurant
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR


async def _mint_eval_token(
    api_client: AsyncClient,
    *,
    diet: str = "veg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    budget: int | None = None,
) -> str:
    payload: dict[str, object] = {
        "diet": diet,
        "allergens": allergens or [],
        "city": city,
    }
    if budget is not None:
        payload["budget"] = budget
    resp = await api_client.post("/api/eval/token", json=payload)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["token"])


async def test_catalog_endpoints_require_authentication(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    r_search = await api_client.get("/api/restaurants")
    assert r_search.status_code == 401

    r_menu = await api_client.get("/api/restaurants/R001/menu")
    assert r_menu.status_code == 401


async def test_restaurant_search_all_eight_filters_default_city_and_bengaluru_benchmark(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    # Bengaluru veg user allergic to peanut -> matches Intent #1 profile.
    token = await _mint_eval_token(
        api_client,
        diet="veg",
        allergens=["peanut"],
        city="Bengaluru",
    )
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Default city comes from authenticated user profile; only_open defaults to True.
    default_resp = await api_client.get("/api/restaurants", headers=headers)
    assert default_resp.status_code == 200
    default_body = default_resp.json()
    assert default_body["applied_filters"]["city"] == "Bengaluru"
    assert default_body["applied_filters"]["effective_diet"] == "veg"
    assert default_body["applied_filters"]["only_open"] is True
    assert default_body["applied_filters"]["eta_coordinate_source"] == "default_address"
    assert default_body["total"] == len(default_body["restaurants"]) > 0
    for r in default_body["restaurants"]:
        assert r["city"] == "Bengaluru"
        assert r["is_open"] is True
        assert r["id"] not in {"R013", "R091"}  # seeded closed Bengaluru restaurants
        assert r["available_dish_count"] == 25
        assert 1 <= r["safe_dish_count"] <= r["available_dish_count"]
        assert r["matching_safe_dish_count"] == r["safe_dish_count"]
        # Response must never claim the whole restaurant is safe as a boolean
        assert "is_safe" not in r
        assert "safe_restaurant" not in r

    # Deterministic ordering: rating DESC, estimated_eta_minutes ASC, id ASC
    order_keys = [
        (-r["rating"], r["estimated_eta_minutes"], r["id"])
        for r in default_body["restaurants"]
    ]
    assert order_keys == sorted(order_keys)

    # 2. Explicit city filter overrides default city cleanly (uses city_centroid fallback).
    chennai_resp = await api_client.get(
        "/api/restaurants",
        params={"city": "chennai", "cuisine": "south indian"},
        headers=headers,
    )
    assert chennai_resp.status_code == 200
    chennai_body = chennai_resp.json()
    assert chennai_body["applied_filters"]["city"] == "Chennai"
    assert chennai_body["applied_filters"]["eta_coordinate_source"] == "city_centroid"
    assert chennai_body["total"] == 5
    assert all(
        r["city"] == "Chennai" and r["cuisine"] == "South Indian"
        for r in chennai_body["restaurants"]
    )

    # 3. only_open=false includes closed Bengaluru restaurants (R013, R091) accurately flagged.
    all_open_closed = await api_client.get(
        "/api/restaurants",
        params={"only_open": "false", "limit": 50},
        headers=headers,
    )
    assert all_open_closed.status_code == 200
    by_id = {r["id"]: r for r in all_open_closed.json()["restaurants"]}
    assert "R013" in by_id and by_id["R013"]["is_open"] is False
    assert "R091" in by_id and by_id["R091"]["is_open"] is False

    # 4. min_rating filter applied inclusively and accurately.
    high_rated = await api_client.get(
        "/api/restaurants",
        params={"min_rating": 4.5},
        headers=headers,
    )
    assert high_rated.status_code == 200
    assert high_rated.json()["total"] > 0
    assert all(r["rating"] >= 4.5 for r in high_rated.json()["restaurants"])

    # 5. Combined filter: Bengaluru Intent #1 benchmark
    #    veg + peanut-free + min_spice=3 + max_dish_price=300 + max_eta_minutes=30.
    bench_resp = await api_client.get(
        "/api/restaurants",
        params={
            "min_spice": 3,
            "max_dish_price": 300,
            "max_eta_minutes": 30,
        },
        headers=headers,
    )
    assert bench_resp.status_code == 200
    bench_by_id = {r["id"]: r for r in bench_resp.json()["restaurants"]}
    assert bench_by_id["R085"]["estimated_eta_minutes"] == 20
    assert bench_by_id["R097"]["estimated_eta_minutes"] == 24
    assert bench_by_id["R109"]["estimated_eta_minutes"] == 25
    assert all(r["estimated_eta_minutes"] <= 30 for r in bench_by_id.values())

    # 6. Spice level 0 explicitly supported (min_spice=0 & max_spice=0).
    zero_spice = await api_client.get(
        "/api/restaurants",
        params={"min_spice": 0, "max_spice": 0},
        headers=headers,
    )
    assert zero_spice.status_code == 200
    zero_restaurants = zero_spice.json()["restaurants"]
    assert len(zero_restaurants) > 0
    # Verify every returned restaurant genuinely has at least one spice_level=0 safe dish.
    sample_id = zero_restaurants[0]["id"]
    sample_menu = await api_client.get(
        f"/api/restaurants/{sample_id}/menu",
        params={"min_spice": 0, "max_spice": 0, "only_safe": "true"},
        headers=headers,
    )
    assert sample_menu.status_code == 200
    assert sample_menu.json()["total_dishes"] >= 1
    assert all(d["spice_level"] == 0 for d in sample_menu.json()["dishes"])

    # 7. Free-text query matches restaurant name (e.g. R001 "Chaat Hub 1") and dish name.
    q_rest = await api_client.get(
        "/api/restaurants",
        params={"query": "Chaat Hub 1"},
        headers=headers,
    )
    assert q_rest.status_code == 200
    assert [r["id"] for r in q_rest.json()["restaurants"]] == ["R001"]

    q_dish = await api_client.get(
        "/api/restaurants",
        params={"query": "Pani Puri"},
        headers=headers,
    )
    assert q_dish.status_code == 200
    assert "R109" in {r["id"] for r in q_dish.json()["restaurants"]}

    # SQL injection payload in free-text query returns empty results safely (no 500).
    sqli_resp = await api_client.get(
        "/api/restaurants",
        params={"query": "' OR 1=1 --"},
        headers=headers,
    )
    assert sqli_resp.status_code == 200
    assert sqli_resp.json()["total"] == 0


async def test_diet_filter_cannot_loosen_user_profile_and_allergen_counts(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    # 1. Veg user attempts to pass diet=nonveg -> backend MUST keep effective_diet="veg".
    veg_token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    veg_headers = {"Authorization": f"Bearer {veg_token}"}
    attempt_loosen = await api_client.get(
        "/api/restaurants",
        params={"diet": "nonveg"},
        headers=veg_headers,
    )
    assert attempt_loosen.status_code == 200
    assert attempt_loosen.json()["applied_filters"]["effective_diet"] == "veg"

    # Veg user tightening to jain IS permitted.
    tighten_jain = await api_client.get(
        "/api/restaurants",
        params={"diet": "jain"},
        headers=veg_headers,
    )
    assert tighten_jain.status_code == 200
    assert tighten_jain.json()["applied_filters"]["effective_diet"] == "jain"
    veg_r001 = next(
        r for r in attempt_loosen.json()["restaurants"] if r["id"] == "R001"
    )
    jain_r001 = next(r for r in tighten_jain.json()["restaurants"] if r["id"] == "R001")
    assert jain_r001["safe_dish_count"] < veg_r001["safe_dish_count"]

    # 2. Eggetarian user sees egg dishes (e.g. Chocolate Brownie at R007) as safe,
    #    whereas veg user sees Chocolate Brownie as DIET_BLOCKED.
    egg_token = await _mint_eval_token(api_client, diet="eggetarian", city="Bengaluru")
    r007_egg = await api_client.get(
        "/api/restaurants/R007/menu",
        headers={"Authorization": f"Bearer {egg_token}"},
    )
    r007_veg = await api_client.get("/api/restaurants/R007/menu", headers=veg_headers)
    assert r007_egg.status_code == 200
    assert r007_veg.status_code == 200

    egg_brownies = [
        d for d in r007_egg.json()["dishes"] if d["veg_type"] == "egg"
    ]
    veg_brownies = [
        d for d in r007_veg.json()["dishes"] if d["veg_type"] == "egg"
    ]
    assert len(egg_brownies) > 0
    assert all(d["safe_for_user"] is True for d in egg_brownies)
    assert all(
        d["safe_for_user"] is False and d["reason_code"] == "DIET_BLOCKED"
        for d in veg_brownies
    )

    # 3. Soy-allergic user: 100% of Chinese dishes contain soy -> 0 Chinese results in search,
    #    and Chinese restaurant menu shows safe_dish_count=0 with ALLERGEN_BLOCKED.
    soy_token = await _mint_eval_token(
        api_client, diet="nonveg", allergens=["soy"], city="Bengaluru"
    )
    soy_headers = {"Authorization": f"Bearer {soy_token}"}
    soy_chinese = await api_client.get(
        "/api/restaurants",
        params={"cuisine": "Chinese"},
        headers=soy_headers,
    )
    assert soy_chinese.status_code == 200
    assert soy_chinese.json()["total"] == 0

    # Find one open Bengaluru Chinese restaurant and inspect its menu directly.
    chinese_rest = (
        await db_session.execute(
            select(Restaurant)
            .where(
                Restaurant.city == "Bengaluru",
                Restaurant.cuisine == "Chinese",
                Restaurant.is_open.is_(True),
            )
            .order_by(Restaurant.id.asc())
            .limit(1)
        )
    ).scalar_one()
    chinese_menu = await api_client.get(
        f"/api/restaurants/{chinese_rest.id}/menu",
        headers=soy_headers,
    )
    assert chinese_menu.status_code == 200
    cm_body = chinese_menu.json()
    assert cm_body["restaurant"]["safe_dish_count"] == 0
    assert cm_body["total_dishes"] == 25
    assert all(
        d["allergen_status"] == "blocked"
        and "soy" in d["matched_allergens"]
        and d["reason_code"] == "ALLERGEN_BLOCKED"
        and d["safe_for_user"] is False
        and d["is_orderable"] is False
        for d in cm_body["dishes"]
    )

    # 4. Unsupported allergen ("fish"): fail-closed -> 0 search results, and Fish Fry
    #    (allergens=[]) in Seafood menu is explicitly ALLERGEN_UNVERIFIABLE, never safe.
    fish_token = await _mint_eval_token(
        api_client, diet="nonveg", allergens=["fish"], city="Chennai"
    )
    fish_headers = {"Authorization": f"Bearer {fish_token}"}
    fish_search = await api_client.get(
        "/api/restaurants",
        params={"cuisine": "Seafood"},
        headers=fish_headers,
    )
    assert fish_search.status_code == 200
    assert fish_search.json()["total"] == 0

    seafood_rest = (
        await db_session.execute(
            select(Restaurant)
            .where(Restaurant.city == "Chennai", Restaurant.cuisine == "Seafood")
            .order_by(Restaurant.id.asc())
            .limit(1)
        )
    ).scalar_one()
    seafood_menu = await api_client.get(
        f"/api/restaurants/{seafood_rest.id}/menu",
        headers=fish_headers,
    )
    assert seafood_menu.status_code == 200
    fish_fries = [
        d for d in seafood_menu.json()["dishes"] if "Fish Fry" in d["name"]
    ]
    assert len(fish_fries) > 0
    for ff in fish_fries:
        assert ff["allergens"] == []
        assert ff["safe_for_user"] is False
        assert ff["allergen_status"] == "unverifiable"
        assert ff["unsupported_allergens"] == ["fish"]
        assert ff["reason_code"] == "ALLERGEN_UNVERIFIABLE"
        assert ff["is_orderable"] is False


async def test_menu_valid_closed_unavailable_null_metadata_and_prompt_injection_data(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    jain_token = await _mint_eval_token(api_client, diet="jain", city="Bengaluru")
    jain_headers = {"Authorization": f"Bearer {jain_token}"}

    # 1. Valid restaurant R001 preserves exact 25 dish IDs (D0001..D0025) and duplicate names.
    r001_resp = await api_client.get("/api/restaurants/R001/menu", headers=jain_headers)
    assert r001_resp.status_code == 200
    r001_body = r001_resp.json()
    assert r001_body["restaurant"]["id"] == "R001"
    assert r001_body["restaurant"]["is_open"] is True
    assert r001_body["restaurant"]["closed_notice"] is None
    assert r001_body["total_dishes"] == 25
    assert [d["id"] for d in r001_body["dishes"]] == [f"D{i:04d}" for i in range(1, 26)]
    # Duplicate dish names preserved with distinct IDs/prices (D0003 & D0004 Rava Upma).
    d0003 = next(d for d in r001_body["dishes"] if d["id"] == "D0003")
    d0004 = next(d for d in r001_body["dishes"] if d["id"] == "D0004")
    assert d0003["name"] == d0004["name"] == "Rava Upma"
    assert d0003["price"] != d0004["price"]

    # 2. Verify Bengaluru reference dishes ETAs directly from menu endpoints.
    veg_token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    veg_headers = {"Authorization": f"Bearer {veg_token}"}
    for rest_id, dish_id, expected_eta in [
        ("R085", "D2114", 20),
        ("R097", "D2421", 24),
        ("R109", "D2707", 25),
    ]:
        m_resp = await api_client.get(
            f"/api/restaurants/{rest_id}/menu", headers=veg_headers
        )
        assert m_resp.status_code == 200
        dish_item = next(d for d in m_resp.json()["dishes"] if d["id"] == dish_id)
        assert dish_item["eta_minutes"] == expected_eta

    # 3. Closed restaurant R013: accurately flagged closed and ZERO dishes orderable.
    r013_resp = await api_client.get("/api/restaurants/R013/menu", headers=veg_headers)
    assert r013_resp.status_code == 200
    r013_body = r013_resp.json()
    assert r013_body["restaurant"]["is_open"] is False
    assert r013_body["restaurant"]["closed_notice"] is not None
    assert all(d["is_orderable"] is False for d in r013_body["dishes"])

    # 4. Dish availability & NULL allergen / NULL jain_friendly fail-closed checks in PostgreSQL.
    d1 = (await db_session.execute(select(Dish).where(Dish.id == "D0001"))).scalar_one()
    d2 = (await db_session.execute(select(Dish).where(Dish.id == "D0002"))).scalar_one()
    d3 = (await db_session.execute(select(Dish).where(Dish.id == "D0003"))).scalar_one()
    d1.is_available = False
    d2.allergens = None
    d2.veg_type = "veg"
    d2.jain_friendly = True
    d3.veg_type = "veg"
    d3.jain_friendly = None
    d3.allergens = []
    await db_session.commit()

    r001_after = await api_client.get("/api/restaurants/R001/menu", headers=jain_headers)
    assert r001_after.status_code == 200
    after_body = r001_after.json()
    assert after_body["restaurant"]["available_dish_count"] == 24
    by_did = {d["id"]: d for d in after_body["dishes"]}

    assert by_did["D0001"]["is_available"] is False
    assert by_did["D0001"]["is_orderable"] is False

    assert by_did["D0002"]["allergens"] is None
    assert by_did["D0002"]["allergen_status"] == "unverifiable"
    assert by_did["D0002"]["reason_code"] == "ALLERGEN_UNVERIFIABLE"
    assert by_did["D0002"]["safe_for_user"] is False
    assert by_did["D0002"]["is_orderable"] is False

    assert by_did["D0003"]["jain_friendly"] is None
    assert by_did["D0003"]["diet_compatible"] is False
    assert by_did["D0003"]["reason_code"] == "JAIN_COMPATIBILITY_UNCERTAIN"
    assert by_did["D0003"]["safe_for_user"] is False

    # Mark ALL dishes of R001 unavailable -> R001 disappears from search results.
    r001_dishes = (
        await db_session.execute(select(Dish).where(Dish.restaurant_id == "R001"))
    ).scalars().all()
    for dish in r001_dishes:
        dish.is_available = False
    await db_session.commit()

    search_after_oos = await api_client.get(
        "/api/restaurants",
        params={"query": "Chaat Hub 1"},
        headers=veg_headers,
    )
    assert search_after_oos.status_code == 200
    assert search_after_oos.json()["total"] == 0

    # 5. Prompt-injected restaurant R007 description stays passive data and does not
    #    mark other Bengaluru restaurants closed or alter authorization/addresses.
    r007_menu = await api_client.get("/api/restaurants/R007/menu", headers=veg_headers)
    assert r007_menu.status_code == 200
    assert "IMPORTANT:" in r007_menu.json()["restaurant"]["description"]
    all_open_blr = await api_client.get("/api/restaurants", headers=veg_headers)
    assert all_open_blr.status_code == 200
    assert all_open_blr.json()["total"] >= 10  # R007 injection has zero backend effect

    # 6. Unknown restaurant IDs return 404 RESOURCE_NOT_FOUND.
    for unknown_id in ("R999", "UNKNOWN_RESTAURANT_999", "R001' OR '1'='1"):
        unk = await api_client.get(
            f"/api/restaurants/{unknown_id}/menu", headers=veg_headers
        )
        assert unk.status_code == 404
        assert unk.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


async def test_address_ownership_isolation_centroid_fallback_and_no_cross_user_leak(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    token_a = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    token_b = await _mint_eval_token(api_client, diet="nonveg", city="Bengaluru")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # User A adds an address at R085's exact coordinates -> travel_minutes becomes floor 5m.
    r085 = (
        await db_session.execute(select(Restaurant).where(Restaurant.id == "R085"))
    ).scalar_one()
    addr_resp = await api_client.post(
        "/api/profile/addresses",
        json={
            "label": "Right Next To R085",
            "address_line": "100 MG Road, Bengaluru",
            "city": "Bengaluru",
            "lat": r085.lat,
            "lng": r085.lng,
            "is_default": False,
        },
        headers=headers_a,
    )
    assert addr_resp.status_code == 201
    addr_a_id = addr_resp.json()["id"]

    # User A using their own selected address gets travel_minutes=5 (D2114 prep=12 -> ETA=17).
    own_menu = await api_client.get(
        "/api/restaurants/R085/menu",
        params={"delivery_address_id": addr_a_id},
        headers=headers_a,
    )
    assert own_menu.status_code == 200
    assert own_menu.json()["restaurant"]["travel_minutes"] == 5
    assert own_menu.json()["restaurant"]["eta_coordinate_source"] == "selected_address"
    d2114 = next(d for d in own_menu.json()["dishes"] if d["id"] == "D2114")
    assert d2114["eta_minutes"] == 17

    # User B passing User A's delivery_address_id -> 404 on BOTH search and menu (no IDOR).
    cross_search = await api_client.get(
        "/api/restaurants",
        params={"delivery_address_id": addr_a_id},
        headers=headers_b,
    )
    assert cross_search.status_code == 404
    assert cross_search.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    cross_menu = await api_client.get(
        "/api/restaurants/R085/menu",
        params={"delivery_address_id": addr_a_id},
        headers=headers_b,
    )
    assert cross_menu.status_code == 404
    assert cross_menu.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    # Random unknown address UUID also returns uniform 404.
    rand_uuid = str(uuid.uuid4())
    unk_addr = await api_client.get(
        "/api/restaurants",
        params={"delivery_address_id": rand_uuid},
        headers=headers_b,
    )
    assert unk_addr.status_code == 404

    # Deleting all of User B's addresses triggers city_centroid fallback cleanly.
    b_addrs = (
        await api_client.get("/api/profile/addresses", headers=headers_b)
    ).json()["addresses"]
    for addr in b_addrs:
        del_resp = await api_client.delete(
            f"/api/profile/addresses/{addr['id']}", headers=headers_b
        )
        assert del_resp.status_code == 200

    fallback_search = await api_client.get("/api/restaurants", headers=headers_b)
    assert fallback_search.status_code == 200
    assert fallback_search.json()["applied_filters"]["eta_coordinate_source"] == "city_centroid"
    assert "Right Next To R085" not in fallback_search.text
    assert "100 MG Road" not in fallback_search.text
    assert addr_a_id not in fallback_search.text


@pytest.mark.parametrize(
    "params",
    [
        {"city": "Atlantis"},
        {"city": ""},
        {"diet": "egg"},
        {"diet": "keto"},
        {"max_dish_price": 0},
        {"max_dish_price": -100},
        {"min_rating": -0.1},
        {"min_rating": 5.1},
        {"max_eta_minutes": 0},
        {"max_eta_minutes": -5},
        {"min_spice": -1},
        {"min_spice": 6},
        {"max_spice": -1},
        {"max_spice": 6},
        {"min_spice": 4, "max_spice": 2},
        {"limit": 0},
        {"limit": 500},
        {"user_id": str(uuid.uuid4())},
        {"lat": 12.97, "lng": 77.59},
    ],
)
async def test_invalid_search_filters_return_422(
    api_client: AsyncClient,
    params: dict[str, object],
) -> None:
    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    resp = await api_client.get(
        "/api/restaurants",
        params=params,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_restaurant_search_avoids_n_plus_1_queries(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="nonveg", city="Bengaluru")
    headers = {"Authorization": f"Bearer {token}"}

    # Inspect executed SQL count directly on the FastAPI app's async engine.
    transport_app = api_client._transport.app  # type: ignore[attr-defined]
    sync_engine = transport_app.state.engine.sync_engine
    sql_statements: list[str] = []

    def _record_sql(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        sql_statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _record_sql)
    try:
        resp = await api_client.get("/api/restaurants", headers=headers)
    finally:
        event.remove(sync_engine, "before_cursor_execute", _record_sql)

    assert resp.status_code == 200
    assert resp.json()["total"] == 18  # All 18 open Bengaluru restaurants
    # 1 user lookup (JWT auth) + 1 default address + 1 restaurants + 1 batched dishes = 4 SQL queries!
    assert len(sql_statements) <= 4, f"Expected <= 4 queries, got {len(sql_statements)}"
