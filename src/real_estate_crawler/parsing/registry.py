from typing import Protocol

from real_estate_crawler.config import PropertyField, SourceConfig
from real_estate_crawler.parsing.models import (
    NormalizedListing,
    ParseIssue,
    ParseResult,
    ParserInput,
)


class SourceParser(Protocol):
    source_id: str
    name: str

    def parse(self, document: ParserInput) -> ParseResult: ...


class UnknownParserError(ValueError):
    pass


class ParserPipeline:
    def __init__(self, source: SourceConfig, parsers: list[SourceParser]) -> None:
        self._required_fields = source.required_fields
        self._parsers = parsers

    def parse(self, document: ParserInput) -> ParseResult:
        best: ParseResult | None = None
        for parser in self._parsers:
            result = parser.parse(document)
            if result.listing is None:
                if best is None:
                    best = result
                continue

            missing = _required_issues(self._required_fields, result.listing)
            candidate = ParseResult(
                parser_name=result.parser_name,
                listing=result.listing,
                issues=(*result.issues, *missing),
            )
            if not missing:
                return candidate
            if best is None or best.listing is None:
                best = candidate

        return best or ParseResult(
            parser_name="pipeline",
            issues=(ParseIssue("parser", "no_parser", "no parsers were configured"),),
        )


class SourceParserRegistry:
    def __init__(self) -> None:
        self._parsers: dict[tuple[str, str], SourceParser] = {}

    def register(self, parser: SourceParser) -> None:
        key = (parser.source_id, parser.name)
        if key in self._parsers:
            raise ValueError(f"parser already registered: {parser.source_id}/{parser.name}")
        self._parsers[key] = parser

    def create_pipeline(self, source: SourceConfig) -> ParserPipeline:
        parsers: list[SourceParser] = []
        for name in source.enabled_parsers:
            key = (source.id, name)
            if key not in self._parsers:
                raise UnknownParserError(f"unknown parser: {source.id}/{name}")
            parsers.append(self._parsers[key])
        return ParserPipeline(source, parsers)


def _required_issues(
    required_fields: tuple[PropertyField, ...],
    listing: NormalizedListing,
) -> tuple[ParseIssue, ...]:
    issues: list[ParseIssue] = []
    for field in required_fields:
        if not _has_field(listing, field):
            issues.append(
                ParseIssue(
                    field.value,
                    "required_field_missing",
                    f"required field {field.value} is missing",
                )
            )
    return tuple(issues)


def _has_field(listing: NormalizedListing, field: PropertyField) -> bool:
    if field == PropertyField.ADDRESS:
        return listing.address is not None and bool(listing.address.model_dump(exclude_none=True))
    if field == PropertyField.LIVING_AREA:
        return listing.living_area is not None
    return getattr(listing, field.value) is not None
