from typing import Any

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.frontier import PageType


def discovery(source_data: dict[str, Any]) -> PageDiscovery:
    source_data["pagination_url_patterns"] = [
        r"^https://example\.com/properties(?:\?page=[0-9]+)?$"
    ]
    return PageDiscovery(SourceConfig.model_validate(source_data))


def test_discovers_and_deduplicates_allowed_html_links(source_data: dict[str, Any]) -> None:
    content = b"""
        <a href="/properties/home?utm_source=newsletter">Home</a>
        <a href="https://example.com/properties/home">Duplicate</a>
        <a href="/properties?page=2">Next</a>
        <a href="https://other.example/properties/other">Other host</a>
        <a href="/about">Unsupported</a>
    """

    links = discovery(source_data).discover(
        url="https://example.com/properties",
        page_type=PageType.SEED,
        content=content,
    )

    assert [(link.url, link.page_type) for link in links] == [
        ("https://example.com/properties/home", PageType.LISTING),
        ("https://example.com/properties?page=2", PageType.PAGINATION),
    ]


def test_listings_are_prioritized_and_pagination_is_capped(source_data: dict[str, Any]) -> None:
    content = b'<a href="/properties/home">Home</a>' + b"".join(
        f'<a href="/properties?page={page}">Page {page}</a>'.encode() for page in range(1, 16)
    )

    links = discovery(source_data).discover(
        url="https://example.com/properties",
        page_type=PageType.SEED,
        content=content,
    )

    assert (links[0].url, links[0].page_type) == (
        "https://example.com/properties/home",
        PageType.LISTING,
    )
    assert len(links) == 11
    assert {link.page_type for link in links[1:]} == {PageType.PAGINATION}


def test_pagination_walks_forward_from_the_current_page(source_data: dict[str, Any]) -> None:
    content = b"".join(
        f'<a href="/properties?page={page}">Page {page}</a>'.encode() for page in range(1, 16)
    )

    links = discovery(source_data).discover(
        url="https://example.com/properties?page=2",
        page_type=PageType.PAGINATION,
        content=content,
    )

    assert [link.url for link in links] == [
        f"https://example.com/properties?page={page}" for page in range(3, 13)
    ]


def test_seed_pagination_is_ordered_numerically(source_data: dict[str, Any]) -> None:
    content = b"".join(
        f'<a href="/properties?page={page}">Page {page}</a>'.encode() for page in (1, 10, 11, 2, 3)
    )

    links = discovery(source_data).discover(
        url="https://example.com/properties",
        page_type=PageType.SEED,
        content=content,
    )

    assert [link.url for link in links] == [
        f"https://example.com/properties?page={page}" for page in (1, 2, 3, 10, 11)
    ]


def test_discovers_sitemap_urls_and_nested_sitemaps(source_data: dict[str, Any]) -> None:
    parser = discovery(source_data)
    index = b"""<?xml version="1.0"?>
        <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <sitemap><loc>/properties.xml</loc></sitemap>
          <sitemap><loc>https://other.example/other.xml</loc></sitemap>
        </sitemapindex>
    """
    urlset = b"""<?xml version="1.0"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://example.com/properties/home</loc></url>
          <url><loc>https://example.com/about</loc></url>
        </urlset>
    """

    nested = parser.discover(
        url="https://example.com/sitemap.xml",
        page_type=PageType.SITEMAP,
        content=index,
    )
    listings = parser.discover(
        url="https://example.com/properties.xml",
        page_type=PageType.SITEMAP,
        content=urlset,
    )

    assert [(link.url, link.page_type) for link in nested] == [
        ("https://example.com/properties.xml", PageType.SITEMAP)
    ]
    assert [(link.url, link.page_type) for link in listings] == [
        ("https://example.com/properties/home", PageType.LISTING)
    ]


def test_listing_pages_do_not_feed_discovery(source_data: dict[str, Any]) -> None:
    links = discovery(source_data).discover(
        url="https://example.com/properties/home",
        page_type=PageType.LISTING,
        content=b'<a href="/properties/other">Other</a>',
    )

    assert links == ()


def test_rejects_invalid_sitemap_xml(source_data: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="unsupported sitemap root"):
        discovery(source_data).discover(
            url="https://example.com/sitemap.xml",
            page_type=PageType.SITEMAP,
            content=b"<html></html>",
        )
