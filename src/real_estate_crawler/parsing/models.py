from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field


class PropertyType(StrEnum):
    HOUSE = "house"
    APARTMENT = "apartment"
    CONDO = "condo"
    TOWNHOUSE = "townhouse"
    LAND = "land"
    COMMERCIAL = "commercial"
    RESIDENTIAL_BUILDING = "residential_building"
    OTHER = "other"
    UNKNOWN = "unknown"


class ListingStatus(StrEnum):
    FOR_SALE = "for_sale"
    FOR_RENT = "for_rent"
    PENDING = "pending"
    SOLD = "sold"
    WITHDRAWN = "withdrawn"
    UNKNOWN = "unknown"


class AreaUnit(StrEnum):
    SQUARE_FEET = "square_feet"
    SQUARE_METERS = "square_meters"


class PostalAddress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    street_address: str | None = None
    unit: str | None = None
    locality: str | None = None
    region: str | None = None
    postal_code: str | None = None
    country: str | None = None


class NormalizedListing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    source_listing_id: str = Field(min_length=1)
    canonical_url: AnyHttpUrl
    property_type: PropertyType = PropertyType.UNKNOWN
    status: ListingStatus = ListingStatus.UNKNOWN
    price: Decimal | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    bedrooms: int | None = Field(default=None, ge=0)
    bathrooms: Decimal | None = Field(default=None, ge=0)
    living_area: Decimal | None = Field(default=None, gt=0)
    living_area_unit: AreaUnit | None = None
    address: PostalAddress | None = None
    latitude: Decimal | None = Field(default=None, ge=-90, le=90)
    longitude: Decimal | None = Field(default=None, ge=-180, le=180)
    source_updated_at: datetime | None = None
    source_payload: dict[str, Any] = Field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ParserInput:
    url: str
    content: bytes


@dataclass(frozen=True)
class ParseIssue:
    field: str
    code: str
    message: str


@dataclass(frozen=True)
class ParseResult:
    parser_name: str
    listing: NormalizedListing | None = None
    issues: tuple[ParseIssue, ...] = field(default_factory=tuple)
