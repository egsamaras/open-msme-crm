from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import request_context
from app.core.security import decode_access_token
from app.db.session import get_session
from app.models import User
from app.models.enums import Role

SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def get_optional_user(request: Request, session: SessionDep) -> User | None:
    """The signed-in user, or None: for the public routes that tell signed-in users more."""
    token = request.cookies.get(get_settings().cookie_name)
    user_id = decode_access_token(token) if token else None
    user = await session.get(User, user_id) if user_id else None
    if user is None or not user.is_active:
        return None
    ctx = request_context.get()
    if ctx is not None:
        ctx["user_id"] = str(user.id)  # for the request's log line
    return user


async def get_current_user(user: Annotated[User | None, Depends(get_optional_user)]) -> User:
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    return user


OptionalUser = Annotated[User | None, Depends(get_optional_user)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def require_roles(*roles: Role) -> Callable[[User], Awaitable[User]]:
    """Allow the listed roles. ADMIN is always allowed."""
    allowed = {*roles, Role.ADMIN}

    async def check(user: CurrentUser) -> User:
        if user.role not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Your role can't do this")
        return user

    return check
