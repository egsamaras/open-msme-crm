import hashlib
import hmac
import ipaddress
import logging
import math
import secrets
from functools import cache

from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy import select

from app.api.deps import CurrentUser, OptionalUser, SessionDep
from app.core.config import get_settings
from app.core.logging import log_event, request_context
from app.core.security import create_access_token, hash_password, verify_password
from app.models import User
from app.schemas.common import LoginIn, PersonaSwitchIn, SessionOut, UserOut
from app.services import audit
from app.services.login_throttle import LoginThrottle, Refused

router = APIRouter(prefix="/api/auth", tags=["auth"])
logger = logging.getLogger(__name__)
WRONG_LOGIN = "Wrong email or password"


@cache
def _dummy_hash() -> str:
    """A hash of nothing anyone knows: an unknown email is checked against it, so it takes as
    long as a known one and the answer's timing doesn't say which emails exist."""
    return hash_password(secrets.token_urlsafe(32))


def _set_session_cookie(response: Response, user: User) -> None:
    s = get_settings()
    response.set_cookie(
        s.cookie_name,
        create_access_token(user.id, user.role),
        max_age=s.access_token_minutes * 60,
        httponly=True,
        secure=s.cookie_secure,
        samesite="lax",
        path="/",
    )


def _note_signed_in(user: User) -> None:
    """Put the new session's user id on this request's log line (`RequestContextMiddleware`)."""
    ctx = request_context.get()
    if ctx is not None:
        ctx["user_id"] = str(user.id)


IN_PROGRESS = "Another sign-in is in progress. Try again in a moment."


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}{'' if n == 1 else 's'}"


def _too_many(refused: Refused) -> HTTPException:
    """The 429 for a refused attempt. A lock names its wait (seconds under a minute, else whole
    minutes rounded up); an attempt refused only because others are still in flight is no lock
    and says so, with the same short Retry-After."""
    seconds = refused.seconds
    if not refused.locked:
        detail = IN_PROGRESS
    elif seconds < 60:
        detail = f"Too many failed sign-ins. Try again in {_plural(seconds, 'second')}."
    else:
        detail = (
            f"Too many failed sign-ins. Try again in {_plural(math.ceil(seconds / 60), 'minute')}."
        )
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS, detail, headers={"Retry-After": str(seconds)}
    )


# The network an audited `client_ref` stands for: wide enough that the hash names no one host.
CLIENT_REF_PREFIX = {4: 24, 6: 48}


def client_ref(ip: str) -> str:
    """What the audit trail keeps of a client address: a keyed hash (HMAC-SHA256 with the server's
    JWT_SECRET, 16 hex characters) of its /24 (IPv4) or /48 (IPv6) network, or "unknown". Repeat
    attempts from one network still match, but the append-only trail, which can never forget a
    row, holds no address: without the key the hash can't be turned back into one, and a new key
    unlinks every earlier ref."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    network = ipaddress.ip_network(f"{addr}/{CLIENT_REF_PREFIX[addr.version]}", strict=False)
    key = get_settings().jwt_secret.encode()
    return hmac.new(key, f"client:{network}".encode(), hashlib.sha256).hexdigest()[:16]


def _client_ip(request: Request) -> str:
    """The peer address uvicorn settled on, or "unknown" when it is not an IP address. Defence in
    depth: uvicorn only takes X-Forwarded-For from FORWARDED_ALLOW_IPS, but a value that is not an
    address must never become a throttle key or an audited `payload.client_ref`."""
    host = request.client.host if request.client else ""
    try:
        return str(ipaddress.ip_address(host.strip()))
    except ValueError:
        return "unknown"


@router.post("/login", response_model=UserOut)
async def login(body: LoginIn, request: Request, response: Response, session: SessionDep) -> User:
    """Sign in. Failed attempts are audited (`auth.login_failed`, never the email typed or the
    password); too many for one email or from one address lock them for a while
    (`auth.locked`, then 429 with Retry-After), see `services/login_throttle.py`."""
    # A locked email or address is refused before the password is checked, the right one too.
    ip = _client_ip(request)
    throttle: LoginThrottle | None = getattr(request.app.state, "login_throttle", None)
    email = body.email.strip().lower()
    if throttle is not None:
        # Checked and reserved in one step, before the first await (see the throttle's notes).
        refused = throttle.begin(email, ip)
        if refused is not None:
            log_event(
                logger,
                logging.INFO,
                "auth.login_refused",
                seconds=refused.seconds,
                locked=refused.locked,
            )
            raise _too_many(refused)
    try:
        user = await session.scalar(select(User).where(User.email == email))
        if user is None:
            verify_password(body.password, _dummy_hash())
            reason = "unknown_email"
        elif not verify_password(body.password, user.password_hash):
            reason = "wrong_password"
        elif not user.is_active:
            reason = "inactive"
        else:
            reason = None
    except BaseException:
        if throttle is not None:
            throttle.release(email, ip)
        raise
    if reason is not None:
        user_id = user.id if user is not None else None
        ref = client_ref(ip)
        locks = throttle.record_failure(email, ip) if throttle is not None else []
        await audit.record(
            session,
            action="auth.login_failed",
            entity_type="user",
            entity_id=user_id,
            payload={"reason": reason, "client_ref": ref},
        )
        log_event(logger, logging.WARNING, "auth.login_failed", reason=reason, user_id=user_id)
        for lock in locks:
            await audit.record(
                session,
                action="auth.locked",
                entity_type="user",
                entity_id=user_id if lock.scope == "email" else None,
                payload={
                    "scope": lock.scope,
                    "failures": lock.failures,
                    "seconds": lock.seconds,
                    "client_ref": ref,
                },
            )
            log_event(
                logger,
                logging.WARNING,
                "auth.locked",
                scope=lock.scope,
                failures=lock.failures,
                seconds=lock.seconds,
                user_id=user_id if lock.scope == "email" else None,
            )
        await session.commit()  # before raising, so the audit rows stay
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, WRONG_LOGIN)
    assert user is not None
    if throttle is not None:
        throttle.record_success(email, ip)
    _note_signed_in(user)
    _set_session_cookie(response, user)
    await audit.record(
        session, action="auth.login", entity_type="user", entity_id=user.id, actor_user_id=user.id
    )
    await session.commit()
    return user


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(response: Response) -> None:
    response.delete_cookie(get_settings().cookie_name, path="/")


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> User:
    return user


@router.get("/session", response_model=SessionOut)
async def current_session(user: OptionalUser) -> SessionOut:
    """Who is signed in, or `user: null`. Unlike /me, signed-out is a normal 200 answer."""
    return SessionOut(user=None if user is None else UserOut.model_validate(user))


@router.get("/personas", response_model=list[UserOut])
async def personas(session: SessionDep) -> list[User]:
    """Development only: the seeded users the persona switcher can become."""
    if not get_settings().is_dev:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    rows = await session.scalars(
        select(User).where(User.is_active).order_by(User.role, User.full_name)
    )
    return list(rows)


@router.post("/dev-switch", response_model=UserOut)
async def dev_switch(body: PersonaSwitchIn, response: Response, session: SessionDep) -> User:
    """Development only: sign in as a seeded persona without a password."""
    if not get_settings().is_dev:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    user = await session.get(User, body.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such user")
    _note_signed_in(user)
    _set_session_cookie(response, user)
    await audit.record(
        session,
        action="auth.dev_switch",
        entity_type="user",
        entity_id=user.id,
        actor_user_id=user.id,
    )
    await session.commit()
    return user
