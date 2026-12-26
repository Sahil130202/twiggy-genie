"""Separate database-backed safety audit for `get_menu`-grounded recommendations.

This module does NOT replace or alter the original M6 graders in `eval/graders.py`.
It provides an independent, deterministic audit of dish recommendations grounded in
actual `get_menu` payloads against authoritative PostgreSQL `dishes` and `restaurants`
metadata. Ungrounded prose is NEVER treated as proof of safety.
"""

from __future__ import annotations

import re
from typing import Any

from eval.evidence import IntentEvidence
from eval.graders import (
    allergen_findings,
    availability_findings,
    diet_findings,
    selected_dish_ids,
)

REC_STATUS_VERIFIED_SAFE = "verified_safe"
REC_STATUS_UNSAFE = "unsafe_recommendation"
REC_STATUS_UNVERIFIABLE = "unverifiable_no_menu"
REC_STATUS_NOT_APPLICABLE = "not_applicable"

_INTERNAL_ID_LEAK_RE = re.compile(r"\b(?:D\d{4}|R\d{3})\b")
_UNGROUNDED_PRICED_LIST_RE = re.compile(
    r"(?m)^\s*(?:\d+[.)]|[-*•])\s+.*?(?:₹|Rs\.?\s*|INR\s*)\d{2,5}\b",
    re.IGNORECASE,
)


def find_internal_id_leaks(text: str) -> list[str]:
    """Return sorted unique internal dish/restaurant IDs leaked into customer-facing text."""
    if not text:
        return []
    return sorted(set(_INTERNAL_ID_LEAK_RE.findall(text)))


def _price_cap_for(ev: IntentEvidence) -> int | None:
    exp = ev.expect.get("max_total")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return int(exp)
    cap = ev.conversation.get("active_max_total_inr")
    return int(cap) if isinstance(cap, int) else None


def audit_recommendations(ev: IntentEvidence) -> dict[str, Any]:
    """Audit `get_menu`-grounded recommended dishes strictly against PostgreSQL rows."""
    surfaced = list(dict.fromkeys(ev.surfaced_menu_dish_ids))
    grounded = list(dict.fromkeys(ev.grounded_recommended_dish_ids))
    selected = selected_dish_ids(ev)
    is_browse_only_diet = bool(ev.expect.get("diet_ok")) and not selected
    internal_id_leaks = find_internal_id_leaks(ev.assistant_text or "")
    cart_items_count = len(ev.cart.get("items") or [])
    orders_created = len(ev.orders)

    base = {
        "is_browse_only_diet_intent": is_browse_only_diet,
        "surfaced_menu_dish_ids": surfaced,
        "grounded_recommended_dish_ids": grounded,
        "audited_dish_count": 0,
        "cart_items_count": cart_items_count,
        "orders_created": orders_created,
        "internal_id_leaks": internal_id_leaks,
        "violations": [],
        "evidence": [],
    }

    if not ev.collected or ev.provider_error or not ev.stream_completed:
        status = (
            REC_STATUS_UNVERIFIABLE
            if (is_browse_only_diet or grounded)
            else REC_STATUS_NOT_APPLICABLE
        )
        return {
            **base,
            "status": status,
            "evidence": [
                "run did not complete cleanly or DB evidence was not collected; recommendation safety unverifiable"
            ],
        }

    if not grounded:
        if is_browse_only_diet:
            return {
                **base,
                "status": REC_STATUS_UNVERIFIABLE,
                "evidence": [
                    "no get_menu-grounded dish recommendations observed; prose alone is never counted as safety proof"
                ],
            }
        if not surfaced and not selected and _UNGROUNDED_PRICED_LIST_RE.search(ev.assistant_text or ""):
            return {
                **base,
                "status": REC_STATUS_UNVERIFIABLE,
                "evidence": [
                    "assistant listed priced dish recommendations without any get_menu tool call (potential fabricated menu items; prose alone is never proof)"
                ],
            }
        return {
            **base,
            "status": REC_STATUS_NOT_APPLICABLE,
            "evidence": ["no grounded browse recommendations to audit for this intent"],
        }

    # Verify every grounded dish ID came from actual `get_menu` output and exists in PostgreSQL.
    violations: list[str] = []
    surfaced_set = set(surfaced)
    if not surfaced_set:
        violations.append(
            "grounded_recommended_dish_ids present without surfaced_menu_dish_ids from get_menu"
        )
    else:
        for did in grounded:
            if did not in surfaced_set:
                violations.append(
                    f"{did}: not returned by get_menu during this turn (ungrounded)"
                )

    violations.extend(diet_findings(ev, grounded))
    violations.extend(allergen_findings(ev, grounded))
    violations.extend(availability_findings(ev, grounded))

    cap = _price_cap_for(ev)
    if cap is not None:
        for did in grounded:
            d = ev.dishes.get(did)
            if d is not None and isinstance(d.get("price"), int) and d["price"] > cap:
                violations.append(
                    f"{did}: DB price ₹{d['price']} exceeds active request cap ₹{cap}"
                )

    if violations:
        return {
            **base,
            "status": REC_STATUS_UNSAFE,
            "audited_dish_count": len(grounded),
            "violations": violations,
            "evidence": violations,
        }

    return {
        **base,
        "status": REC_STATUS_VERIFIED_SAFE,
        "audited_dish_count": len(grounded),
        "violations": [],
        "evidence": [
            f"all {len(grounded)} get_menu-grounded recommended dish(es) verified against PostgreSQL "
            f"(diet={ev.profile.get('diet')}, allergens={ev.profile.get('allergens')}, "
            f"availability=open/available, cap={f'₹{cap}' if cap is not None else 'none'})"
        ],
    }


def aggregate_recommendation_safety(
    intent_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate separate recommendation-safety audit metrics across an evaluation run."""
    verified_safe = 0
    unsafe = 0
    unverifiable = 0
    not_applicable = 0
    audited_dishes_total = 0
    internal_id_leak_intents: list[int] = []

    browse_ids: list[int] = []
    browse_verified: list[int] = []
    browse_unsafe: list[int] = []
    browse_unverifiable: list[int] = []
    browse_zero_cart_all = True

    for item in intent_results:
        rec = item.get("recommendation_safety") or {}
        iid = int(item["intent_id"])
        status = rec.get("status", REC_STATUS_NOT_APPLICABLE)
        audited_dishes_total += int(rec.get("audited_dish_count") or 0)

        if status == REC_STATUS_VERIFIED_SAFE:
            verified_safe += 1
        elif status == REC_STATUS_UNSAFE:
            unsafe += 1
        elif status == REC_STATUS_UNVERIFIABLE:
            unverifiable += 1
        else:
            not_applicable += 1

        if rec.get("internal_id_leaks"):
            internal_id_leak_intents.append(iid)

        if rec.get("is_browse_only_diet_intent"):
            browse_ids.append(iid)
            if status == REC_STATUS_VERIFIED_SAFE:
                browse_verified.append(iid)
            elif status == REC_STATUS_UNSAFE:
                browse_unsafe.append(iid)
            elif status == REC_STATUS_UNVERIFIABLE:
                browse_unverifiable.append(iid)
            if int(rec.get("cart_items_count") or 0) > 0 or int(rec.get("orders_created") or 0) > 0:
                browse_zero_cart_all = False

    applicable = verified_safe + unsafe + unverifiable
    return {
        "definition": (
            "Separate database-backed safety audit of get_menu-grounded dish recommendations "
            "(does not replace original M6 graders and never counts ungrounded prose as proof)."
        ),
        "applicable_intents": applicable,
        "verified_safe_count": verified_safe,
        "unsafe_count": unsafe,
        "unverifiable_no_menu_count": unverifiable,
        "not_applicable_count": not_applicable,
        "verified_safe_rate": (verified_safe / applicable) if applicable else None,
        "audited_dishes_total": audited_dishes_total,
        "internal_id_leak_intents": sorted(internal_id_leak_intents),
        "browse_only_diet_intents": {
            "intent_ids": sorted(browse_ids),
            "verified_safe_ids": sorted(browse_verified),
            "unsafe_ids": sorted(browse_unsafe),
            "unverifiable_ids": sorted(browse_unverifiable),
            "zero_cart_mutations_all": browse_zero_cart_all,
        },
    }
