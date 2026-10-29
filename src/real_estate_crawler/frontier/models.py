from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class PageType(StrEnum):
    SEED = "seed"
    SITEMAP = "sitemap"
    PAGINATION = "pagination"
    LISTING = "listing"


class WorkStatus(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    COMPLETED = "completed"
    DEAD = "dead"


class WorkItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[0-9a-f]{64}$")
    job_id: UUID
    url: str = Field(min_length=1)
    page_type: PageType
    depth: int = Field(ge=0)
    attempts: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=3, ge=1)
    status: WorkStatus = WorkStatus.QUEUED
    last_error: str | None = Field(default=None, max_length=2000)

    @classmethod
    def create(
        cls,
        *,
        job_id: UUID,
        url: str,
        page_type: PageType,
        depth: int = 0,
        max_attempts: int = 3,
    ) -> "WorkItem":
        item_id = sha256(f"{job_id}:{url}".encode()).hexdigest()
        return cls(
            id=item_id,
            job_id=job_id,
            url=url,
            page_type=page_type,
            depth=depth,
            max_attempts=max_attempts,
        )


@dataclass(frozen=True)
class Lease:
    item: WorkItem
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class RecoveryResult:
    requeued: int
    dead_lettered: int


@dataclass(frozen=True)
class FrontierStats:
    ready: int
    processing: int
    completed: int
    dead: int
