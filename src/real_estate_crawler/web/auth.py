import asyncio
import hashlib
import re
import secrets
from typing import Annotated, Protocol, cast
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.db.users import DashboardUser

router = APIRouter(prefix="/auth")

SESSION_COOKIE = "cyprus_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
LOGIN_LIMIT = 10
LOGIN_WINDOW_SECONDS = 10 * 60
_PASSWORD_HASHER = PasswordHasher()
# Precomputed hash of a discarded random secret; never associated with an account.
_DUMMY_PASSWORD_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$9iXROW8XZW1XLbQO7a0L6Q$"
    "mjB+j97mfC9WybXdilm73BiYIAv+mBN8jyRAGFC5W94"
)
_LOGIN_THROTTLE_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
local ttl = redis.call('TTL', KEYS[1])
if count == 1 or ttl < 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {count, ttl}
"""


class _WebSettings(Protocol):
    environment: str
    web_origin: str


class DuplicateUserError(ValueError):
    """The normalized email already belongs to a dashboard user."""


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    name: str
    is_admin: bool


class LoginBody(BaseModel):
    email: str = Field(max_length=320)
    password: SecretStr = Field(max_length=128)


class CreateUserBody(BaseModel):
    email: str
    name: str
    password: SecretStr = Field(min_length=12, max_length=128)
    is_admin: bool = False

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        return _normalize_email(value)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        name = value.strip()
        if not 1 <= len(name) <= 120:
            raise ValueError("Name must contain 1 to 120 characters")
        return name


def _normalize_email(value: str) -> str:
    email = value.strip().lower()
    # Intentionally basic validation, without an email-validator dependency.
    if len(email) > 320 or re.fullmatch(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+", email) is None:
        raise ValueError("Invalid email address")
    return email


def _sessions(request: Request) -> async_sessionmaker[AsyncSession]:
    return cast(async_sessionmaker[AsyncSession], request.app.state.sessions)


def _redis(request: Request) -> Redis:
    return cast(Redis, request.app.state.redis)


def _secure_cookie(request: Request) -> bool:
    return cast(_WebSettings, request.app.state.settings).environment == "production"


def _session_key(token: str) -> str:
    return "dashboard:session:" + hashlib.sha256(token.encode()).hexdigest()


def _unavailable() -> HTTPException:
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Authentication service unavailable")


async def create_user(
    sessions: async_sessionmaker[AsyncSession],
    *,
    email: str,
    name: str,
    password: str,
    is_admin: bool = False,
) -> DashboardUser:
    """Create an account; validation raises ValueError, duplicates DuplicateUserError."""
    body = CreateUserBody(email=email, name=name, password=SecretStr(password), is_admin=is_admin)
    password_hash = await asyncio.to_thread(_PASSWORD_HASHER.hash, body.password.get_secret_value())
    user = DashboardUser(
        email=body.email,
        name=body.name,
        password_hash=password_hash,
        is_admin=body.is_admin,
        enabled=True,
    )
    async with sessions() as session:
        session.add(user)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            existing = await session.scalar(
                select(DashboardUser).where(DashboardUser.email == body.email)
            )
            if existing is not None:
                raise DuplicateUserError("A user with this email already exists") from exc
            raise
        # Also supports factories with expire_on_commit=True; return a loaded, detached user.
        await session.refresh(user)
    return user


async def _throttle_login(request: Request) -> None:
    # Trust only the ASGI client address, not arbitrary X-Forwarded-For headers.
    address = request.client.host if request.client is not None else "unknown"
    key = "dashboard:login:" + hashlib.sha256(address.encode()).hexdigest()
    try:
        result = cast(
            list[int],
            await _redis(request).eval(_LOGIN_THROTTLE_SCRIPT, 1, key, LOGIN_WINDOW_SECONDS),
        )
    except RedisError as exc:
        raise _unavailable() from exc
    count, ttl = result
    if count > LOGIN_LIMIT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many login attempts",
            headers={"Retry-After": str(max(1, ttl))},
        )


async def _verify_password(password_hash: str, password: str) -> bool:
    try:
        return await asyncio.to_thread(_PASSWORD_HASHER.verify, password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


async def get_current_user(request: Request) -> DashboardUser:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    try:
        stored_id = await _redis(request).get(_session_key(token))
    except RedisError as exc:
        raise _unavailable() from exc
    try:
        if isinstance(stored_id, bytes):
            stored_id = stored_id.decode("ascii")
        user_id = UUID(stored_id) if isinstance(stored_id, str) else None
    except (ValueError, UnicodeError):
        user_id = None
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    async with _sessions(request)() as session:
        user = await session.get(DashboardUser, user_id)
    if user is None or not user.enabled:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    return user


async def require_admin(
    user: Annotated[DashboardUser, Depends(get_current_user)],
) -> DashboardUser:
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Administrator access required")
    return user


@router.post("/login", response_model=UserResponse)
async def login(body: LoginBody, request: Request, response: Response) -> DashboardUser:
    await _throttle_login(request)
    async with _sessions(request)() as session:
        user = await session.scalar(
            select(DashboardUser).where(DashboardUser.email == body.email.strip().lower())
        )
    password_hash = user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    verified = await _verify_password(password_hash, body.password.get_secret_value())
    if not verified or user is None or not user.enabled:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")

    token = secrets.token_urlsafe(32)
    old_token = request.cookies.get(SESSION_COOKIE)
    try:
        async with _redis(request).pipeline(transaction=True) as pipeline:
            if old_token:
                pipeline.delete(_session_key(old_token))
            pipeline.set(_session_key(token), str(user.id), ex=SESSION_TTL_SECONDS)
            await pipeline.execute()
    except RedisError as exc:
        raise _unavailable() from exc
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL_SECONDS,
        path="/",
        secure=_secure_cookie(request),
        httponly=True,
        samesite="strict",
    )
    response.headers["Cache-Control"] = "no-store"
    return user


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request) -> Response:
    # Idempotent, including when the account is disabled or the session has expired.
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        try:
            await _redis(request).delete(_session_key(token))
        except RedisError as exc:
            raise _unavailable() from exc
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(
        SESSION_COOKIE, path="/", secure=_secure_cookie(request), httponly=True, samesite="strict"
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/me", response_model=UserResponse)
async def me(
    response: Response, user: Annotated[DashboardUser, Depends(get_current_user)]
) -> DashboardUser:
    response.headers["Cache-Control"] = "no-store"
    return user


@router.post("/users", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def add_user(
    body: CreateUserBody,
    request: Request,
    response: Response,
    admin: Annotated[DashboardUser, Depends(require_admin)],
) -> DashboardUser:
    try:
        user = await create_user(
            _sessions(request),
            email=body.email,
            name=body.name,
            password=body.password.get_secret_value(),
            is_admin=body.is_admin,
        )
    except DuplicateUserError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return user
