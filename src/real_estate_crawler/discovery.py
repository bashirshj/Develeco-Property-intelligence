from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.frontier import (
    InvalidUrlError,
    PageType,
    SourceUrlPolicy,
    UrlNotAllowedError,
)

_PAGE_PARAMETERS = frozenset({"page", "p", "pg"})


@dataclass(frozen=True)
class DiscoveredLink:
    url: str
    page_type: PageType


class PageDiscovery:
    def __init__(self, source: SourceConfig) -> None:
        self._policy = SourceUrlPolicy(source)
        self._max_pagination_links = source.max_pagination_links_per_page

    def discover(
        self,
        *,
        url: str,
        page_type: PageType,
        content: bytes,
    ) -> tuple[DiscoveredLink, ...]:
        if page_type == PageType.LISTING:
            return ()
        if page_type == PageType.SITEMAP:
            return self._discover_sitemap(url, content)
        return self._discover_html(url, content)

    def _discover_html(self, url: str, content: bytes) -> tuple[DiscoveredLink, ...]:
        soup = BeautifulSoup(content, "html.parser")
        listings: list[DiscoveredLink] = []
        pagination: list[DiscoveredLink] = []
        seen: set[str] = set()
        for anchor in soup.find_all("a", href=True):
            href = anchor.get("href")
            if not isinstance(href, str):
                continue
            discovered = self._classify(href, base_url=url)
            if discovered is None or discovered.url in seen:
                continue
            seen.add(discovered.url)
            # Listings get first claim on the crawl budget; pagination is capped so
            # catalogue pages that expose every page number cannot crowd them out.
            target = listings if discovered.page_type == PageType.LISTING else pagination
            target.append(discovered)
        ordered = self._paginate_forward(pagination, page_number(url))
        return (*listings, *ordered[: self._max_pagination_links])

    @staticmethod
    def _paginate_forward(
        links: list[DiscoveredLink], current_page: int | None
    ) -> list[DiscoveredLink]:
        # Catalogues that print every page number would otherwise keep offering the
        # same first pages; walk forward from the page being read instead.
        numbered: list[tuple[int, DiscoveredLink]] = []
        unnumbered: list[DiscoveredLink] = []
        for link in links:
            page = page_number(link.url)
            if page is None:
                unnumbered.append(link)
            else:
                numbered.append((page, link))
        if current_page is None:
            numbered.sort(key=lambda pair: pair[0])
            return [link for _, link in numbered] + unnumbered
        forward = sorted(
            (pair for pair in numbered if pair[0] > current_page), key=lambda pair: pair[0]
        )
        return [link for _, link in forward]

    def _discover_sitemap(self, url: str, content: bytes) -> tuple[DiscoveredLink, ...]:
        root = ElementTree.fromstring(content)
        root_type = _local_name(root.tag)
        if root_type not in {"sitemapindex", "urlset"}:
            raise ValueError(f"unsupported sitemap root element: {root_type}")

        links: dict[str, DiscoveredLink] = {}
        entry_type = "sitemap" if root_type == "sitemapindex" else "url"
        for entry in root:
            if _local_name(entry.tag) != entry_type:
                continue
            location = next(
                (
                    child.text.strip()
                    for child in entry
                    if _local_name(child.tag) == "loc" and child.text and child.text.strip()
                ),
                None,
            )
            if location is None:
                continue
            if root_type == "sitemapindex":
                discovered = self._sitemap_link(location, url)
            else:
                discovered = self._classify(location, base_url=url)
            if discovered is not None:
                links.setdefault(discovered.url, discovered)
        return tuple(links.values())

    def _sitemap_link(self, url: str, base_url: str) -> DiscoveredLink | None:
        try:
            canonical = self._policy.validate_host(url, base_url=base_url)
        except (InvalidUrlError, UrlNotAllowedError):
            return None
        return DiscoveredLink(url=canonical, page_type=PageType.SITEMAP)

    def _classify(self, url: str, *, base_url: str) -> DiscoveredLink | None:
        for page_type in (PageType.LISTING, PageType.PAGINATION):
            try:
                canonical = self._policy.canonicalize(url, page_type, base_url=base_url)
            except (InvalidUrlError, UrlNotAllowedError):
                continue
            return DiscoveredLink(url=canonical, page_type=page_type)
        return None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def page_number(url: str) -> int | None:
    for name, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if name.lower() in _PAGE_PARAMETERS and value.isdigit():
            return int(value)
    return None
