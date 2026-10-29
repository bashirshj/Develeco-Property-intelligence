from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from real_estate_crawler.config import (
    SourceConfig,
    SourceConfigError,
    load_source_config,
    load_source_configs,
)


def test_source_config_normalizes_allowed_hosts(source_data: dict[str, Any]) -> None:
    source = SourceConfig.model_validate(source_data)

    assert source.allowed_hosts == ("example.com",)
    assert source.render_mode == "http"
    assert source.max_depth == 5


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("seed_urls", [], "at least one seed URL or sitemap URL"),
        ("seed_urls", ["https://other.example/properties"], "not in allowed_hosts"),
        (
            "seed_urls",
            ["https://user:secret@example.com/properties"],
            "must not contain credentials",
        ),
        ("listing_url_patterns", ["["], "invalid URL pattern"),
        ("max_urls_per_crawl", 0, "greater than or equal to 1"),
        ("max_urls_per_crawl", 100001, "less than or equal to 100000"),
        (
            "backfill_url_templates",
            ["https://example.com/properties?page={n}"],
            "placeholder",
        ),
        ("backfill_url_templates", ["/properties?page={page}"], "absolute HTTP"),
        (
            "backfill_url_templates",
            ["https://user:secret@example.com/properties?page={page}"],
            "credentials",
        ),
        (
            "backfill_url_templates",
            ["https://other.example/properties?page={page}"],
            "not in allowed_hosts",
        ),
        (
            "backfill_url_templates",
            [
                "https://example.com/properties?page={page}",
                "https://example.com/properties?page={page}",
            ],
            "must be unique",
        ),
    ],
)
def test_source_config_rejects_invalid_values(
    source_data: dict[str, Any], field: str, value: object, message: str
) -> None:
    source_data[field] = value

    with pytest.raises(ValidationError, match=message):
        SourceConfig.model_validate(source_data)


def test_source_config_accepts_backfill_templates(source_data: dict[str, Any]) -> None:
    source_data["backfill_url_templates"] = [
        "https://example.com/properties?page={page}",
        "https://example.com/properties/homes?page={page}",
    ]

    source = SourceConfig.model_validate(source_data)

    assert len(source.backfill_url_templates) == 2


def test_loader_reads_source(tmp_path: Path, source_data: dict[str, Any]) -> None:
    path = tmp_path / "source.yaml"
    path.write_text(yaml.safe_dump(source_data), encoding="utf-8")

    source = load_source_config(path)

    assert source.id == "example"


def test_loader_rejects_duplicate_source_ids(tmp_path: Path, source_data: dict[str, Any]) -> None:
    for name in ("first.yaml", "second.yaml"):
        (tmp_path / name).write_text(yaml.safe_dump(source_data), encoding="utf-8")

    with pytest.raises(SourceConfigError, match="duplicate source identifier"):
        load_source_configs(tmp_path)


def test_loader_rejects_empty_directory(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError, match="no source configurations"):
        load_source_configs(tmp_path)
