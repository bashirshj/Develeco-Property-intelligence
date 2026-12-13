from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.db.models import FetchRecord
from real_estate_crawler.fetching.models import FetchMetadata


class SQLAlchemyFetchMetadataStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def save(self, metadata: FetchMetadata) -> None:
        statement = (
            insert(FetchRecord)
            .values(
                id=metadata.id,
                source_id=metadata.source_id,
                job_id=metadata.job_id,
                work_item_id=metadata.work_item_id,
                requested_url=metadata.requested_url,
                final_url=metadata.final_url,
                attempt=metadata.attempt,
                fetched_at=metadata.fetched_at,
                duration_ms=metadata.duration_ms,
                redirect_chain=list(metadata.redirect_chain),
                status_code=metadata.status_code,
                content_type=metadata.content_type,
                content_sha256=metadata.content_sha256,
                size_bytes=metadata.size_bytes,
                stored_size_bytes=metadata.stored_size_bytes,
                wire_bytes=metadata.wire_bytes,
                raw_object_reference=metadata.raw_object_reference,
                error_type=metadata.error_type,
                error_detail=metadata.error_detail,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        async with self._sessions() as session:
            await session.execute(statement)
            await session.commit()
