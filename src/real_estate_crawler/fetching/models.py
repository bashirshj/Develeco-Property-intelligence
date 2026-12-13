from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID, uuid4


@dataclass(frozen=True)
class FetchMetadata:
    source_id: str
    job_id: UUID
    work_item_id: str
    requested_url: str
    final_url: str
    attempt: int
    fetched_at: datetime
    duration_ms: int
    redirect_chain: tuple[str, ...] = ()
    status_code: int | None = None
    content_type: str | None = None
    content_sha256: str | None = None
    size_bytes: int | None = None
    stored_size_bytes: int | None = None
    wire_bytes: int | None = None
    raw_object_reference: str | None = None
    error_type: str | None = None
    error_detail: str | None = None
    id: UUID = field(default_factory=uuid4)


@dataclass(frozen=True)
class FetchResult:
    metadata: FetchMetadata
    content: bytes


class FetchMetadataStore(Protocol):
    async def save(self, metadata: FetchMetadata) -> None: ...
