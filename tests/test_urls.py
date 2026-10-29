from typing import Any

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.frontier import (
    InvalidUrlError,
    PageType,
    SourceUrlPolicy,
    UrlNotAllowedError,
    canonicalize_url,
)


def test_canonicalize_url_normalizes_discovery_variants() -> None:
    url = "HTTPS://Example.COM.:443/a/../properties/home?utm_source=x&b=2&a=1&b=1#details"

    assert canonicalize_url(url) == "https://example.com/properties/home?a=1&b=2&b=1"


def test_canonicalize_url_resolves_relative_urls() -> None:
    assert (
        canonicalize_url("../homes/one?page=2", base_url="https://example.com/search/city/")
        == "https://example.com/search/homes/one?page=2"
    )


@pytest.mark.parametrize(
    "url",
    ["file:///tmp/listing.html", "https://user:password@example.com/listing"],
)
def test_canonicalize_url_rejects_unsafe_urls(url: str) -> None:
    with pytest.raises(InvalidUrlError):
        canonicalize_url(url)


def test_source_policy_accepts_matching_listing(source_data: dict[str, Any]) -> None:
    policy = SourceUrlPolicy(SourceConfig.model_validate(source_data))

    assert (
        policy.canonicalize(
            "https://example.com/properties/home?utm_campaign=test",
            PageType.LISTING,
        )
        == "https://example.com/properties/home"
    )


@pytest.mark.parametrize(
    ("url", "page_type"),
    [
        ("https://other.example/properties/home", PageType.LISTING),
        ("https://example.com/search", PageType.LISTING),
        ("https://example.com/not-a-seed", PageType.SEED),
    ],
)
def test_source_policy_rejects_unlisted_urls(
    source_data: dict[str, Any], url: str, page_type: PageType
) -> None:
    policy = SourceUrlPolicy(SourceConfig.model_validate(source_data))

    with pytest.raises(UrlNotAllowedError):
        policy.canonicalize(url, page_type)
