import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from bs4 import BeautifulSoup

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.runner import create_parser_pipeline
from real_estate_crawler.parsing.models import ParserInput

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
GOLDEN = FIXTURES / "golden"

# Saved public detail pages; regenerate a snapshot only after reviewing the parser change.
CASES: dict[str, tuple[str, ...]] = {
    "altia": (
        "altia/detail-1726.html",
        "altia/detail-831.html",
        "altia/detail-31296.html",
    ),
    "bazaraki": (
        "bazaraki/detail-6224859.html",
        "bazaraki/detail-5509651.html",
        "bazaraki/detail-5814236.html",
    ),
    "cyprus-sothebys": (
        "sothebys/apartment.html",
        "sothebys/land.html",
    ),
    "dom": (
        "cyprus_portals/dom-commercial.html",
        "cyprus_portals/dom-house.html",
        "cyprus_portals/dom-penthouse.html",
    ),
    "foxrealty": (
        "foxrealty-2026/detail-60780-apartment.html",
        "foxrealty-2026/detail-60833-house.html",
        "foxrealty-2026/detail-60816-land.html",
        "foxrealty-2026/detail-P80010-field.html",
    ),
    "home-cy": (
        "cyprus_portals/home-villa.html",
        "cyprus_portals/home-maisonette.html",
        "cyprus_portals/home-penthouse.html",
    ),
    "index-cy": ("index-cy/plot.html",),
}


def _source(source_id: str) -> SourceConfig:
    path = ROOT / "config" / "sources" / f"{source_id}.yaml"
    return SourceConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _canonical_url(content: bytes) -> str:
    link = BeautifulSoup(content, "html.parser").select_one('link[rel="canonical"]')
    assert link is not None and link.get("href")
    return str(link["href"])


def _snapshot_path(source_id: str, relative: str) -> Path:
    return GOLDEN / f"{source_id}-{Path(relative).stem}.json"


def _enabled_sources() -> set[str]:
    enabled: set[str] = set()
    for path in (ROOT / "config" / "sources").glob("*.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if data.get("enabled") is True:
            enabled.add(str(data["id"]))
    return enabled


def _cases() -> Iterator[tuple[str, str]]:
    for source_id, files in CASES.items():
        for relative in files:
            yield pytest.param(source_id, relative, id=f"{source_id}-{Path(relative).stem}")


@pytest.mark.parametrize(("source_id", "relative"), list(_cases()))
def test_saved_pages_parse_to_reviewed_snapshots(source_id: str, relative: str) -> None:
    content = (FIXTURES / relative).read_bytes()
    result = create_parser_pipeline(_source(source_id)).parse(
        ParserInput(url=_canonical_url(content), content=content)
    )

    assert result.listing is not None
    expected = json.loads(_snapshot_path(source_id, relative).read_text(encoding="utf-8"))
    assert result.parser_name == expected["parser_name"]
    assert result.listing.model_dump(mode="json") == expected["listing"]
    assert [{"field": issue.field, "code": issue.code} for issue in result.issues] == expected[
        "issues"
    ]


def test_every_enabled_source_has_saved_detail_pages() -> None:
    # Parked sources keep their fixtures; every source we actually collect must have them.
    assert _enabled_sources() <= set(CASES)
    for files in CASES.values():
        assert all((FIXTURES / relative).is_file() for relative in files)


def test_saved_pages_contain_no_contact_or_session_material() -> None:
    forbidden = re.compile(r"mailto:|tel:|csrf|set-cookie|sessionid", re.IGNORECASE)
    for files in CASES.values():
        for relative in files:
            assert forbidden.search((FIXTURES / relative).read_text(encoding="utf-8")) is None
