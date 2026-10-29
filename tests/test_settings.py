import pytest
from pydantic import ValidationError

from real_estate_crawler.settings import Settings


def test_settings_read_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWLER_REDIS_URL", "rediss://cache.example.com:6380/1")
    monkeypatch.setenv("CRAWLER_ENVIRONMENT", "test")

    settings = Settings()

    assert settings.redis_url == "rediss://cache.example.com:6380/1"
    assert settings.environment == "test"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("database_url", "postgresql://localhost/crawler"),
        ("redis_url", "http://localhost:6379"),
    ],
)
def test_settings_reject_invalid_schemes(field: str, value: str) -> None:
    with pytest.raises(ValidationError, match=field):
        Settings.model_validate({field: value})


def test_settings_select_local_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWLER_RAW_STORAGE_BACKEND", "local")
    monkeypatch.setenv("CRAWLER_RAW_DIRECTORY", "data/test-raw")

    settings = Settings()

    assert settings.raw_storage_backend == "local"
    assert settings.raw_directory.as_posix() == "data/test-raw"


def test_settings_reject_unknown_storage_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWLER_RAW_STORAGE_BACKEND", "unknown")

    with pytest.raises(ValidationError, match="raw_storage_backend"):
        Settings()
