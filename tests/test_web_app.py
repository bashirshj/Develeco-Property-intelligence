from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from real_estate_crawler.db.users import DashboardUser
from real_estate_crawler.settings import Settings
from real_estate_crawler.web import app as web_app
from real_estate_crawler.web.auth import get_current_user

ORIGIN = "http://127.0.0.1:8000"


@pytest.fixture
def application(tmp_path: Path) -> FastAPI:
    return web_app.create_app(Settings(web_dist_directory=tmp_path / "missing", web_origin=ORIGIN))


@pytest.fixture
def client(application: FastAPI) -> TestClient:
    return TestClient(application, base_url=ORIGIN)


def sign_in(application: FastAPI, *, admin: bool = False) -> None:
    application.dependency_overrides[get_current_user] = lambda: DashboardUser(
        id=UUID(int=7), email="test@example.com", name="Test User", is_admin=admin, enabled=True
    )


def test_dashboard_data_and_export_require_authentication(client: TestClient) -> None:
    for route in (
        "/api/dashboard",
        "/api/export",
        "/api/crawls",
        "/api/duplicates",
        "/api/source-quality",
        "/api/listings/" + str(UUID(int=1)),
    ):
        response = client.get(route)
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"


def test_csrf_rejects_missing_or_foreign_origin(client: TestClient) -> None:
    for headers in ({}, {"origin": "https://evil.example"}):
        response = client.post(
            "/api/auth/login", headers=headers, json={"email": "a", "password": "b"}
        )
        assert response.status_code == 403


def test_secure_headers_and_host_validation(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert client.get("/api/health", headers={"host": "evil.example"}).status_code == 400


def test_non_admin_cannot_start_collection_or_create_user(
    application: FastAPI, client: TestClient
) -> None:
    sign_in(application)
    assert (
        client.post(
            "/api/crawls", headers={"origin": ORIGIN}, json={"source": "bazaraki"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/auth/users",
            headers={"origin": ORIGIN},
            json={
                "email": "other@example.com",
                "name": "Other",
                "password": "long-enough-password",
            },
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/duplicates",
            headers={"origin": ORIGIN},
            json={
                "left_id": str(UUID(int=1)),
                "right_id": str(UUID(int=2)),
                "decision": "same_property",
            },
        ).status_code
        == 403
    )


def test_dashboard_and_csv_use_the_same_filters(
    application: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(application)
    rows = [
        {
            "id": "one",
            "source": "bazaraki",
            "source_listing_id": "123",
            "title": "Home",
            "district": "Limassol",
            "area": "Ekali",
            "asset_type": "apartment",
            "status": "for_sale",
            "condition": "Resale",
            "currency": "EUR",
            "bedrooms": 2,
            "price": 200000,
            "size_sqm": 100,
            "price_per_sqm": 2000,
            "location": "Limassol — Ekali",
            "area_basis": "advertised property",
            "observed_at": datetime.now(UTC).isoformat(),
            "url": "https://example.com/property",
        }
    ]

    async def fake_dataset(request: Request) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return rows, rows

    monkeypatch.setattr(web_app, "dataset", fake_dataset)
    response = client.get("/api/dashboard?asset_type=apartment")
    assert response.status_code == 200
    assert response.json()["summary"]["median_price_per_sqm"] == 2000
    assert response.json()["summary"]["history_dates"] == 1
    exported = client.get("/api/export?district=Paphos")
    assert exported.status_code == 200
    assert "text/csv" in exported.headers["content-type"]
    assert len(exported.text.splitlines()) == 1
    assert "attachment" in exported.headers["content-disposition"]


def test_invalid_filters_and_passwords_do_not_echo_input(
    application: FastAPI, client: TestClient
) -> None:
    sign_in(application, admin=True)
    assert client.get("/api/dashboard?min_price=100&max_price=1").status_code == 422
    response = client.post(
        "/api/auth/users",
        headers={"origin": ORIGIN},
        json={"email": "other@example.com", "name": "Other", "password": "secret"},
    )
    assert response.status_code == 422
    assert "secret" not in response.text
    assert all("input" not in error for error in response.json()["detail"])
    duplicate = client.post(
        "/api/duplicates",
        headers={"origin": ORIGIN},
        json={"left_id": "one", "right_id": "two", "decision": "merge"},
    )
    assert duplicate.status_code == 422
    assert "merge" not in duplicate.text
    assert (
        client.post(
            "/api/duplicates",
            json={
                "left_id": str(UUID(int=1)),
                "right_id": str(UUID(int=2)),
                "decision": "same_property",
            },
        ).status_code
        == 403
    )


def test_production_requires_https() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        web_app.create_app(Settings(environment="production", web_origin=ORIGIN))
