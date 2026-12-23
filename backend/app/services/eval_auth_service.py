"""Mandatory POST /api/eval/token user provisioning service."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import partition_allergens
from app.core.security import generate_unusable_password_hash, mint_access_token
from app.models.user import User
from app.schemas.eval_auth import EvalTokenRequest
from app.services.profile_service import build_city_centroid_address


async def provision_eval_user_token(
    session: AsyncSession,
    payload: EvalTokenRequest,
    settings: Settings,
) -> str:
    """Create a brand-new isolated eval user with city-centroid address and return JWT."""
    user_id = uuid.uuid4()
    supported_allergens, unsupported_allergens = partition_allergens(payload.allergens)

    user = User(
        id=user_id,
        email=f"eval+{user_id}@eval.twiggy.local",
        password_hash=generate_unusable_password_hash(),
        full_name=f"Eval User {str(user_id)[:8]}",
        diet=payload.diet,
        allergens=supported_allergens,
        unsupported_allergens=unsupported_allergens,
        city=payload.city,
        budget_inr=payload.budget,
        max_spice_level=None,
        is_eval_user=True,
    )
    session.add(user)
    await session.flush()
    session.add(build_city_centroid_address(user.id, user.city))
    await session.commit()

    token, _expires_in = mint_access_token(
        user.id,
        settings,
        ttl_minutes=settings.eval_token_ttl_minutes,
    )
    return token
