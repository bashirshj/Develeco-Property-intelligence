import ipaddress
import re
from collections.abc import Collection
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.frontier.models import PageType

DEFAULT_TRACKING_PARAMETERS = frozenset(
    {"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid", "ref", "source"}
)


class InvalidUrlError(ValueError):
    pass


class UrlNotAllowedError(ValueError):
    pass


def canonicalize_url(
    url: str,
    *,
    base_url: str | None = None,
    tracking_parameters: Collection[str] = DEFAULT_TRACKING_PARAMETERS,
) -> str:
    absolute = urljoin(base_url, url.strip()) if base_url else url.strip()
    try:
        parts = urlsplit(absolute)
        port = parts.port
    except ValueError as exc:
        raise InvalidUrlError(f"invalid URL: {url}") from exc

    if parts.scheme.lower() not in {"http", "https"}:
        raise InvalidUrlError("only HTTP and HTTPS URLs are supported")
    if parts.username is not None or parts.password is not None:
        raise InvalidUrlError("URLs containing credentials are not supported")
    if parts.hostname is None:
        raise InvalidUrlError("URL must contain a host")

    host = parts.hostname.rstrip(".").lower()
    try:
        host = ipaddress.ip_address(host).compressed
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise InvalidUrlError("URL contains an invalid host") from exc

    display_host = f"[{host}]" if ":" in host else host
    default_port = (parts.scheme.lower() == "http" and port == 80) or (
        parts.scheme.lower() == "https" and port == 443
    )
    netloc = display_host if port is None or default_port else f"{display_host}:{port}"

    path = urlsplit(urljoin(f"{parts.scheme.lower()}://{netloc}", parts.path or "/")).path
    ignored = {name.lower() for name in tracking_parameters}
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in ignored and not key.lower().startswith("utm_")
    ]
    ordered_pairs = sorted(enumerate(query_pairs), key=lambda pair: (pair[1][0], pair[0]))
    query = urlencode([pair for _, pair in ordered_pairs], doseq=True)
    return urlunsplit((parts.scheme.lower(), netloc, path, query, ""))


class SourceUrlPolicy:
    def __init__(self, source: SourceConfig) -> None:
        self._allowed_hosts = frozenset(source.allowed_hosts)
        self._seed_urls = frozenset(canonicalize_url(str(url)) for url in source.seed_urls)
        self._patterns = {
            PageType.LISTING: tuple(re.compile(pattern) for pattern in source.listing_url_patterns),
            PageType.PAGINATION: tuple(
                re.compile(pattern) for pattern in source.pagination_url_patterns
            ),
        }

    def validate_host(self, url: str, *, base_url: str | None = None) -> str:
        canonical = canonicalize_url(url, base_url=base_url)
        host = urlsplit(canonical).hostname
        if host not in self._allowed_hosts:
            raise UrlNotAllowedError(f"host {host!r} is not allowed for this source")
        return canonical

    def canonicalize(self, url: str, page_type: PageType, *, base_url: str | None = None) -> str:
        canonical = self.validate_host(url, base_url=base_url)

        if page_type == PageType.SEED and canonical not in self._seed_urls:
            raise UrlNotAllowedError("URL is not a configured seed")

        patterns = self._patterns.get(page_type)
        if patterns is not None and not any(pattern.fullmatch(canonical) for pattern in patterns):
            raise UrlNotAllowedError(f"URL does not match the {page_type} patterns")
        return canonical
