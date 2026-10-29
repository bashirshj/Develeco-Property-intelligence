from dataclasses import asdict, replace
from typing import Literal, Protocol

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.db.models import ParseObservation
from real_estate_crawler.fetching import FetchMetadata, FetchResult
from real_estate_crawler.parsing.models import (
    AreaUnit,
    ParseIssue,
    ParseResult,
    ParserInput,
    PropertyType,
)
from real_estate_crawler.parsing.registry import ParserPipeline
from real_estate_crawler.web.analytics import listing_view

ParseOutcome = Literal["accepted", "rejected", "excluded", "error"]
QUALITY_FIELDS = ("price", "area", "bedrooms", "bathrooms", "location", "coordinates", "identity")


class ParseQualityStore(Protocol):
    async def save(
        self, metadata: FetchMetadata, result: ParseResult, *, outcome: ParseOutcome
    ) -> None: ...


def field_presence(result: ParseResult, metadata: FetchMetadata) -> dict[str, bool | None]:
    listing = result.listing
    if listing is None:
        # There is no evidence to assess field applicability or presence.
        return dict.fromkeys(QUALITY_FIELDS)
    view = listing_view(
        listing.model_dump(mode="python"),
        listing_id=listing.source_listing_id,
        observed_at=metadata.fetched_at,
    )
    land = listing.property_type == PropertyType.LAND
    unknown = listing.property_type == PropertyType.UNKNOWN
    area = (
        view["plot_sqm"] is not None and view["plot_sqm"] > 0
        if land
        else listing.living_area is not None
        and listing.living_area > 0
        and listing.living_area_unit in {AreaUnit.SQUARE_METERS, AreaUnit.SQUARE_FEET}
    )
    return {
        "price": listing.price is not None and listing.price > 0 and bool(listing.currency),
        "area": None if unknown else area,
        "bedrooms": None if land or unknown else listing.bedrooms is not None,
        "bathrooms": None if land or unknown else listing.bathrooms is not None,
        "location": view["district"] is not None,
        "coordinates": listing.latitude is not None and listing.longitude is not None,
        "identity": bool(
            listing.source_id.strip()
            and listing.source_listing_id.strip()
            and listing.canonical_url
        ),
    }


class SQLAlchemyParseQualityStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def save(
        self, metadata: FetchMetadata, result: ParseResult, *, outcome: ParseOutcome
    ) -> None:
        property_type = result.listing.property_type.value if result.listing else "unknown"
        property_type = {"condo": "apartment", "townhouse": "house"}.get(
            property_type, property_type
        )
        statement = (
            insert(ParseObservation)
            .values(
                fetch_record_id=metadata.id,
                source_id=metadata.source_id,
                job_id=metadata.job_id,
                observed_at=metadata.fetched_at,
                detail_url=metadata.final_url,
                parser_name=result.parser_name,
                outcome=outcome,
                property_type=property_type,
                fields=field_presence(result, metadata),
                issues=[asdict(issue) for issue in result.issues],
            )
            .on_conflict_do_nothing(index_elements=["fetch_record_id"])
        )
        async with self._sessions() as session:
            await session.execute(statement)
            await session.commit()


def is_excluded(result: ParseResult) -> bool:
    return (
        result.listing is None
        and bool(result.issues)
        and all(issue.code == "excluded_listing" for issue in result.issues)
    )


async def record_parse(
    quality: ParseQualityStore | None,
    fetched: FetchResult,
    result: ParseResult,
    outcome: ParseOutcome,
    *,
    issue: ParseIssue | None = None,
) -> None:
    if quality is not None:
        if issue is not None:
            result = replace(result, issues=(*result.issues, issue))
        await quality.save(fetched.metadata, result, outcome=outcome)


async def parse_with_quality(
    parser: ParserPipeline, fetched: FetchResult, quality: ParseQualityStore | None
) -> ParseResult:
    try:
        return parser.parse(ParserInput(url=fetched.metadata.final_url, content=fetched.content))
    except Exception as exc:
        # Exception text can include response bodies, credentials or other secrets.
        await record_parse(
            quality,
            fetched,
            ParseResult(
                parser_name="pipeline",
                issues=(ParseIssue("parser", "parser_exception", type(exc).__name__),),
            ),
            "error",
        )
        raise
