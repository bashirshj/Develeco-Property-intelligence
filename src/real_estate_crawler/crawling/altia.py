import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.discovery import DiscoveredLink, PageDiscovery
from real_estate_crawler.frontier import PageType
from real_estate_crawler.parsing.altia import (
    _UNAVAILABLE,
    _asking_price,
    _category,
    _identity,
    _one,
    _Rejected,
    _text,
    _visible_soup,
)

_FILTERS = [
    ("availability_status[]", "x_available"),
    ("main_category", "buy"),
    ("type[]", "x_apartment"),
    ("type[]", "x_house"),
    ("type[]", "x_plot"),
    ("type[]", "x_field"),
    ("view", "list"),
]


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key in Altia response")
        result[key] = value
    return result


def _constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _top(soup: BeautifulSoup, selector: str) -> list[Tag]:
    return [tag for tag in soup.select(selector) if tag.parent is soup]


class AltiaDiscovery(PageDiscovery):
    def __init__(self, source: SourceConfig) -> None:
        super().__init__(source)
        self._max_response_bytes = source.max_response_bytes

    def discover(
        self,
        *,
        url: str,
        page_type: PageType,
        content: bytes,
    ) -> tuple[DiscoveredLink, ...]:
        if page_type == PageType.LISTING:
            return ()
        if page_type not in {PageType.SEED, PageType.PAGINATION}:
            raise ValueError("Altia discovery only supports the filtered AJAX catalogue")
        if not content or len(content) > self._max_response_bytes:
            raise ValueError("empty or oversized Altia catalogue")
        try:
            return self._catalogue(url, page_type, content)
        except (UnicodeError, RecursionError, OverflowError) as exc:
            raise ValueError("invalid Altia catalogue encoding or structure") from exc

    def _catalogue(
        self,
        url: str,
        page_type: PageType,
        content: bytes,
    ) -> tuple[DiscoveredLink, ...]:
        canonical = self._policy.canonicalize(url, page_type)
        parts = urlsplit(canonical)
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
        pages = [value for key, value in pairs if key == "p"]
        if (
            parts.scheme != "https"
            or parts.netloc != "www.altia.com.cy"
            or parts.path != "/properties"
            or urlsplit(url).fragment
            or [pair for pair in pairs if pair[0] != "p"] != _FILTERS
            or len(pages) != 1
            or re.fullmatch(r"[1-9][0-9]*", pages[0]) is None
        ):
            raise ValueError("not the verified available-sale filtered catalogue URL")
        page = int(pages[0])
        payload = json.loads(
            content.decode("utf-8"),
            object_pairs_hook=_object,
            parse_constant=_constant,
        )
        if (
            not isinstance(payload, dict)
            or payload.keys() - {"html", "data"}
            or not isinstance(payload.get("html"), str)
            or not payload["html"].strip()
        ):
            raise ValueError("expected an Altia JSON object containing catalogue html")
        # Map records are not rendered cards and do not carry trustworthy classifications.
        soup = _visible_soup(payload["html"])
        if soup.select("html, head, body, form, meta[http-equiv=refresh]"):
            raise ValueError("HTML shell or redirect instead of an AJAX catalogue fragment")
        titles, grids, pagers = (
            _top(soup, selector)
            for selector in (
                ".title",
                ".properties-overview",
                ".paging",
            )
        )
        if len(titles) != 1 or len(grids) != 1 or len(pagers) > 1:
            raise ValueError("missing or ambiguous catalogue structure")
        if _text(_one(titles[0], ".row > h1", "catalogue")) != "Properties for sale":
            raise ValueError("catalogue is not explicitly for sale")
        count_match = re.fullmatch(
            r"(0|[1-9][0-9]*) properties",
            _text(_one(titles[0], ".row > .info", "catalogue")),
        )
        if count_match is None:
            raise ValueError("missing or invalid catalogue result count")
        count = int(count_match[1])
        grid = grids[0]
        items = grid.select(":scope > .item")
        if len(grid.find_all(recursive=False)) != len(items):
            raise ValueError("unrecognized catalogue grid children")
        if not count:
            # Without a captured empty-state schema, accept only an explicit zero and empty grid.
            if page != 1 or items or pagers:
                raise ValueError("contradictory zero-results catalogue")
            return ()
        expected = min(8, count - (page - 1) * 8)
        if expected <= 0 or len(items) != expected:
            raise ValueError("partial catalogue or contradictory result count/page")
        links: list[DiscoveredLink] = []
        seen: dict[str, str] = {}
        for item in items:
            box = _one(item, ":scope > .box", "catalogue")
            anchor = _one(box, ":scope > a.whole[href]", "canonical_url")
            href = str(anchor.get("href", ""))
            absolute = f"https://www.altia.com.cy{href}" if href.startswith("/") else href
            listing_id = _identity(absolute)
            listing_url = self._policy.canonicalize(absolute, PageType.LISTING)
            reference = _text(_one(box, ".details > .specifications > .reference", "reference"))
            if reference != f"#{listing_id}" or any(
                tag.get("data-ref") != listing_id for tag in box.select(".favorite[data-ref]")
            ):
                raise ValueError("catalogue identity and URL disagree")
            if listing_id in seen:
                raise ValueError("duplicate catalogue property identity")
            seen[listing_id] = listing_url
            title = _text(_one(box, ".details > .headline > h3", "name"))
            if any(_UNAVAILABLE.search(_text(tag)) for tag in box.select(".tags .tag")):
                continue
            try:
                _category(title)
                _asking_price(_one(box, ":scope > .details > .top", "price"))
            except _Rejected as exc:
                # A card whose title names no property type would be rejected by the
                # parser too; one odd card must not abort the rest of the catalogue.
                if exc.code in {"excluded_listing", "not_listing"}:
                    continue
                raise
            links.append(DiscoveredLink(listing_url, PageType.LISTING))
        total = (count + 7) // 8
        if not pagers:
            if total != 1:
                raise ValueError("missing catalogue pagination")
            return tuple(links)
        pager = pagers[0]
        active = _one(pager, ":scope > a.active[data-page]", "pagination")
        if active.get("data-page") != str(page) or _text(active) != str(page):
            raise ValueError("active page disagrees with requested page")
        observed: set[int] = set()
        for anchor in pager.select(":scope > a"):
            number = str(anchor.get("data-page", ""))
            if re.fullmatch(r"[1-9][0-9]*", number) is None or not 1 <= int(number) <= total:
                raise ValueError("invalid or contradictory pagination number")
            if (
                anchor.get("href") != f"javascript:;{number}"
                or anchor.get("aria-label") != f"Page {number}"
                or (_text(anchor) not in {"", "...", number})
            ):
                raise ValueError("pagination label or href disagrees with data-page")
            observed.add(int(number))
        if page < total:
            if page + 1 not in observed:
                raise ValueError("missing observed next-forward page")
            if self._max_pagination_links > 0:
                query = urlencode(
                    [(key, str(page + 1) if key == "p" else val) for key, val in pairs]
                )
                next_url = self._policy.canonicalize(
                    urlunsplit(parts._replace(query=query)),
                    PageType.PAGINATION,
                )
                links.append(DiscoveredLink(next_url, PageType.PAGINATION))
        return tuple(links)
