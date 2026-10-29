from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.db.models import ListingObservation, ListingRecord
from real_estate_crawler.parsing.models import NormalizedListing
from real_estate_crawler.web.analytics import listing_view, stored_metrics


class SQLAlchemyListingStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def save(
        self, listing: NormalizedListing, *, fetch_id: UUID, observed_at: datetime
    ) -> None:
        serialized = listing.model_dump(mode="json")
        snapshot = {
            **serialized,
            "source_payload": {
                key: value
                for key, value in serialized["source_payload"].items()
                if key in {"category", "name", "bazaraki_html", "property_details"}
            },
        }
        metrics = stored_metrics(listing_view(snapshot, listing_id="", observed_at=observed_at))
        values = {
            "source_id": listing.source_id,
            "source_listing_id": listing.source_listing_id,
            "canonical_url": str(listing.canonical_url),
            "property_type": listing.property_type.value,
            "status": listing.status.value,
            "price": listing.price,
            "currency": listing.currency,
            "bedrooms": listing.bedrooms,
            "bathrooms": listing.bathrooms,
            "living_area": listing.living_area,
            "living_area_unit": (
                listing.living_area_unit.value if listing.living_area_unit is not None else None
            ),
            "address": serialized["address"],
            "latitude": listing.latitude,
            "longitude": listing.longitude,
            "source_updated_at": listing.source_updated_at,
            "source_payload": serialized["source_payload"],
            "metrics": metrics,
            "first_seen_at": observed_at,
            "last_seen_at": observed_at,
        }
        statement = insert(ListingRecord).values(values)
        statement = statement.on_conflict_do_update(
            index_elements=["source_id", "source_listing_id"],
            set_={
                key: getattr(statement.excluded, key)
                for key in values
                if key not in {"source_id", "source_listing_id", "first_seen_at"}
            },
            where=statement.excluded.last_seen_at >= ListingRecord.last_seen_at,
        )
        async with self._sessions() as session:
            result = await session.execute(statement.returning(ListingRecord.id))
            listing_id = result.scalar_one_or_none()
            if listing_id is None:
                # A stale fetch skips the update but still belongs in the observation history.
                result = await session.execute(
                    select(ListingRecord.id).where(
                        ListingRecord.source_id == listing.source_id,
                        ListingRecord.source_listing_id == listing.source_listing_id,
                    )
                )
                listing_id = result.scalar_one()
            await session.execute(
                insert(ListingObservation)
                .values(
                    listing_id=listing_id,
                    fetch_record_id=fetch_id,
                    observed_at=observed_at,
                    snapshot=snapshot,
                    metrics=metrics,
                )
                .on_conflict_do_nothing(index_elements=["fetch_record_id"])
            )
            await session.commit()
