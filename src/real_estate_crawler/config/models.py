import re
from enum import StrEnum
from typing import Self
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator, model_validator


class RenderMode(StrEnum):
    HTTP = "http"
    PLAYWRIGHT = "playwright"


class PropertyField(StrEnum):
    SOURCE_LISTING_ID = "source_listing_id"
    CANONICAL_URL = "canonical_url"
    PROPERTY_TYPE = "property_type"
    STATUS = "status"
    PRICE = "price"
    CURRENCY = "currency"
    BEDROOMS = "bedrooms"
    BATHROOMS = "bathrooms"
    LIVING_AREA = "living_area"
    ADDRESS = "address"
    LATITUDE = "latitude"
    LONGITUDE = "longitude"


_HOST_PATTERN = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    enabled: bool = False
    allowed_hosts: tuple[str, ...] = Field(min_length=1)
    seed_urls: tuple[AnyHttpUrl, ...] = ()
    sitemap_urls: tuple[AnyHttpUrl, ...] = ()
    listing_url_patterns: tuple[str, ...] = Field(min_length=1)
    pagination_url_patterns: tuple[str, ...] = ()
    backfill_url_templates: tuple[str, ...] = ()
    render_mode: RenderMode = RenderMode.HTTP
    user_agent: str = Field(default="RealEstateCrawler/0.1", min_length=1, max_length=256)
    request_delay_seconds: float = Field(default=2.0, gt=0, le=3600)
    concurrency: int = Field(default=1, ge=1, le=32)
    crawl_interval_minutes: int = Field(default=360, ge=5)
    recrawl_interval_minutes: int = Field(default=720, ge=5)
    delist_after_days: int = Field(default=7, ge=1, le=365)
    max_catalogue_pages: int = Field(default=2000, ge=1, le=10000)
    max_response_bytes: int = Field(default=5_000_000, ge=1024, le=100_000_000)
    max_depth: int = Field(default=5, ge=0, le=100)
    max_urls_per_crawl: int = Field(default=500, ge=1, le=100_000)
    max_pagination_links_per_page: int = Field(default=10, ge=0, le=1000)
    allowed_content_types: tuple[str, ...] = Field(
        default=(
            "text/html",
            "application/xhtml+xml",
            "application/xml",
            "text/xml",
            "application/json",
        ),
        min_length=1,
    )
    enabled_parsers: tuple[str, ...] = Field(min_length=1)
    required_fields: tuple[PropertyField, ...] = Field(min_length=1)
    raw_retention_days: int = Field(default=30, ge=0, le=3650)

    @field_validator("allowed_hosts")
    @classmethod
    def validate_hosts(cls, hosts: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(host.rstrip(".").lower() for host in hosts)
        for host in normalized:
            if not _HOST_PATTERN.fullmatch(host):
                raise ValueError(f"invalid allowed host: {host}")
        if len(set(normalized)) != len(normalized):
            raise ValueError("allowed_hosts must be unique")
        return normalized

    @field_validator("user_agent")
    @classmethod
    def validate_user_agent(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("user_agent cannot be empty")
        if "\r" in normalized or "\n" in normalized:
            raise ValueError("user_agent must be a single line")
        return normalized

    @field_validator("allowed_content_types")
    @classmethod
    def validate_content_types(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(value.strip().lower() for value in values)
        for value in normalized:
            if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", value):
                raise ValueError(f"invalid content type: {value}")
        if len(set(normalized)) != len(normalized):
            raise ValueError("allowed_content_types must be unique")
        return normalized

    @field_validator("backfill_url_templates")
    @classmethod
    def validate_backfill_templates(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for value in values:
            try:
                sample = value.format(page=1)
            except (KeyError, IndexError, ValueError) as exc:
                raise ValueError(
                    "backfill URL templates must contain only the {page} placeholder"
                ) from exc
            parsed = urlsplit(sample)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("backfill URL templates must be absolute HTTP(S) URLs")
            if parsed.username is not None or parsed.password is not None:
                raise ValueError("backfill URL templates must not contain credentials")
        if len(set(values)) != len(values):
            raise ValueError("backfill_url_templates must be unique")
        return values

    @field_validator("listing_url_patterns", "pagination_url_patterns")
    @classmethod
    def validate_url_patterns(cls, patterns: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid URL pattern {pattern!r}: {exc}") from exc
        return patterns

    @field_validator("enabled_parsers", "required_fields")
    @classmethod
    def validate_unique_values(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values):
            raise ValueError("enabled_parsers and required_fields must contain unique values")
        return values

    @model_validator(mode="after")
    def validate_entrypoints(self) -> Self:
        if not self.seed_urls and not self.sitemap_urls:
            raise ValueError("at least one seed URL or sitemap URL is required")

        for url in (*self.seed_urls, *self.sitemap_urls):
            if url.username is not None or url.password is not None:
                raise ValueError("entrypoint URLs must not contain credentials")
            if url.host not in self.allowed_hosts:
                raise ValueError(f"entrypoint host {url.host!r} is not in allowed_hosts")

        for template in self.backfill_url_templates:
            template_host = urlsplit(template.format(page=1)).hostname
            if template_host not in self.allowed_hosts:
                raise ValueError("backfill URL template host is not in allowed_hosts")
        return self
