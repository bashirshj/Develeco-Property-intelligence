import gzip
import hashlib
import json
from copy import deepcopy
from dataclasses import FrozenInstanceError
from html import escape
from pathlib import Path
from typing import Any

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.catalogue import (
    CatalogueCard,
    CataloguePage,
    parse_bazaraki_catalogue,
)

HOST = "https://www.bazaraki.com"
PATH = "/real-estate-for-sale/apartments-flats/"
URL = f"{HOST}{PATH}?page=2"


@pytest.fixture
def source() -> SourceConfig:
    return SourceConfig.model_validate(
        {
            "id": "bazaraki",
            "allowed_hosts": ["www.bazaraki.com"],
            "seed_urls": [f"{HOST}{PATH}"],
            "listing_url_patterns": [r"https://www\.bazaraki\.com/adv/[0-9]+_[a-z0-9-]+/"],
            "pagination_url_patterns": [
                r"https://www\.bazaraki\.com/real-estate-for-sale/[a-z-]+/\?page=[0-9]+"
            ],
            "enabled_parsers": ["bazaraki"],
            "required_fields": ["source_listing_id"],
            "max_response_bytes": 8_000_000,
        }
    )


def _advert(listing_id: int = 103) -> dict[str, Any]:
    # Synthetic/redacted values; the envelope and field shapes match the capture.
    return {
        "id": listing_id,
        "url": f"/adv/{listing_id}_apartment-for-sale/",
        "title": "Two-bedroom apartment",
        "description": "Residential apartment with balcony",
        "price": "€150.000",
        "price_without_currency": "150000",
        "currency": "EUR",
        "location": "Nicosia — Example area",
        "features": [{"text": "80 m²", "icon": "https://cdn.invalid/area.png", "splitter": ""}],
        "labels": [{"text": "Under construction", "color": "blue"}],
        "published": "1 week ago",
        "start_price": "",
        "price_description": "",
        "show_price_from": False,
        "is_new": False,
        "ad_type": {"type": "regular", "text": ""},
        "images": ["https://cdn.invalid/photo.jpg?cache=old"],
    }


def _query(*, page: int = 2, count: int = 5, size: int = 2) -> dict[str, Any]:
    total = (count + size - 1) // size
    start = (page - 1) * size
    adverts = [_advert(101 + index) for index in range(start, min(start + size, count))]
    key = ["listing", "list", "en", f"{PATH}?page={page}", True, size, None]
    return {
        "queryKey": key,
        "queryHash": json.dumps(key, separators=(",", ":")),
        "dehydratedAt": 123456,
        "state": {
            "status": "success",
            "fetchStatus": "idle",
            "error": None,
            "isInvalidated": False,
            "dataUpdatedAt": 123456,
            "data": {
                "url": PATH,
                "count": count,
                "total_pages": total,
                "rubric": {"id": 3528},
                "next_page": (
                    f"?rubric=3528&page={page + 1}&count={count}&page_size={size}"
                    if page < total
                    else None
                ),
                "adverts": adverts,
            },
        },
    }


def _record(record_id: str, value: Any) -> str:
    return f"{record_id}:" + json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"


def _pushes(stream: str, *, chunk_size: int = 37) -> str:
    # Split inside records, JSON strings and text bodies, as Next.js does.
    return "".join(
        f"<script>self.__next_f.push({json.dumps([1, stream[i : i + chunk_size]])})</script>"
        for i in range(0, len(stream), chunk_size)
    )


def _document(
    query: dict[str, Any] | None = None,
    *,
    page: int = 2,
    count: int = 5,
    size: int = 2,
    extra_queries: tuple[dict[str, Any], ...] = (),
    extra_records: str = "",
    extra_html: str = "",
    route: list[str] | None = None,
    grid_adverts: list[dict[str, Any]] | None = None,
    pager: bool = True,
) -> bytes:
    baseline = _query(page=page, count=count, size=size)
    if query is None:
        query = baseline
    if grid_adverts is None:
        grid_adverts = baseline["state"]["data"]["adverts"]
    total = baseline["state"]["data"]["total_pages"]
    route = (
        route
        if route is not None
        else ["", "real-estate-for-sale", "apartments-flats", f"?page={page}"]
    )
    stream = _record("0", {"c": route}) + extra_records
    stream += _record(
        "7", ["$", "$L57", None, {"state": {"mutations": [], "queries": [query, *extra_queries]}}]
    )
    cards = "".join(
        '<div data-component="BigAdCard">'
        f'<a data-marker="listing-advert_card-advert:{advert["id"]}" '
        f'href="{escape(advert["url"], quote=True)}"></a></div>'
        for advert in grid_adverts
    )
    links = (
        f'<a data-marker="listing-pager-page:{page}" aria-current="page" '
        f'href="{PATH}?page={page}">{page}</a>'
    )
    if page > 1:
        links += f'<a data-marker="listing-pager-prev" href="{PATH}?page={page - 1}">Previous</a>'
    if page < total:
        links += f'<a data-marker="listing-pager-next" href="{PATH}?page={page + 1}">Next</a>'
    nav = f'<nav data-component="PaginationLinks">{links}</nav>' if pager else ""
    return (
        f'<html lang="en"><head><link rel="canonical" href="{HOST}{PATH}"></head><body>'
        f'<div data-component="ListingGridApp">{cards}</div>{nav}{extra_html}'
        "<script>(self.__next_f=self.__next_f||[]).push([0])</script>"
        f"{_pushes(stream)}</body></html>"
    ).encode()


def _parse(content: bytes, source: SourceConfig, *, page: int = 2) -> CataloguePage:
    return parse_bazaraki_catalogue(content, url=f"{HOST}{PATH}?page={page}", source=source)


def test_contract_and_verified_nonterminal_page(source: SourceConfig) -> None:
    page = _parse(_document(), source)

    assert isinstance(page, CataloguePage)
    assert (page.page, page.total_pages) == (2, 3)
    assert isinstance(page.cards, tuple)
    assert [card.listing_id for card in page.cards] == ["103", "104"]
    assert page.cards[0].url == f"{HOST}/adv/103_apartment-for-sale/"
    assert len(page.cards[0].fingerprint) == hashlib.sha256().digest_size * 2
    assert int(page.cards[0].fingerprint, 16) > 0
    for target, attribute, value in ((page, "page", 3), (page.cards[0], "url", "changed")):
        with pytest.raises(FrozenInstanceError):
            setattr(target, attribute, value)
    assert CatalogueCard("1", "url", "hash").listing_id == "1"


def test_fingerprint_ignores_volatile_metadata_and_presentation(source: SourceConfig) -> None:
    original = _parse(_document(), source)
    query = _query()
    query["dehydratedAt"] += 50000
    query["state"]["dataUpdatedAt"] += 50000
    for advert in query["state"]["data"]["adverts"]:
        advert.update(
            published="2 weeks ago",
            updated_at="2026-10-30T00:00:00Z",
            first_thumb="https://cdn.invalid/new.jpg?cache=123",
            images=["https://cdn.invalid/new.jpg?cache=123"],
        )
        advert["features"][0]["icon"] = "https://cdn.invalid/different-icon.png?cache=123"
        advert["labels"][0]["color"] = "red"
        advert["title"] = "  Two-bedroom   apartment\n"
    assert _parse(_document(query), source).cards == original.cards


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("price", "€155.000"),
        ("price_without_currency", "155000"),
        ("currency", "GBP"),
        ("title", "Three-bedroom apartment"),
        ("location", "Limassol — Example area"),
        ("features", [{"text": "90 m²"}]),
        ("labels", [{"text": "Sold", "color": "red"}]),
        ("description", "Renovated apartment"),
        ("start_price", "€160.000"),
        ("price_description", "Plus VAT"),
        ("show_price_from", True),
        ("is_new", True),
        ("ad_type", {"type": "top", "text": "Featured"}),
    ],
)
def test_fingerprint_changes_for_meaningful_card_fields(
    source: SourceConfig,
    field: str,
    value: Any,
) -> None:
    query = _query()
    query["state"]["data"]["adverts"][0][field] = value
    changed = _parse(_document(query), source)
    original = _parse(_document(), source)
    assert changed.cards[0].fingerprint != original.cards[0].fingerprint
    assert changed.cards[1] == original.cards[1]


def test_equal_duplicates_are_deduplicated_but_conflicts_fail(source: SourceConfig) -> None:
    query = _query()
    adverts = query["state"]["data"]["adverts"]
    duplicate = deepcopy(adverts[0])
    duplicate["published"] = "yesterday"
    adverts.append(duplicate)
    assert len(_parse(_document(query, grid_adverts=adverts), source).cards) == 2
    duplicate["price"] = "€200.000"
    with pytest.raises(ValueError, match="conflicting duplicate"):
        _parse(_document(query), source)


def test_duplicates_cannot_hide_missing_adverts(source: SourceConfig) -> None:
    query = _query()
    adverts = query["state"]["data"]["adverts"]
    adverts[1] = deepcopy(adverts[0])
    with pytest.raises(ValueError, match="partial"):
        _parse(_document(query), source)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", True),
        ("id", None),
        ("id", "0"),
        ("id", 1.2),
        ("id", "../1"),
        ("url", "/adv/999_wrong-id/"),
        ("url", "https://evil.invalid/adv/103_test/"),
        ("url", "/real-estate-for-sale/houses/?page=2"),
        ("url", None),
        ("title", None),
        ("title", ""),
        ("title", {}),
        ("price", []),
        ("price_without_currency", "not a number"),
        ("currency", "euro"),
        ("location", {}),
        ("features", None),
        ("features", [None]),
        ("features", [{}]),
        ("labels", {}),
        ("labels", [{}]),
        ("labels", [{"icon": "https://cdn.invalid/a.png"}]),
        ("show_price_from", "false"),
        ("ad_type", []),
    ],
)
def test_malformed_cards_fail(source: SourceConfig, field: str, value: Any) -> None:
    query = _query()
    query["state"]["data"]["adverts"][0][field] = value
    with pytest.raises(ValueError):
        _parse(_document(query), source)


@pytest.mark.parametrize(
    "field",
    [
        "id",
        "url",
        "title",
        "price",
        "price_without_currency",
        "currency",
        "location",
        "features",
        "labels",
    ],
)
def test_missing_card_fields_fail(source: SourceConfig, field: str) -> None:
    query = _query()
    del query["state"]["data"]["adverts"][0][field]
    with pytest.raises(ValueError):
        _parse(_document(query), source)


@pytest.mark.parametrize("adverts", [None, {}, "", [None], []])
def test_missing_or_partial_adverts_are_not_terminal(source: SourceConfig, adverts: Any) -> None:
    query = _query()
    query["state"]["data"]["adverts"] = adverts
    with pytest.raises(ValueError):
        _parse(_document(query), source)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("count", "5"),
        ("count", True),
        ("count", -1),
        ("count", 0),
        ("count", 3),
        ("total_pages", "3"),
        ("total_pages", True),
        ("total_pages", 0),
        ("total_pages", 2),
        ("total_pages", 4),
        ("page", 1),
        ("page_size", 3),
        ("url", "/real-estate-for-sale/houses/"),
        ("url", f"{PATH}?page=1"),
        ("next_page", None),
        ("next_page", ""),
        ("next_page", "?page=2"),
        ("next_page", "?page=4"),
        ("next_page", "?page=3&count=4&page_size=2"),
        ("next_page", "?page=3&count=5&page_size=3"),
        ("next_page", "?page=3&rubric=999"),
        ("next_page", "?page=3&page=4"),
        ("next_page", "/real-estate-for-sale/houses/?page=3"),
        ("next_page", "https://evil.invalid/?page=3"),
    ],
)
def test_contradictory_pagination_metadata_fails(
    source: SourceConfig,
    field: str,
    value: Any,
) -> None:
    query = _query()
    query["state"]["data"][field] = value
    with pytest.raises(ValueError):
        _parse(_document(query), source)


@pytest.mark.parametrize("field", ["count", "total_pages", "next_page", "adverts", "url"])
def test_missing_authoritative_metadata_fails(source: SourceConfig, field: str) -> None:
    query = _query()
    del query["state"]["data"][field]
    with pytest.raises(ValueError):
        _parse(_document(query), source)


def test_last_page_requires_authoritative_count_and_total(source: SourceConfig) -> None:
    query = _query(page=3)
    page = _parse(_document(query, page=3), source, page=3)
    assert (page.page, page.total_pages, len(page.cards)) == (3, 3, 1)
    query["state"]["data"]["next_page"] = "?page=4"
    with pytest.raises(ValueError):
        _parse(_document(query, page=3), source, page=3)


def test_single_page_can_omit_pager_and_implicit_page_one_matches(source: SourceConfig) -> None:
    content = _document(page=1, count=1, pager=False)
    page = parse_bazaraki_catalogue(content, url=f"{HOST}{PATH}", source=source)
    assert (page.page, page.total_pages, len(page.cards)) == (1, 1, 1)
    query = _query(page=1, count=1)
    query["queryKey"][3] = PATH
    query["queryHash"] = json.dumps(query["queryKey"])
    assert _parse(_document(query, page=1, count=1, pager=False), source, page=1) == page


@pytest.mark.parametrize("total", [0, 1])
def test_zero_requires_numeric_zero_and_empty_matching_payload(
    source: SourceConfig, total: int
) -> None:
    query = _query(page=1, count=0)
    query["state"]["data"]["total_pages"] = total
    page = _parse(_document(query, page=1, count=0, pager=False), source, page=1)
    assert page == CataloguePage(cards=(), page=1, total_pages=total, count=0)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("count", "0"),
        ("count", None),
        ("count", False),
        ("total_pages", 2),
        ("adverts", None),
        ("adverts", [_advert()]),
    ],
)
def test_unverified_empty_catalogue_fails(source: SourceConfig, field: str, value: Any) -> None:
    query = _query(page=1, count=0)
    query["state"]["data"][field] = value
    with pytest.raises(ValueError):
        _parse(_document(query, page=1, count=0, pager=False), source, page=1)


def test_empty_out_of_range_page_is_not_a_verified_zero(source: SourceConfig) -> None:
    with pytest.raises(ValueError):
        _parse(_document(page=2, count=0), source)
    with pytest.raises(ValueError):
        _parse(_document(page=4), source, page=4)


@pytest.mark.parametrize(
    ("index", "value"),
    [
        (0, "related"),
        (1, "recommendations"),
        (2, "ru"),
        (3, f"{PATH}?page=1"),
        (3, "/real-estate-for-sale/houses/?page=2"),
        (3, f"{PATH}?page=2&search=other"),
        (4, False),
        (4, 1),
        (5, True),
        (5, 0),
        (6, "related"),
    ],
)
def test_only_exact_requested_listing_query_is_accepted(
    source: SourceConfig,
    index: int,
    value: Any,
) -> None:
    query = _query()
    query["queryKey"][index] = value
    query["queryHash"] = json.dumps(query["queryKey"])
    with pytest.raises(ValueError):
        _parse(_document(query), source)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "pending"),
        ("status", "error"),
        ("error", {"message": "failed"}),
        ("fetchStatus", "fetching"),
        ("isInvalidated", True),
        ("data", None),
    ],
)
def test_unsettled_query_fails(source: SourceConfig, field: str, value: Any) -> None:
    query = _query()
    query["state"][field] = value
    with pytest.raises(ValueError):
        _parse(_document(query), source)


def test_conflicting_query_hash_and_duplicate_queries_fail(source: SourceConfig) -> None:
    query = _query()
    query["queryHash"] = json.dumps(["listing", "list", "en", PATH])
    with pytest.raises(ValueError):
        _parse(_document(query), source)
    query = _query()
    query["state"]["data"]["adverts"][0]["price"] = "€200.000"
    with pytest.raises(ValueError, match="contradictory requested"):
        _parse(_document(extra_queries=(query,)), source)
    assert _parse(_document(extra_queries=(_query(),)), source) == _parse(_document(), source)


def test_unrelated_queries_translations_and_text_records_are_not_adverts(
    source: SourceConfig,
) -> None:
    related = _query()
    related["queryKey"] = ["related", "adverts"]
    related["state"]["data"]["adverts"] = [_advert(999)]
    empty = {"queryKey": ["translations", "en"], "state": {"data": {"empty_results": ""}}}
    other_page = _query(page=1)
    text = json.dumps(_query(), ensure_ascii=False) + "\nFake query text: € and m²"
    # A T record need not end in a newline; the next model starts immediately.
    extra_records = f"a:T{len(text.encode('utf-8')):x},{text}"
    extra_records += _record("b", {"queryKey": _query()["queryKey"], "state": {"data": {}}})
    content = _document(
        extra_queries=(related, empty, other_page),
        extra_records=extra_records,
        extra_html=(
            '<a data-marker="listing-advert_card-advert:999" href="/adv/999_other/">Related</a>'
        ),
    )
    assert _parse(content, source) == _parse(_document(), source)


def test_translation_or_related_query_cannot_prove_zero(source: SourceConfig) -> None:
    query = _query(page=1, count=0)
    query["queryKey"] = ["translations", "en"]
    query["state"]["data"]["no_results"] = ""
    with pytest.raises(ValueError, match="missing or contradictory"):
        _parse(_document(query, page=1, count=0, pager=False), source, page=1)


def test_flight_query_references_are_resolved(source: SourceConfig) -> None:
    query = _query()
    extra = _record("5", ["$", "$L57", None, {"keys": [query["queryKey"]]}])
    query["queryKey"] = "$5:props:keys:0"
    assert _parse(_document(query, extra_records=extra), source) == _parse(_document(), source)


@pytest.mark.parametrize("reference", ["$e", "$5", "$5:missing"])
def test_missing_or_cyclic_references_fail(source: SourceConfig, reference: str) -> None:
    query = _query()
    query["queryKey"] = reference
    with pytest.raises(ValueError):
        _parse(_document(query, extra_records=_record("5", "$5")), source)


@pytest.mark.parametrize(
    "route",
    [
        ["", "real-estate-for-sale", "apartments-flats", "?page=1"],
        ["", "real-estate-for-sale", "houses", "?page=2"],
        [],
        ["", None],
    ],
)
def test_actual_route_must_match_request(source: SourceConfig, route: list[Any]) -> None:
    with pytest.raises(ValueError):
        _parse(_document(route=route), source)


@pytest.mark.parametrize(
    "url",
    [
        f"{HOST}{PATH}?page=0",
        f"{HOST}{PATH}?page=-1",
        f"{HOST}{PATH}?page=2&page=3",
        f"{HOST}{PATH}?page=2&count=5",
        "https://evil.invalid/properties?page=2",
        f"{HOST}/adv/103_apartment-for-sale/",
    ],
)
def test_requested_url_is_validated(source: SourceConfig, url: str) -> None:
    with pytest.raises(ValueError):
        parse_bazaraki_catalogue(_document(), url=url, source=source)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('data-component="ListingGridApp"', 'data-component="RelatedGrid"'),
        ('data-component="PaginationLinks"', 'data-component="OtherPager"'),
        ("listing-pager-next", "unrelated-next"),
        ("listing-pager-prev", "unrelated-prev"),
        (f'href="{PATH}?page=3"', f'href="{PATH}?page=4"'),
        (f'href="{PATH}?page=2"', f'href="{PATH}?page=1"'),
        (">2</a>", ">1</a>"),
        ("listing-pager-page:2", "listing-pager-page:99"),
        ("listing-advert_card-advert:103", "listing-advert_card-advert:999"),
        ('href="/adv/103_apartment-for-sale/"', 'href="/adv/999_apartment-for-sale/"'),
        (
            f'<link rel="canonical" href="{HOST}{PATH}">',
            f'<link rel="canonical" href="{HOST}/real-estate-for-sale/houses/">',
        ),
    ],
)
def test_dom_contradictions_or_partial_grid_fail(
    source: SourceConfig, before: str, after: str
) -> None:
    with pytest.raises(ValueError):
        _parse(_document().replace(before.encode(), after.encode()), source)


def test_incomplete_or_extra_rendered_cards_fail(source: SourceConfig) -> None:
    with pytest.raises(ValueError):
        _parse(_document(grid_adverts=[_advert(103)]), source)
    with pytest.raises(ValueError):
        _parse(_document(grid_adverts=[_advert(103), _advert(104), _advert(999)]), source)
    broken = _document().replace(
        b'<div data-component="ListingGridApp">',
        b'<div data-component="ListingGridApp"><div data-component="BigAdCard"></div>',
    )
    with pytest.raises(ValueError):
        _parse(broken, source)


@pytest.mark.parametrize(
    "content",
    [b"", b"<html>No results</html>", b"\xff\xfe", b"<script>var empty = ''</script>"],
)
def test_unverified_documents_fail(source: SourceConfig, content: bytes) -> None:
    with pytest.raises(ValueError):
        _parse(content, source)


@pytest.mark.parametrize(
    "extra",
    [
        "a:Tffff,truncated",
        "a:Txyz,broken",
        'a:{"unclosed":',
        "z:{}\n",
        'a:{"count":0,"count":1}\n',
        'a:E{"digest":"NEXT_REDIRECT"}\n',
        'a:{"count":NaN}\n',
        '0:{"c":[]}\n',
    ],
)
def test_malformed_flight_records_fail(source: SourceConfig, extra: str) -> None:
    with pytest.raises(ValueError):
        _parse(_document(extra_records=extra), source)


def test_truncated_push_redirect_and_size_limit_fail(source: SourceConfig) -> None:
    for extra in (
        '<script>self.__next_f.push([1,"truncated"</script>',
        '<meta http-equiv="refresh" content="0;url=/">',
        '<meta id="__next-page-redirect" content="0;url=/">',
    ):
        with pytest.raises(ValueError):
            _parse(_document(extra_html=extra), source)
    limited = source.model_copy(update={"max_response_bytes": 1024})
    with pytest.raises(ValueError, match="oversized"):
        _parse(_document(), limited)


def test_saved_actual_page_91_when_available(source: SourceConfig) -> None:
    # Never fetch or copy the private capture into fixtures. Read it boundedly
    # when locally available; the synthetic tests above are self-contained.
    capture = (
        Path(__file__).resolve().parents[1]
        / "data/raw-responses/bazaraki"
        / "80473be2-8aa6-4169-9f64-fee02697d956"
        / "820497e1469480164596af96964ff90e960fd6d793a5ec75b00e8f6ed6f17ee7.bin.gz"
    )
    if not capture.is_file():
        pytest.skip("optional saved catalogue capture not present")
    with gzip.open(capture, "rb") as handle:
        content = handle.read(source.max_response_bytes + 1)
    page = _parse(content, source, page=91)
    assert (page.page, page.total_pages, len(page.cards)) == (91, 309, 60)
    assert len({card.listing_id for card in page.cards}) == 60


@pytest.mark.parametrize(
    "key",
    [
        ["listing", "list", "en", "/vehicles/?page=1", False],
        ["listing", "list", "en", f"{PATH}?page=2&search=other", True, 2, None],
        ["listing", "list", "en", "/real-estate-for-sale/houses/?page=2", True, 2, None],
    ],
)
def test_other_listing_queries_do_not_contaminate_requested_snapshot(
    source: SourceConfig,
    key: list[Any],
) -> None:
    unrelated = {"queryKey": key, "state": {"status": "error", "data": None}}
    assert _parse(_document(extra_queries=(unrelated,)), source) == _parse(_document(), source)


@pytest.mark.parametrize("field", ["status", "fetchStatus", "error", "data"])
def test_partial_query_state_fails(source: SourceConfig, field: str) -> None:
    query = _query()
    del query["state"][field]
    with pytest.raises(ValueError):
        _parse(_document(query), source)


def test_card_urls_must_match_the_configured_listing_policy(source: SourceConfig) -> None:
    restrictive = source.model_copy(
        update={"listing_url_patterns": (r"https://www\.bazaraki\.com/adv/999_[a-z-]+/",)}
    )
    with pytest.raises(ValueError):
        _parse(_document(), restrictive)


@pytest.mark.parametrize(
    "envelope", [[], [True, "text"], [1], [1, None], [3, "text"], [0, "extra"]]
)
def test_malformed_push_envelopes_fail(source: SourceConfig, envelope: Any) -> None:
    extra = f"<script>self.__next_f.push({json.dumps(envelope)})</script>"
    with pytest.raises(ValueError):
        _parse(_document(extra_html=extra), source)


def test_missing_next_link_does_not_make_a_nonterminal_page_terminal(source: SourceConfig) -> None:
    query = _query()
    query["state"]["data"]["next_page"] = None
    with pytest.raises(ValueError):
        _parse(_document(query, pager=False), source)


def test_partial_terminal_page_and_size_contradictions_fail(source: SourceConfig) -> None:
    query = _query(page=3, count=6)
    query["state"]["data"]["adverts"].pop()
    with pytest.raises(ValueError, match="partial"):
        _parse(_document(query, page=3, count=6), source, page=3)
    query = _query()
    query["state"]["data"].update(page=2, page_size=2)
    assert len(_parse(_document(query), source).cards) == 2


def test_label_order_and_dictionary_order_do_not_change_fingerprint(source: SourceConfig) -> None:
    query = _query()
    advert = query["state"]["data"]["adverts"][0]
    advert["labels"].append({"text": "Plus VAT", "color": "black"})
    before = _parse(_document(query), source)
    advert["labels"].reverse()
    query["state"]["data"]["adverts"][0] = dict(reversed(list(advert.items())))
    assert _parse(_document(query), source) == before
