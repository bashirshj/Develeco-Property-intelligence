import asyncio
import ipaddress
import socket
from typing import Protocol
from urllib.parse import urlsplit

from real_estate_crawler.fetching.errors import DnsResolutionError, UrlSafetyError
from real_estate_crawler.frontier import InvalidUrlError, canonicalize_url


class UrlSafetyChecker(Protocol):
    async def validate(self, url: str) -> None: ...


class PublicUrlSafetyChecker:
    async def validate(self, url: str) -> None:
        try:
            canonical = canonicalize_url(url)
        except InvalidUrlError as exc:
            raise UrlSafetyError(str(exc)) from exc

        parts = urlsplit(canonical)
        host = parts.hostname
        if host is None:
            raise UrlSafetyError("URL must contain a host")
        port = parts.port or (443 if parts.scheme == "https" else 80)

        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            addresses = await self._resolve(host, port)

        for address in addresses:
            if not address.is_global:
                raise UrlSafetyError(f"non-public destination address is not allowed: {address}")

    async def _resolve(
        self, host: str, port: int
    ) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
        try:
            results = await asyncio.to_thread(
                socket.getaddrinfo,
                host,
                port,
                0,
                socket.SOCK_STREAM,
            )
        except socket.gaierror as exc:
            raise DnsResolutionError(f"could not resolve {host}: {exc}") from exc

        addresses = {ipaddress.ip_address(result[4][0]) for result in results}
        if not addresses:
            raise DnsResolutionError(f"could not resolve {host}")
        return list(addresses)
