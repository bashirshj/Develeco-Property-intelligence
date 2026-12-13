import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.runner import create_page_discovery, create_parser_pipeline
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.parsing.cyprus_portals import DomParser, HomeParser
from real_estate_crawler.parsing.index_cy import IndexCyParser
from real_estate_crawler.parsing.pafilia import PafiliaParser
from real_estate_crawler.parsing.registry import UnknownParserError
from real_estate_crawler.parsing.sothebys import SothebysParser


def _source(source_id: str, parser: str) -> SourceConfig:
    return SourceConfig.model_validate(
        {
            "id": source_id,
            "enabled": False,
            "allowed_hosts": ["example.com"],
            "seed_urls": ["https://example.com/"],
            "listing_url_patterns": [r"https://example\.com/[a-z]+"],
            "enabled_parsers": [parser],
            "required_fields": ["source_listing_id", "canonical_url"],
        }
    )


@pytest.mark.parametrize(
    ("source_id", "parser_name", "parser_type"),
    [
        ("dom", "dom", DomParser),
        ("home-cy", "home_cy", HomeParser),
        ("cyprus-sothebys", "sothebys", SothebysParser),
        ("pafilia", "pafilia", PafiliaParser),
        ("index-cy", "index_cy", IndexCyParser),
    ],
)
def test_factory_registers_each_verified_adapter(
    source_id: str, parser_name: str, parser_type: type
) -> None:
    pipeline = create_parser_pipeline(_source(source_id, parser_name))
    assert isinstance(pipeline._parsers[0], parser_type)


def test_factory_rejects_unregistered_parser_names() -> None:
    with pytest.raises(UnknownParserError, match="unknown parser: dom/bogus"):
        create_parser_pipeline(_source("dom", "bogus"))


def test_factory_keeps_generic_json_ld_for_example_source() -> None:
    pipeline = create_parser_pipeline(_source("example", "example_json_ld"))
    assert pipeline._parsers[0].name == "example_json_ld"


def test_all_shipped_source_configs_validate() -> None:
    from pathlib import Path

    from real_estate_crawler.config import load_source_configs

    sources = load_source_configs(Path("config/sources"))
    assert {
        "bazaraki",
        "dom",
        "home-cy",
        "cyprus-sothebys",
        "pafilia",
        "altia",
        "foxrealty",
    } <= set(sources)
    assert sources["altia"].enabled
    assert not sources["foxrealty"].enabled
    assert not sources["bazaraki"].enabled
    assert not sources["home-cy"].enabled
    assert not sources["pafilia"].enabled
    for source in sources.values():
        if source.id != "example":
            create_parser_pipeline(source)


@pytest.mark.parametrize(
    ("source_id", "class_name"), [("altia", "AltiaParser"), ("foxrealty", "FoxRealtyParser")]
)
def test_new_source_parser_factory(source_id: str, class_name: str) -> None:
    pipeline = create_parser_pipeline(_source(source_id, source_id))
    assert type(pipeline._parsers[0]).__name__ == class_name


def test_altia_gets_json_catalogue_discovery_and_other_sources_keep_html_discovery() -> None:
    from real_estate_crawler.crawling.altia import AltiaDiscovery

    assert isinstance(create_page_discovery(_source("altia", "altia")), AltiaDiscovery)
    assert type(create_page_discovery(_source("dom", "dom"))) is PageDiscovery
    assert type(create_page_discovery(_source("foxrealty", "foxrealty"))) is PageDiscovery
