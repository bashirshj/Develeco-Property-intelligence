import asyncio
import hashlib
import io
import runpy
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from argon2 import PasswordHasher
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio.client import Pipeline
from redis.exceptions import RedisError
from sqlalchemy import DateTime, Select, String, Table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.db.users import DashboardUser
from real_estate_crawler.web import auth

PASSWORD = "a-long-test-password"


class FakeSession:
    def __init__(self, store: "FakeSessions") -> None:
        self.store = store
        self.pending: DashboardUser | None = None

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        pass

    async def scalar(self, statement: Select[tuple[DashboardUser]]) -> DashboardUser | None:
        email = statement.compile().params["email_1"]
        return next((user for user in self.store.users.values() if user.email == email), None)

    async def get(self, model: type[DashboardUser], user_id: UUID) -> DashboardUser | None:
        assert model is DashboardUser
        self.store.reads += 1
        return self.store.users.get(user_id)

    def add(self, user: DashboardUser) -> None:
        self.pending = user

    async def commit(self) -> None:
        user = self.pending
        assert user is not None
        if self.store.commit_error is not None:
            raise self.store.commit_error
        if any(existing.email == user.email for existing in self.store.users.values()):
            raise IntegrityError(None, None, Exception("duplicate email"))
        user.id = uuid4()
        user.created_at = datetime.now(UTC)
        self.store.users[user.id] = user
        self.store.commits += 1

    async def refresh(self, user: DashboardUser) -> None:
        assert user.id in self.store.users
        self.store.refreshes += 1

    async def rollback(self) -> None:
        self.pending = None
        self.store.rollbacks += 1


class FakeSessions:
    def __init__(self) -> None:
        self.users: dict[UUID, DashboardUser] = {}
        self.reads = 0
        self.commits = 0
        self.refreshes = 0
        self.rollbacks = 0
        self.commit_error: IntegrityError | None = None

    def __call__(self) -> FakeSession:
        return FakeSession(self)

    @property
    def factory(self) -> async_sessionmaker[AsyncSession]:
        return cast(async_sessionmaker[AsyncSession], self)


@dataclass
class AuthApp:
    app: FastAPI
    client: AsyncClient
    redis: FakeRedis
    sessions: FakeSessions
    user: DashboardUser

    async def login(self) -> None:
        response = await self.client.post(
            "/auth/login", json={"email": self.user.email, "password": PASSWORD}
        )
        assert response.status_code == 200


@pytest.fixture(scope="module")
async def password_hash() -> str:
    return await asyncio.to_thread(PasswordHasher().hash, PASSWORD)


@pytest.fixture
async def auth_app(redis_client: FakeRedis, password_hash: str) -> AsyncIterator[AuthApp]:
    sessions = FakeSessions()
    user = DashboardUser(
        id=uuid4(),
        email="member@example.com",
        name="Team Member",
        password_hash=password_hash,
        enabled=True,
        is_admin=False,
        created_at=datetime.now(UTC),
    )
    sessions.users[user.id] = user
    app = FastAPI()
    app.state.sessions = sessions.factory
    app.state.redis = redis_client
    app.state.settings = SimpleNamespace(environment="development", web_origin="http://test")
    app.include_router(auth.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield AuthApp(app, client, redis_client, sessions, user)


def session_key(token: str) -> str:
    return "dashboard:session:" + hashlib.sha256(token.encode()).hexdigest()


def new_user_body(**changes: object) -> dict[str, object]:
    return {"email": "new@example.com", "name": "New Member", "password": PASSWORD, **changes}


async def test_unauthenticated_requests_and_no_public_signup(auth_app: AuthApp) -> None:
    assert (await auth_app.client.get("/auth/me")).status_code == 401
    response = await auth_app.client.post("/auth/users", json=new_user_body())
    assert response.status_code == 401
    assert (await auth_app.client.post("/auth/signup", json=new_user_body())).status_code == 404
    auth_app.client.cookies.set(auth.SESSION_COOKIE, "unknown-session")
    assert (await auth_app.client.get("/auth/me")).status_code == 401


@pytest.mark.parametrize("environment", ["development", "production"])
async def test_login_cookie_flags_and_hashed_redis_storage(
    auth_app: AuthApp, environment: str
) -> None:
    auth_app.app.state.settings.environment = environment
    if environment == "production":
        auth_app.client.base_url = "https://test"
    response = await auth_app.client.post(
        "/auth/login", json={"email": " MEMBER@EXAMPLE.COM ", "password": PASSWORD}
    )
    assert response.status_code == 200
    assert response.json() == {
        "id": str(auth_app.user.id),
        "email": "member@example.com",
        "name": "Team Member",
        "is_admin": False,
    }
    cookie = SimpleCookie()
    cookie.load(response.headers["set-cookie"])
    morsel = cookie[auth.SESSION_COOKIE]
    assert morsel["httponly"]
    assert morsel["samesite"] == "strict"
    assert bool(morsel["secure"]) is (environment == "production")
    assert morsel["path"] == "/"
    assert morsel["max-age"] == "43200"
    assert len(morsel.value) == 43
    key = session_key(morsel.value)
    assert await auth_app.redis.get(key) == str(auth_app.user.id)
    assert 43190 <= await auth_app.redis.ttl(key) <= 43200
    assert morsel.value not in key
    assert response.headers["cache-control"] == "no-store"
    me = await auth_app.client.get("/auth/me")
    assert me.status_code == 200
    assert me.json() == response.json()
    assert me.headers["cache-control"] == "no-store"


async def test_login_rotates_and_revokes_previous_token(auth_app: AuthApp) -> None:
    await auth_app.login()
    old_token = auth_app.client.cookies[auth.SESSION_COOKIE]
    await auth_app.login()
    new_token = auth_app.client.cookies[auth.SESSION_COOKIE]
    assert new_token != old_token
    assert await auth_app.redis.get(session_key(old_token)) is None
    assert await auth_app.redis.get(session_key(new_token)) == str(auth_app.user.id)
    response = await auth_app.client.get(
        "/auth/me", headers={"cookie": f"{auth.SESSION_COOKIE}={old_token}"}
    )
    assert response.status_code == 401


@pytest.mark.parametrize("environment", ["development", "production"])
async def test_logout_revokes_session_and_clears_cookie(
    auth_app: AuthApp, environment: str
) -> None:
    auth_app.app.state.settings.environment = environment
    auth_app.client.base_url = "https://test" if environment == "production" else "http://test"
    await auth_app.login()
    token = auth_app.client.cookies[auth.SESSION_COOKIE]
    response = await auth_app.client.post("/auth/logout")
    assert response.status_code == 204
    assert response.content == b""
    assert await auth_app.redis.get(session_key(token)) is None
    assert auth.SESSION_COOKIE not in auth_app.client.cookies
    cookie = SimpleCookie()
    cookie.load(response.headers["set-cookie"])
    assert cookie[auth.SESSION_COOKIE]["max-age"] == "0"
    assert bool(cookie[auth.SESSION_COOKIE]["secure"]) is (environment == "production")
    assert cookie[auth.SESSION_COOKIE]["httponly"]
    assert cookie[auth.SESSION_COOKIE]["samesite"] == "strict"
    assert (await auth_app.client.get("/auth/me")).status_code == 401
    assert (await auth_app.client.post("/auth/logout")).status_code == 204


async def test_bad_password_unknown_and_disabled_accounts_have_identical_errors(
    auth_app: AuthApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashes: list[str] = []
    original = auth._verify_password

    async def verify(password_hash: str, password: str) -> bool:
        hashes.append(password_hash)
        return await original(password_hash, password)

    monkeypatch.setattr(auth, "_verify_password", verify)
    responses = []
    for email, password in [
        (auth_app.user.email, "wrong"),
        ("nobody@example.com", PASSWORD),
        ("not-an-email", PASSWORD),
    ]:
        responses.append(
            await auth_app.client.post("/auth/login", json={"email": email, "password": password})
        )
    auth_app.user.enabled = False
    responses.append(
        await auth_app.client.post(
            "/auth/login", json={"email": auth_app.user.email, "password": PASSWORD}
        )
    )
    assert all(response.status_code == 401 for response in responses)
    assert all(response.json() == {"detail": "Invalid email or password"} for response in responses)
    assert all("set-cookie" not in response.headers for response in responses)
    assert hashes == [
        auth_app.user.password_hash,
        auth._DUMMY_PASSWORD_HASH,
        auth._DUMMY_PASSWORD_HASH,
        auth_app.user.password_hash,
    ]
    assert await auth_app.redis.keys("dashboard:session:*") == []


async def test_invalid_stored_password_hash_is_generic_401(auth_app: AuthApp) -> None:
    auth_app.user.password_hash = "corrupt"
    response = await auth_app.client.post(
        "/auth/login", json={"email": auth_app.user.email, "password": PASSWORD}
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid email or password"}


async def test_admin_checks_use_current_database_flags(auth_app: AuthApp) -> None:
    await auth_app.login()
    assert (await auth_app.client.post("/auth/users", json=new_user_body())).status_code == 403
    auth_app.user.is_admin = True
    response = await auth_app.client.post("/auth/users", json=new_user_body())
    assert response.status_code == 201
    assert response.json()["is_admin"] is False
    assert "password_hash" not in response.json()
    assert auth_app.sessions.commits == auth_app.sessions.refreshes == 1
    auth_app.user.is_admin = False
    assert (await auth_app.client.post("/auth/users", json=new_user_body())).status_code == 403
    auth_app.user.enabled = False
    assert (await auth_app.client.get("/auth/me")).status_code == 401
    assert (await auth_app.client.post("/auth/users", json=new_user_body())).status_code == 401
    assert auth_app.sessions.reads == 5
    # Disabled users can still revoke their own outstanding session.
    assert (await auth_app.client.post("/auth/logout")).status_code == 204


async def test_deleted_and_expired_sessions_are_unauthorized(auth_app: AuthApp) -> None:
    await auth_app.login()
    del auth_app.sessions.users[auth_app.user.id]
    assert (await auth_app.client.get("/auth/me")).status_code == 401
    auth_app.sessions.users[auth_app.user.id] = auth_app.user
    key = session_key(auth_app.client.cookies[auth.SESSION_COOKIE])
    await auth_app.redis.expire(key, 0)
    assert (await auth_app.client.get("/auth/me")).status_code == 401


@pytest.mark.parametrize("stored_id", ["garbage", b"\xff", b""])
async def test_corrupt_session_data_is_unauthorized(
    auth_app: AuthApp, stored_id: str | bytes
) -> None:
    async with FakeRedis(decode_responses=False) as redis:
        auth_app.app.state.redis = redis
        token = secrets.token_urlsafe(32)
        auth_app.client.cookies.set(auth.SESSION_COOKIE, token)
        await redis.set(session_key(token), stored_id)
        assert (await auth_app.client.get("/auth/me")).status_code == 401


async def test_byte_redis_responses_are_supported(auth_app: AuthApp) -> None:
    async with FakeRedis(decode_responses=False) as redis:
        auth_app.app.state.redis = redis
        await auth_app.login()
        assert (await auth_app.client.get("/auth/me")).status_code == 200


async def test_login_limit_is_atomic_per_ip_and_has_retry_after(
    auth_app: AuthApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    verify = AsyncMock(return_value=False)
    monkeypatch.setattr(auth, "_verify_password", verify)
    for attempt in range(10):
        response = await auth_app.client.post(
            "/auth/login",
            json={"email": f"unknown{attempt}@example.com", "password": "wrong"},
            headers={"X-Forwarded-For": f"192.0.2.{attempt}"},
        )
        assert response.status_code == 401
    response = await auth_app.client.post(
        "/auth/login", json={"email": auth_app.user.email, "password": PASSWORD}
    )
    assert response.status_code == 429
    assert 1 <= int(response.headers["retry-after"]) <= 600
    assert verify.await_count == 10
    keys = await auth_app.redis.keys("dashboard:login:*")
    assert len(keys) == 1
    assert keys[0] == "dashboard:login:" + hashlib.sha256(b"127.0.0.1").hexdigest()
    assert 590 <= await auth_app.redis.ttl(keys[0]) <= 600
    # A distinct socket IP has its own allowance, regardless of the email used.
    async with AsyncClient(
        transport=ASGITransport(app=auth_app.app, client=("192.0.2.20", 12345)),
        base_url="http://test",
    ) as client:
        assert (
            await client.post(
                "/auth/login", json={"email": auth_app.user.email, "password": PASSWORD}
            )
        ).status_code == 401
    await auth_app.redis.expire(keys[0], 0)
    assert (
        await auth_app.client.post(
            "/auth/login", json={"email": auth_app.user.email, "password": PASSWORD}
        )
    ).status_code == 401


async def test_concurrent_throttle_requests_do_not_bypass_limit(
    auth_app: AuthApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth, "_verify_password", AsyncMock(return_value=False))
    responses = await asyncio.gather(
        *(
            auth_app.client.post(
                "/auth/login", json={"email": "nobody@example.com", "password": "wrong"}
            )
            for _ in range(20)
        )
    )
    assert sum(response.status_code == 401 for response in responses) == 10
    assert sum(response.status_code == 429 for response in responses) == 10


@pytest.mark.parametrize("operation", ["throttle", "read", "write", "logout"])
async def test_redis_errors_fail_closed(
    auth_app: AuthApp, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    await auth_app.login()
    endpoint = "/auth/login"
    if operation == "throttle":
        monkeypatch.setattr(auth_app.redis, "eval", AsyncMock(side_effect=RedisError("offline")))
    elif operation == "read":
        monkeypatch.setattr(auth_app.redis, "get", AsyncMock(side_effect=RedisError("offline")))
        endpoint = "/auth/me"
    elif operation == "write":
        monkeypatch.setattr(Pipeline, "execute", AsyncMock(side_effect=RedisError("offline")))
    else:
        monkeypatch.setattr(auth_app.redis, "delete", AsyncMock(side_effect=RedisError("offline")))
        endpoint = "/auth/logout"
    if endpoint == "/auth/me":
        response = await auth_app.client.get(endpoint)
    else:
        response = await auth_app.client.post(
            endpoint, json={"email": auth_app.user.email, "password": PASSWORD}
        )
    assert response.status_code == 503
    assert response.json() == {"detail": "Authentication service unavailable"}
    assert "set-cookie" not in response.headers


async def test_admin_can_create_admin_and_duplicate_normalized_email_is_409(
    auth_app: AuthApp,
) -> None:
    auth_app.user.is_admin = True
    await auth_app.login()
    response = await auth_app.client.post(
        "/auth/users",
        json=new_user_body(email=" NEW@EXAMPLE.COM ", name=" New Admin ", is_admin=True),
    )
    assert response.status_code == 201
    assert response.json()["email"] == "new@example.com"
    assert response.json()["name"] == "New Admin"
    assert response.json()["is_admin"] is True
    duplicate = await auth_app.client.post("/auth/users", json=new_user_body())
    assert duplicate.status_code == 409
    assert auth_app.sessions.rollbacks == 1
    assert len(auth_app.sessions.users) == 2


@pytest.mark.parametrize("password", ["x" * 12, "x" * 128])
async def test_create_user_helper_normalizes_and_hashes_password(password: str) -> None:
    sessions = FakeSessions()
    user = await auth.create_user(
        sessions.factory, email=" OWNER@EXAMPLE.COM ", name=" Owner ", password=password
    )
    assert user.email == "owner@example.com"
    assert user.name == "Owner"
    assert user.enabled
    assert not user.is_admin
    assert user.password_hash.startswith("$argon2id$")
    assert password != user.password_hash
    assert await asyncio.to_thread(PasswordHasher().verify, user.password_hash, password)
    assert isinstance(user.id, UUID)
    assert sessions.commits == sessions.refreshes == 1
    with pytest.raises(auth.DuplicateUserError):
        await auth.create_user(
            sessions.factory, email="OWNER@example.com", name="Owner", password=password
        )
    assert sessions.rollbacks == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"password": "x" * 11},
        {"password": "x" * 129},
        {"email": "missing-domain"},
        {"email": "a@@example.com"},
        {"email": "a b@example.com"},
        {"email": "a@example"},
        {"email": "a@.example.com"},
        {"email": "x" * 309 + "@example.com"},
        {"name": " "},
        {"name": "x" * 121},
    ],
)
async def test_creation_validation_applies_to_endpoint_and_helper(
    auth_app: AuthApp, changes: dict[str, str]
) -> None:
    auth_app.user.is_admin = True
    await auth_app.login()
    response = await auth_app.client.post("/auth/users", json=new_user_body(**changes))
    assert response.status_code == 422
    with pytest.raises(ValueError):
        await auth.create_user(
            auth_app.sessions.factory,
            email=changes.get("email", "new@example.com"),
            name=changes.get("name", "New Member"),
            password=changes.get("password", PASSWORD),
        )
    assert auth_app.sessions.commits == 0


async def test_non_duplicate_integrity_errors_are_not_misreported() -> None:
    sessions = FakeSessions()
    sessions.commit_error = IntegrityError(None, None, Exception("other constraint"))
    with pytest.raises(IntegrityError):
        await auth.create_user(
            sessions.factory, email="new@example.com", name="New Member", password=PASSWORD
        )
    assert sessions.rollbacks == 1


def test_model_and_migration_follow_schema_conventions() -> None:
    user = DashboardUser(email=" MIXED@EXAMPLE.COM ")
    assert user.email == "mixed@example.com"
    user.email = " SECOND@EXAMPLE.COM "
    assert user.email == "second@example.com"
    table = cast(Table, DashboardUser.__table__)
    assert table.primary_key.name == "pk_dashboard_users"
    index = next(iter(table.indexes))
    assert index.name == "ix_dashboard_users_email"
    assert index.unique
    assert cast(String, table.c.email.type).length == 320
    assert cast(String, table.c.name.type).length == 120
    assert cast(String, table.c.password_hash.type).length == 512
    assert cast(DateTime, table.c.created_at.type).timezone
    assert all(not column.nullable for column in table.columns)
    migration_path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261029_0005_create_dashboard_users.py"
    )
    migration = runpy.run_path(str(migration_path))
    assert migration["down_revision"] == "20261029_0004"
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        cast(Callable[[], None], migration["upgrade"])()
        cast(Callable[[], None], migration["downgrade"])()
    sql = output.getvalue()
    assert "CONSTRAINT pk_dashboard_users PRIMARY KEY (id)" in sql
    assert "CREATE UNIQUE INDEX ix_dashboard_users_email ON dashboard_users (email)" in sql
    assert "TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in sql
    assert "DROP INDEX ix_dashboard_users_email" in sql
    assert "DROP TABLE dashboard_users" in sql
