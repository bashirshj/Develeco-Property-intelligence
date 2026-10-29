from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CRAWLER_",
        env_file=".env",
        extra="ignore",
    )

    environment: Literal["development", "test", "production"] = "development"
    database_url: str = "postgresql+asyncpg://crawler:crawler@localhost:5432/crawler"
    redis_url: str = "redis://localhost:6379/0"
    source_directory: Path = Path("config/sources")
    raw_storage_backend: Literal["local", "s3"] = "local"
    raw_directory: Path = Path("data/raw-responses")
    backfill_directory: Path = Path("data/backfill")
    raw_bucket: str = "crawler-raw"
    raw_prefix: str = "raw-responses"
    s3_endpoint_url: str | None = None
    web_origin: str = "http://127.0.0.1:8000"
    web_dist_directory: Path = Path("frontend/dist")
    web_schedule_enabled: bool = False

    @field_validator("web_origin")
    @classmethod
    def validate_web_origin(cls, value: str) -> str:
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("web_origin must be an HTTP(S) origin without a path")
        return value.rstrip("/")

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("database_url must use the postgresql+asyncpg scheme")
        return value

    @field_validator("redis_url")
    @classmethod
    def validate_redis_url(cls, value: str) -> str:
        if not value.startswith(("redis://", "rediss://")):
            raise ValueError("redis_url must use redis or rediss")
        return value
