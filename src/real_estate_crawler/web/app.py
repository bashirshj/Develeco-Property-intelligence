import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from real_estate_crawler.config import load_source_configs
from real_estate_crawler.crawling.freshness import inactive_listing
from real_estate_crawler.db import create_engine, create_session_factory
from real_estate_crawler.db.models import (
    DuplicateDecision,
    ListingObservation,
    ListingRecord,
)
from real_estate_crawler.parsing.models import NormalizedListing
from real_estate_crawler.settings import Settings
from real_estate_crawler.web.analytics import (
    Filters,
    dashboard_data,
    export_csv,
    listing_view,
    view_from_metrics,
)
from real_estate_crawler.web.auth import get_current_user, require_admin, router
from real_estate_crawler.web.duplicates import (
    candidates,
    group_map,
    match_features,
    member,
    save_decision,
)
from real_estate_crawler.web.jobs import CrawlManager
from real_estate_crawler.web.quality import source_quality

logger = logging.getLogger(__name__)


class CrawlRequest(BaseModel):
    source: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


class DuplicateRequest(BaseModel):
    left_id: UUID
    right_id: UUID
    decision: Literal["same_property", "different_property", "unreviewed"]


def record_data(record: ListingRecord) -> dict[str, Any]:
    return {key: getattr(record, key) for key in NormalizedListing.model_fields}


async def dataset(request: Request) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    active = (ListingRecord.status == "for_sale", ~inactive_listing())
    async with request.app.state.sessions() as session:
        records = (
            await session.execute(
                select(ListingRecord.id, ListingRecord.metrics, ListingRecord.last_seen_at).where(
                    *active, ListingRecord.metrics.is_not(None)
                )
            )
        ).all()
        unindexed_records = (
            await session.scalars(
                select(ListingRecord).where(*active, ListingRecord.metrics.is_(None))
            )
        ).all()
        observations = (
            await session.execute(
                select(
                    ListingObservation.listing_id,
                    ListingObservation.metrics,
                    ListingObservation.observed_at,
                ).where(ListingObservation.metrics.is_not(None))
            )
        ).all()
        unindexed_observations = (
            await session.scalars(
                select(ListingObservation).where(ListingObservation.metrics.is_(None))
            )
        ).all()
        decisions = (await session.scalars(select(DuplicateDecision))).all()
    groups = group_map(decisions)
    latest: dict[UUID, datetime] = {}
    historical = []
    for listing_id, metrics, observed_at in observations:
        view = view_from_metrics(metrics, listing_id=str(listing_id), observed_at=observed_at)
        view["group_id"] = groups.get(view["id"], view["id"])
        historical.append(view)
        previous = latest.get(listing_id)
        if previous is None or observed_at > previous:
            latest[listing_id] = observed_at
    for observation in unindexed_observations:
        view = listing_view(
            observation.snapshot,
            listing_id=str(observation.listing_id),
            observed_at=observation.observed_at,
        )
        view["group_id"] = groups.get(view["id"], view["id"])
        historical.append(view)
        previous = latest.get(observation.listing_id)
        if previous is None or observation.observed_at > previous:
            latest[observation.listing_id] = observation.observed_at
    current = []
    for listing_id, metrics, last_seen_at in records:
        view = view_from_metrics(
            metrics, listing_id=str(listing_id), observed_at=latest.get(listing_id, last_seen_at)
        )
        view["group_id"] = groups.get(view["id"], view["id"])
        current.append(view)
    for record in unindexed_records:
        view = listing_view(
            record_data(record),
            listing_id=str(record.id),
            observed_at=latest.get(record.id, record.last_seen_at),
        )
        view["group_id"] = groups.get(view["id"], view["id"])
        current.append(view)
    return current, historical


async def candidate_dataset(request: Request) -> tuple[list[dict[str, Any]], list[Any]]:
    async with request.app.state.sessions() as session:
        records = (
            await session.scalars(
                select(ListingRecord).where(ListingRecord.status == "for_sale", ~inactive_listing())
            )
        ).all()
        observations = (await session.scalars(select(ListingObservation))).all()
        decisions = (await session.scalars(select(DuplicateDecision))).all()
    groups = group_map(decisions)
    latest: dict[UUID, datetime] = {}
    for observation in observations:
        previous = latest.get(observation.listing_id)
        if previous is None or observation.observed_at > previous:
            latest[observation.listing_id] = observation.observed_at
    rows = []
    for record in records:
        data = record_data(record)
        view = listing_view(
            data,
            listing_id=str(record.id),
            observed_at=latest.get(record.id, record.last_seen_at),
        )
        view["group_id"] = groups.get(view["id"], view["id"])
        view["_match"] = match_features(data)
        rows.append(view)
    return rows, list(decisions)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    if settings.environment == "production" and not settings.web_origin.startswith("https://"):
        raise ValueError("production web_origin requires HTTPS")

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings)
        application.state.settings = settings
        application.state.sessions = create_session_factory(engine)
        application.state.redis = Redis.from_url(settings.redis_url, decode_responses=True)
        manager = CrawlManager(settings, engine, application.state.sessions)
        application.state.crawls = manager
        scheduler = (
            asyncio.create_task(manager.schedule()) if settings.web_schedule_enabled else None
        )
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.cancel()
                with suppress(asyncio.CancelledError):
                    await scheduler
            await manager.close()
            await application.state.redis.aclose()
            await engine.dispose()

    application = FastAPI(
        title="Cyprus Property Intelligence",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    application.add_middleware(
        TrustedHostMiddleware, allowed_hosts=[urlsplit(settings.web_origin).hostname or "localhost"]
    )

    @application.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.headers.get("origin") != settings.web_origin:
                return JSONResponse({"detail": "Request origin is not allowed"}, status_code=403)
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if settings.environment == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @application.exception_handler(SQLAlchemyError)
    async def database_failure(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        logger.error("Database request failed", exc_info=exc)
        return JSONResponse({"detail": "Database unavailable. Please try again."}, status_code=503)

    @application.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {
                "detail": [
                    {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
                    for error in exc.errors()
                ]
            },
            status_code=422,
        )

    application.include_router(router, prefix="/api")

    @application.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/api/dashboard", dependencies=[Depends(get_current_user)])
    async def dashboard(request: Request, filters: Annotated[Filters, Query()]) -> dict[str, Any]:
        current, history = await dataset(request)
        return dashboard_data(current, history, filters)

    @application.get("/api/export", dependencies=[Depends(get_current_user)])
    async def export(request: Request, filters: Annotated[Filters, Query()]) -> Response:
        current, _ = await dataset(request)
        return Response(
            export_csv(current, filters),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="cyprus-property-listings.csv"'},
        )

    @application.get("/api/duplicates", dependencies=[Depends(get_current_user)])
    async def duplicate_review(request: Request) -> dict[str, Any]:
        rows, decisions = await candidate_dataset(request)
        return candidates(rows, decisions)

    @application.post("/api/duplicates")
    async def review_duplicate(
        body: DuplicateRequest,
        request: Request,
        admin: Annotated[Any, Depends(require_admin)],
    ) -> dict[str, str]:
        try:
            await save_decision(
                request.app.state.sessions,
                body.left_id,
                body.right_id,
                body.decision,
                admin.id,
            )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "saved"}

    @application.get("/api/source-quality", dependencies=[Depends(get_current_user)])
    async def quality(request: Request) -> dict[str, Any]:
        return await source_quality(
            request.app.state.sessions, load_source_configs(settings.source_directory)
        )

    @application.get("/api/listings/{listing_id}", dependencies=[Depends(get_current_user)])
    async def listing_detail(request: Request, listing_id: UUID) -> dict[str, Any]:
        async with request.app.state.sessions() as session:
            record = await session.get(ListingRecord, listing_id)
            if record is None:
                raise HTTPException(404, "Listing not found")
            inactive = await session.scalar(
                select(inactive_listing())
                .select_from(ListingRecord)
                .where(ListingRecord.id == listing_id)
            )
            observations = (
                await session.scalars(
                    select(ListingObservation)
                    .where(ListingObservation.listing_id == listing_id)
                    .order_by(ListingObservation.observed_at)
                )
            ).all()
            decisions = (await session.scalars(select(DuplicateDecision))).all()
            mapping = group_map(decisions)
            group_id = mapping.get(str(listing_id), str(listing_id))
            member_ids = {UUID(key) for key, root in mapping.items() if root == group_id} | {
                listing_id
            }
            members = (
                await session.scalars(select(ListingRecord).where(ListingRecord.id.in_(member_ids)))
            ).all()
            latest = dict(
                (
                    await session.execute(
                        select(
                            ListingObservation.listing_id,
                            func.max(ListingObservation.observed_at),
                        )
                        .where(ListingObservation.listing_id.in_(member_ids))
                        .group_by(ListingObservation.listing_id)
                    )
                ).all()
            )
        ads = sorted(
            (
                listing_view(
                    record_data(item),
                    listing_id=str(item.id),
                    observed_at=latest.get(item.id, item.last_seen_at),
                )
                for item in members
            ),
            key=lambda ad: (ad["observed_at"], ad["id"]),
        )
        listing = next(ad for ad in ads if ad["id"] == str(record.id))
        return {
            "availability": "inactive" if inactive else "observed",
            "listing": {
                **listing,
                "group_id": group_id,
                "duplicate_count": len(ads),
                "agency_listings": [member(ad) for ad in ads],
            },
            "observations": [
                listing_view(o.snapshot, listing_id=str(o.listing_id), observed_at=o.observed_at)
                for o in observations
            ],
        }

    @application.get("/api/crawls", dependencies=[Depends(get_current_user)])
    async def crawl_status(request: Request) -> dict[str, Any]:
        manager: CrawlManager = request.app.state.crawls
        return await manager.status()

    @application.post("/api/crawls", status_code=202, dependencies=[Depends(require_admin)])
    async def start_crawl(request: Request, body: CrawlRequest) -> dict[str, str]:
        manager: CrawlManager = request.app.state.crawls
        try:
            started = await manager.submit(body.source)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        if not started:
            raise HTTPException(409, "This source is already being collected")
        return {"status": "accepted", "source": body.source}

    if settings.web_dist_directory.is_dir():
        application.mount(
            "/", StaticFiles(directory=settings.web_dist_directory, html=True), name="website"
        )
    return application
