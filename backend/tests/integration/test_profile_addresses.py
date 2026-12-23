"""PostgreSQL integration tests for /api/profile and /api/profile/addresses CRUD & isolation."""

import asyncio

from httpx import AsyncClient


async def _register_and_headers(
    client: AsyncClient,
    *,
    email: str,
    city: str = "Bengaluru",
    diet: str = "veg",
    allergens: list[str] | None = None,
    budget_inr: int | None = 500,
) -> tuple[dict[str, str], dict[str, object]]:
    resp = await client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "StrongPass123",
            "full_name": email.split("@")[0],
            "diet": diet,
            "allergens": allergens or [],
            "city": city,
            "budget_inr": budget_inr,
            "max_spice_level": 3,
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data["user"]


async def test_profile_partial_updates_and_unsupported_allergen_preservation(
    api_client: AsyncClient,
) -> None:
    headers, _ = await _register_and_headers(
        api_client,
        email="profile_user@example.com",
        diet="veg",
        allergens=["dairy", "fish"],
        budget_inr=750,
    )

    # Initial GET /api/profile reflects partitioned allergens.
    get_res = await api_client.get("/api/profile", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json()["allergens"] == ["dairy"]
    assert get_res.json()["unsupported_allergens"] == ["fish"]
    assert get_res.json()["budget_inr"] == 750

    # Partial update of unrelated field preserves diet, budget, allergens, and unsupported_allergens.
    p1 = await api_client.put(
        "/api/profile",
        headers=headers,
        json={"city": "Pune"},
    )
    assert p1.status_code == 200
    assert p1.json()["city"] == "Pune"
    assert p1.json()["diet"] == "veg"
    assert p1.json()["budget_inr"] == 750
    assert p1.json()["allergens"] == ["dairy"]
    assert p1.json()["unsupported_allergens"] == ["fish"]

    # Updating `allergens` alone must NOT silently drop existing `unsupported_allergens`,
    # and any unrecognized tag supplied in `allergens` is unioned into `unsupported_allergens`.
    p2 = await api_client.put(
        "/api/profile",
        headers=headers,
        json={"allergens": ["peanut", "sesame"]},
    )
    assert p2.status_code == 200
    assert p2.json()["allergens"] == ["peanut"]
    assert p2.json()["unsupported_allergens"] == ["fish", "sesame"]

    # Explicitly updating both allergen fields replaces both cleanly after partitioning.
    p3 = await api_client.put(
        "/api/profile",
        headers=headers,
        json={
            "allergens": ["gluten"],
            "unsupported_allergens": ["mustard", "soy"],
        },
    )
    assert p3.status_code == 200
    assert p3.json()["allergens"] == ["gluten", "soy"]
    assert p3.json()["unsupported_allergens"] == ["mustard"]

    # Nullable fields (budget_inr, max_spice_level) can be explicitly cleared to null;
    # non-nullable diet cannot be null.
    p4 = await api_client.put(
        "/api/profile",
        headers=headers,
        json={"diet": "jain", "budget_inr": None, "max_spice_level": None},
    )
    assert p4.status_code == 200
    assert p4.json()["diet"] == "jain"
    assert p4.json()["budget_inr"] is None
    assert p4.json()["max_spice_level"] is None

    bad_null_diet = await api_client.put(
        "/api/profile",
        headers=headers,
        json={"diet": None},
    )
    assert bad_null_diet.status_code == 422

    # Extra unknown field (e.g., user_id or max_total_inr) rejected with 422.
    extra_res = await api_client.put(
        "/api/profile",
        headers=headers,
        json={"user_id": "00000000-0000-0000-0000-000000000000"},
    )
    assert extra_res.status_code == 422


async def test_address_crud_lat_lng_default_switching_and_safe_deletion(
    api_client: AsyncClient,
) -> None:
    headers, _ = await _register_and_headers(
        api_client,
        email="addr_user@example.com",
        city="Bengaluru",
    )

    # Registration auto-created 1 default city-centroid address.
    list1 = await api_client.get("/api/profile/addresses", headers=headers)
    assert list1.status_code == 200
    initial_addrs = list1.json()["addresses"]
    assert len(initial_addrs) == 1
    default_id_1 = initial_addrs[0]["id"]
    assert initial_addrs[0]["is_default"] is True

    # Invalid coordinates rejected with 422.
    for bad_lat, bad_lng in [(-91.0, 77.5), (91.0, 77.5), (12.9, -181.0), (12.9, 181.0)]:
        bad = await api_client.post(
            "/api/profile/addresses",
            headers=headers,
            json={
                "label": "Bad",
                "address_line": "Nowhere",
                "city": "Bengaluru",
                "lat": bad_lat,
                "lng": bad_lng,
            },
        )
        assert bad.status_code == 422

    # Add second address as new default -> atomically unsets first default.
    c2 = await api_client.post(
        "/api/profile/addresses",
        headers=headers,
        json={
            "label": "Office",
            "address_line": "100 Indiranagar 100ft Rd",
            "city": "Bengaluru",
            "lat": 12.9784,
            "lng": 77.6408,
            "is_default": True,
        },
    )
    assert c2.status_code == 201
    office_id = c2.json()["id"]
    assert c2.json()["is_default"] is True

    # Add third non-default address.
    c3 = await api_client.post(
        "/api/profile/addresses",
        headers=headers,
        json={
            "label": "Gym",
            "address_line": "Koramangala 4th Block",
            "city": "Bengaluru",
            "lat": 12.9352,
            "lng": 77.6245,
            "is_default": False,
        },
    )
    assert c3.status_code == 201
    gym_id = c3.json()["id"]

    list2 = (await api_client.get("/api/profile/addresses", headers=headers)).json()["addresses"]
    assert sum(1 for a in list2 if a["is_default"]) == 1
    assert [a["id"] for a in list2 if a["is_default"]] == [office_id]

    # Concurrent default-address switches must preserve strictly 1 default without 500s.
    r_a, r_b = await asyncio.gather(
        api_client.put(
            f"/api/profile/addresses/{default_id_1}",
            headers=headers,
            json={"is_default": True},
        ),
        api_client.put(
            f"/api/profile/addresses/{gym_id}",
            headers=headers,
            json={"is_default": True},
        ),
    )
    assert r_a.status_code == 200
    assert r_b.status_code == 200
    list3 = (await api_client.get("/api/profile/addresses", headers=headers)).json()["addresses"]
    assert sum(1 for a in list3 if a["is_default"]) == 1

    # Explicitly make office default, then delete office -> promotes a remaining address to default.
    set_office = await api_client.put(
        f"/api/profile/addresses/{office_id}",
        headers=headers,
        json={"label": "HQ Office", "is_default": True},
    )
    assert set_office.status_code == 200
    assert set_office.json()["label"] == "HQ Office"

    del_default = await api_client.delete(
        f"/api/profile/addresses/{office_id}",
        headers=headers,
    )
    assert del_default.status_code == 200
    assert del_default.json()["deleted"] is True
    assert del_default.json()["new_default_address_id"] in {default_id_1, gym_id}

    # Delete remaining two addresses (including the last remaining default) cleanly.
    rem1 = await api_client.delete(f"/api/profile/addresses/{default_id_1}", headers=headers)
    assert rem1.status_code == 200
    rem2 = await api_client.delete(f"/api/profile/addresses/{gym_id}", headers=headers)
    assert rem2.status_code == 200
    assert rem2.json()["new_default_address_id"] is None

    final_list = (await api_client.get("/api/profile/addresses", headers=headers)).json()[
        "addresses"
    ]
    assert final_list == []


async def test_cross_user_profile_and_address_isolation_returns_404(
    api_client: AsyncClient,
) -> None:
    headers_a, user_a = await _register_and_headers(
        api_client, email="user_a@example.com", city="Delhi"
    )
    headers_b, user_b = await _register_and_headers(
        api_client, email="user_b@example.com", city="Mumbai"
    )

    addrs_b = (await api_client.get("/api/profile/addresses", headers=headers_b)).json()[
        "addresses"
    ]
    addr_b_id = addrs_b[0]["id"]

    # User A only sees User A's profile and addresses.
    assert (await api_client.get("/api/profile", headers=headers_a)).json()["id"] == user_a["id"]
    addrs_a = (await api_client.get("/api/profile/addresses", headers=headers_a)).json()[
        "addresses"
    ]
    assert all(a["id"] != addr_b_id for a in addrs_a)

    # User A cannot update or delete User B's address -> uniform 404 RESOURCE_NOT_FOUND.
    upd_cross = await api_client.put(
        f"/api/profile/addresses/{addr_b_id}",
        headers=headers_a,
        json={"label": "Hijacked"},
    )
    assert upd_cross.status_code == 404
    assert upd_cross.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    del_cross = await api_client.delete(
        f"/api/profile/addresses/{addr_b_id}",
        headers=headers_a,
    )
    assert del_cross.status_code == 404
    assert del_cross.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    # Confirm User B's address and profile are completely untouched.
    still_b = (await api_client.get("/api/profile/addresses", headers=headers_b)).json()[
        "addresses"
    ]
    assert len(still_b) == 1
    assert still_b[0]["id"] == addr_b_id
    assert still_b[0]["label"] == "Default"
    assert (await api_client.get("/api/profile", headers=headers_b)).json()["id"] == user_b["id"]
