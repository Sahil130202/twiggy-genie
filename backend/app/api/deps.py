"""Shared FastAPI dependencies for settings, database sessions, and authenticated user."""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.db import get_db_session
from app.core.security import extract_bearer_token, resolve_authenticated_user
from app.models.user import User


def get_app_settings(request: Request) -> Settings:
    """Return the active Settings instance bound to the FastAPI application."""
    return request.app.state.settings


async def get_current_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> User:
    """Authenticate Bearer JWT and return the live PostgreSQL User record.

    Identity is derived strictly from the verified JWT `sub` claim; never from
    client-supplied `user_id` parameters.
    """
    token = extract_bearer_token(request.headers.get("authorization"))
    return await resolve_authenticated_user(token, session, settings)


DbSessionDep = Annotated[AsyncSession, Depends(get_db_session)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]
CurrentUserDep = Annotated[User, Depends(get_current_user)]
