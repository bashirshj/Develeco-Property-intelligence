from pathlib import Path
from typing import Any

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.parsing import (
    JsonLdParser,
    ParserInput,
    SourceParserRegistry,
    UnknownParserError,
)

FIXTURE = Path(__file__).parent / "fixtures" / "json_ld" / "residence.html"


def test_source_registry_uses_configured_fallback_order(source_data: dict[str, Any]) -> None:
    source_data["enabled_parsers"] = ["land_json", "example_json_ld"]
    registry = SourceParserRegistry()
    registry.register(
        JsonLdParser(
            source_id="example",
            name="land_json",
            schema_types=frozenset({"LandParcel"}),
        )
    )
    registry.register(JsonLdParser(source_id="example", name="example_json_ld"))
    pipeline = registry.create_pipeline(SourceConfig.model_validate(source_data))

    result = pipeline.parse(
        ParserInput(url="https://example.com/properties/home", content=FIXTURE.read_bytes())
    )

    assert result.parser_name == "example_json_ld"
    assert result.listing is not None


def test_pipeline_reports_required_fields_on_partial_result(source_data: dict[str, Any]) -> None:
    source_data["required_fields"] = [
        "source_listing_id",
        "canonical_url",
        "price",
        "currency",
        "bedrooms",
        "latitude",
    ]
    registry = SourceParserRegistry()
    registry.register(JsonLdParser(source_id="example", name="example_json_ld"))
    pipeline = registry.create_pipeline(SourceConfig.model_validate(source_data))
    fixture = FIXTURE.with_name("invalid.html")

    result = pipeline.parse(
        ParserInput(url="https://example.com/properties/partial", content=fixture.read_bytes())
    )

    assert result.listing is not None
    missing = {issue.field for issue in result.issues if issue.code == "required_field_missing"}
    assert missing == {"bedrooms", "latitude"}


def test_registry_rejects_unconfigured_parser(source_data: dict[str, Any]) -> None:
    source_data["enabled_parsers"] = ["not_registered"]

    with pytest.raises(UnknownParserError, match="example/not_registered"):
        SourceParserRegistry().create_pipeline(SourceConfig.model_validate(source_data))
