import hashlib
import json
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.frontier.models import PageType
from real_estate_crawler.frontier.urls import SourceUrlPolicy


@dataclass(frozen=True)
class CatalogueCard:
    listing_id: str
    url: str
    fingerprint: str


@dataclass(frozen=True)
class CataloguePage:
    cards: tuple[CatalogueCard, ...]
    page: int
    total_pages: int
    count: int


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("expected a catalogue object")
    return value


def _integer(value: Any, *, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError("invalid numeric catalogue metadata")
    return int(value)


def _text(value: Any, *, empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid catalogue text")
    result = unicodedata.normalize("NFC", " ".join(value.split()))
    if not empty and not result:
        raise ValueError("missing catalogue text")
    return result


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _json(value: str | bytes) -> Any:
    return json.loads(value, object_pairs_hook=_pairs, parse_constant=_invalid_constant)


def _invalid_constant(value: str) -> Any:
    raise ValueError("non-finite JSON value")


def _flight(soup: BeautifulSoup) -> dict[str, Any]:
    # Flight records can span push envelopes; never evaluate source JavaScript.
    chunks: list[str] = []
    prefix = "self.__next_f.push("
    for script in soup.find_all("script"):
        text = (script.string or "").strip()
        if not text.startswith(prefix):
            continue
        text = text.removesuffix(";")
        if not text.endswith(")"):
            raise ValueError("truncated Flight push")
        envelope = _json(text[len(prefix) : -1])
        if not isinstance(envelope, list) or not envelope or type(envelope[0]) is not int:
            raise ValueError("invalid Flight push")
        if envelope[0] == 1 and len(envelope) == 2 and isinstance(envelope[1], str):
            chunks.append(envelope[1])
        elif not (envelope == [0] or (envelope[0] == 2 and len(envelope) == 2)):
            raise ValueError("unsupported Flight push")
    stream = "".join(chunks).encode("utf-8")
    records: dict[str, Any] = {}
    seen: set[str] = set()
    position = 0
    while position < len(stream):
        colon = stream.find(b":", position)
        if colon < 0:
            raise ValueError("truncated Flight record")
        record_id = stream[position:colon].decode("ascii")
        if not re.fullmatch(r"[0-9a-f]*", record_id):
            raise ValueError("invalid Flight record ID")
        if record_id and record_id in seen:
            raise ValueError("duplicate Flight record ID")
        seen.add(record_id)
        position = colon + 1
        if stream[position : position + 1] == b"T":
            # Flight text lengths count UTF-8 bytes, not characters or lines.
            comma = stream.find(b",", position)
            length = stream[position + 1 : comma]
            if comma < 0 or not re.fullmatch(rb"[0-9a-f]+", length):
                raise ValueError("invalid Flight text length")
            end = comma + 1 + int(length, 16)
            if end > len(stream):
                raise ValueError("truncated Flight text")
            records[record_id] = stream[comma + 1 : end].decode("utf-8")
            position = end
            continue
        newline = stream.find(b"\n", position)
        if newline < 0:
            raise ValueError("truncated Flight model")
        payload = stream[position:newline]
        position = newline + 1
        if payload.startswith(b"E"):
            raise ValueError("Flight error or redirect response")
        if payload.startswith((b"I", b"HL")):
            continue  # Module imports and preload hints, not model data.
        records[record_id] = _json(payload)
    if not records:
        raise ValueError("missing Flight catalogue")
    return records


def _resolve(value: Any, records: dict[str, Any]) -> Any:
    seen: set[str] = set()
    while isinstance(value, str) and re.fullmatch(r"\$[0-9a-f]+(?::[^:]+)*", value):
        if value in seen or len(seen) >= 64:
            raise ValueError("cyclic Flight reference")
        seen.add(value)
        record_id, *path = value[1:].split(":")
        if record_id not in records:
            raise ValueError("missing Flight reference")
        value = records[record_id]
        for part in path:
            if isinstance(value, list) and part == "props" and len(value) == 4:
                value = value[3]
            elif isinstance(value, list) and part.isdecimal() and int(part) < len(value):
                value = value[int(part)]
            elif isinstance(value, dict) and part in value:
                value = value[part]
            else:
                raise ValueError("invalid Flight reference path")
    return value


def _queries(value: Any, records: dict[str, Any]) -> Iterator[dict[str, Any]]:
    # Only hydration props are queries, not dictionaries embedded in ad content.
    if isinstance(value, list):
        if len(value) == 4 and value[0] == "$" and isinstance(value[3], dict):
            props = value[3]
            if "state" in props:
                state = _resolve(props["state"], records)
                if isinstance(state, dict) and "queries" in state:
                    if not isinstance(state.get("mutations"), list):
                        raise ValueError("incomplete dehydrated query state")
                    queries = _resolve(state["queries"], records)
                    if not isinstance(queries, list):
                        raise ValueError("invalid dehydrated queries")
                    for query in queries:
                        yield _object(_resolve(query, records))
            # Only descend into rendered children, not arbitrary prop data.
            yield from _queries(props.get("children"), records)
        else:
            for child in value:
                yield from _queries(child, records)


def _parameters(url: str) -> dict[str, str]:
    pairs = parse_qsl(urlsplit(url).query, keep_blank_values=True, strict_parsing=True)
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate catalogue URL parameters")
    return result


def _page_parameter(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError("invalid catalogue page number")
    return int(value)


def _catalogue_url(value: str, base: str, policy: SourceUrlPolicy) -> tuple[str, int]:
    if urlsplit(value).fragment:
        raise ValueError("unexpected catalogue URL fragment")
    canonical = policy.validate_host(value, base_url=base)
    parts = urlsplit(canonical)
    params = _parameters(canonical)
    if params.keys() - {"page"}:
        raise ValueError("unsupported catalogue URL parameters")
    page = _page_parameter(params.get("page", "1"))
    checked = urlunsplit(parts._replace(query=urlencode({"page": page})))
    policy.canonicalize(checked, PageType.PAGINATION)
    return urlunsplit(parts._replace(query="")), page


def _listing_url(value: Any, listing_id: str, base: str, policy: SourceUrlPolicy) -> str:
    url = policy.canonicalize(_text(value), PageType.LISTING, base_url=base)
    match = re.fullmatch(r"/adv/([1-9][0-9]*)_[a-z0-9-]+/", urlsplit(url).path)
    if match is None or match[1] != listing_id:
        raise ValueError("catalogue card ID and URL disagree")
    return url


def _labels(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("invalid catalogue labels")
    labels: list[Any] = []
    for label in value:
        if isinstance(label, str):
            labels.append(_text(label))
        else:
            label = _object(label)
            semantic = {
                key: _text(label[key])
                for key in ("text", "title", "label", "name", "type", "value", "code")
                if key in label
            }
            if not semantic:
                raise ValueError("unrecognised catalogue label")
            labels.append(semantic)
    return sorted(labels, key=lambda label: json.dumps(label, sort_keys=True))


def _card(value: Any, base: str, policy: SourceUrlPolicy) -> CatalogueCard:
    advert = _object(value)
    raw_id = advert.get("id")
    if type(raw_id) not in (int, str) or not re.fullmatch(r"[1-9][0-9]*", str(raw_id)):
        raise ValueError("invalid catalogue card ID")
    listing_id = str(raw_id)
    url = _listing_url(advert.get("url"), listing_id, base, policy)
    semantic: dict[str, Any] = {
        key: _text(advert.get(key))
        for key in ("title", "price", "price_without_currency", "currency", "location")
    }
    if not re.fullmatch(r"[A-Z]{3}", semantic["currency"]):
        raise ValueError("invalid catalogue currency")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", semantic["price_without_currency"]):
        raise ValueError("invalid catalogue price")
    features = advert.get("features")
    if not isinstance(features, list):
        raise ValueError("invalid catalogue features")
    semantic["features"] = [_text(_object(feature).get("text")) for feature in features]
    semantic["labels"] = _labels(advert.get("labels"))
    for key in ("description", "start_price", "price_description"):
        semantic[key] = _text(advert.get(key, ""), empty=True)
    for key in ("show_price_from", "has_video", "has_flatplan", "is_new", "in_vip_plus"):
        value = advert.get(key, False)
        if type(value) is not bool:
            raise ValueError("invalid catalogue card flag")
        semantic[key] = value
    if "ad_type" in advert:
        ad_type = _object(advert["ad_type"])
        semantic["ad_type"] = {
            "type": _text(ad_type.get("type")),
            "text": _text(ad_type.get("text"), empty=True),
        }
    # Volatile timestamps and presentation metadata must not trigger re-fetches.
    encoded = json.dumps(semantic, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return CatalogueCard(listing_id, url, hashlib.sha256(encoded.encode("utf-8")).hexdigest())


def _next_page(
    data: dict[str, Any],
    *,
    base: str,
    page: int,
    total: int,
    count: int,
    size: int,
    policy: SourceUrlPolicy,
) -> None:
    if "next_page" not in data:
        raise ValueError("missing authoritative next-page metadata")
    value = data["next_page"]
    if page >= total:
        if value is not None:
            raise ValueError("terminal catalogue has a next page")
        return
    next_url = policy.validate_host(_text(value), base_url=base)
    params = _parameters(next_url)
    if params.keys() - {"page", "rubric", "count", "page_size"}:
        raise ValueError("unexpected next-page query")
    if _page_parameter(params.get("page", "")) != page + 1:
        raise ValueError("nonsequential next catalogue page")
    for name, expected in (("count", count), ("page_size", size)):
        if name in params and _page_parameter(params[name]) != expected:
            raise ValueError("contradictory next-page metadata")
    if "rubric" in params:
        rubric_id = _integer(_object(data.get("rubric")).get("id"))
        if _page_parameter(params["rubric"]) != rubric_id:
            raise ValueError("next page changes catalogue rubric")
    clean = urlunsplit(urlsplit(next_url)._replace(query=urlencode({"page": page + 1})))
    if _catalogue_url(clean, base, policy) != (base, page + 1):
        raise ValueError("next page changes catalogue path")


def _rendered(
    soup: BeautifulSoup,
    cards: tuple[CatalogueCard, ...],
    *,
    base: str,
    page: int,
    total: int,
    policy: SourceUrlPolicy,
) -> None:
    grids = soup.select('[data-component="ListingGridApp"]')
    if len(grids) != 1:
        raise ValueError("missing or ambiguous rendered catalogue grid")
    grid = grids[0]
    rendered: dict[str, str] = {}
    markers = grid.select('[data-marker^="listing-advert_card-advert:"]')
    for marker in markers:
        listing_id = str(marker.get("data-marker")).removeprefix("listing-advert_card-advert:")
        if marker.name != "a":
            raise ValueError("invalid rendered card marker")
        url = _listing_url(marker.get("href"), listing_id, base, policy)
        if listing_id in rendered and rendered[listing_id] != url:
            raise ValueError("conflicting rendered catalogue cards")
        rendered[listing_id] = url
    for card in grid.select('[data-component="BigAdCard"]'):
        if len(card.select('[data-marker^="listing-advert_card-advert:"]')) != 1:
            raise ValueError("partial rendered catalogue card")
    if rendered != {card.listing_id: card.url for card in cards}:
        raise ValueError("rendered cards disagree with the listing query")

    pagers = soup.select('[data-component="PaginationLinks"]')
    if len(pagers) > 1 or (total > 1 and not pagers):
        raise ValueError("missing or ambiguous rendered catalogue pager")
    if not pagers:
        return
    pager = pagers[0]
    current = pager.select('[aria-current="page"]')
    if len(current) != 1 or _anchor(current[0], base, policy) != (base, page):
        raise ValueError("rendered current page disagrees with the request")
    if _page_parameter(current[0].get_text(strip=True)) != page:
        raise ValueError("rendered current page label disagrees with its URL")
    for link in pager.select('[data-marker^="listing-pager-page:"]'):
        number = _page_parameter(str(link.get("data-marker")).rsplit(":", 1)[1])
        if number > max(total, 1) or _anchor(link, base, policy) != (base, number):
            raise ValueError("rendered page link disagrees with catalogue metadata")
    for direction, expected in (("next", page + 1), ("prev", page - 1)):
        links = pager.select(f'[data-marker="listing-pager-{direction}"]')
        required = page < total if direction == "next" else page > 1
        if required:
            if len(links) != 1 or _anchor(links[0], base, policy) != (base, expected):
                raise ValueError("missing or nonsequential rendered pager link")
        elif links:
            raise ValueError("rendered pager contradicts catalogue bounds")


def _anchor(tag: Tag, base: str, policy: SourceUrlPolicy) -> tuple[str, int]:
    if tag.name != "a" or tag.get("aria-disabled") == "true":
        raise ValueError("invalid catalogue pager anchor")
    return _catalogue_url(_text(tag.get("href")), base, policy)


def parse_bazaraki_catalogue(content: bytes, *, url: str, source: SourceConfig) -> CataloguePage:
    try:
        return _parse(content, url=url, source=source)
    except (KeyError, TypeError, UnicodeError, RecursionError, OverflowError) as exc:
        raise ValueError("malformed or incomplete catalogue response") from exc


def _parse(content: bytes, *, url: str, source: SourceConfig) -> CataloguePage:
    if not content or len(content) > source.max_response_bytes:
        raise ValueError("empty or oversized catalogue response")
    policy = SourceUrlPolicy(source)
    base, page = _catalogue_url(url, url, policy)
    soup = BeautifulSoup(content.decode("utf-8"), "html.parser")
    if soup.select('meta[http-equiv="refresh"], meta[id="__next-page-redirect"]'):
        raise ValueError("catalogue redirect response")
    records = _flight(soup)
    route = _object(records.get("0")).get("c")
    if (
        not isinstance(route, list)
        or len(route) < 2
        or route[0] != ""
        or not all(isinstance(part, str) for part in route)
    ):
        raise ValueError("missing current Flight route")
    if _catalogue_url("/".join(route), base, policy) != (base, page):
        raise ValueError("Flight route disagrees with the requested catalogue page")
    for canonical in soup.select('link[rel="canonical"]'):
        canonical_url = policy.validate_host(_text(canonical.get("href")), base_url=base)
        parts = urlsplit(canonical_url)
        if urlunsplit(parts._replace(query="")) != base:
            raise ValueError("canonical catalogue path disagrees with request")
        if parts.query and _catalogue_url(canonical_url, base, policy) != (base, page):
            raise ValueError("canonical catalogue page disagrees with request")

    selected: list[tuple[dict[str, Any], int]] = []
    for record in records.values():
        for query in _queries(record, records):
            key = _resolve(query.get("queryKey"), records)
            if not isinstance(key, list) or key[:3] != ["listing", "list", "en"]:
                continue
            if len(key) < 4 or not isinstance(key[3], str):
                continue
            try:
                identity = _catalogue_url(key[3], base, policy)
            except ValueError:
                continue  # An unrelated query is never catalogue evidence.
            if identity != (base, page):
                continue
            if len(key) != 7 or key[4] is not True or key[6] is not None:
                raise ValueError("unsupported listing query key")
            size = _integer(key[5])
            if "queryHash" in query and _json(_text(query["queryHash"])) != key:
                raise ValueError("listing query hash disagrees with its key")
            state = _object(_resolve(query.get("state"), records))
            if (
                state.get("status") != "success"
                or "error" not in state
                or state["error"] is not None
                or state.get("fetchFailureReason") is not None
            ):
                raise ValueError("listing query is incomplete or failed")
            if state.get("fetchStatus") != "idle" or state.get("isInvalidated", False) is not False:
                raise ValueError("listing query is not settled")
            selected.append((_object(_resolve(state.get("data"), records)), size))
    # JSON distinguishes booleans/floats from integer pagination metadata.
    if not selected or len({json.dumps(item, sort_keys=True) for item in selected}) != 1:
        raise ValueError("missing or contradictory requested listing query")
    data, size = selected[0]
    data_url = _text(data.get("url"))
    data_base, data_page = _catalogue_url(data_url, base, policy)
    if data_base != base or (urlsplit(data_url).query and data_page != page):
        raise ValueError("listing payload belongs to a different catalogue")
    count = _integer(data.get("count"), minimum=0)
    total = _integer(data.get("total_pages"), minimum=0)
    if "page_size" in data and _integer(data["page_size"]) != size:
        raise ValueError("contradictory catalogue page size")
    if "page" in data and _integer(data["page"]) != page:
        raise ValueError("contradictory catalogue current page")
    adverts = data.get("adverts")
    if not isinstance(adverts, list):
        raise ValueError("missing adverts array")
    by_id: dict[str, CatalogueCard] = {}
    for advert in adverts:
        card = _card(advert, base, policy)
        if card.listing_id in by_id and by_id[card.listing_id] != card:
            raise ValueError("conflicting duplicate catalogue card")
        by_id[card.listing_id] = card
    cards = tuple(by_id.values())
    if count == 0:
        if page != 1 or total not in (0, 1) or adverts:
            raise ValueError("contradictory empty catalogue metadata")
    else:
        if total != (count + size - 1) // size or page > total:
            raise ValueError("contradictory catalogue count or total pages")
        if len(cards) != min(size, count - (page - 1) * size):
            raise ValueError("partial catalogue adverts array")
    _next_page(data, base=base, page=page, total=total, count=count, size=size, policy=policy)
    _rendered(soup, cards, base=base, page=page, total=total, policy=policy)
    return CataloguePage(cards=cards, page=page, total_pages=total, count=count)
