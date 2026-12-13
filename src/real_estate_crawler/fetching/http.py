import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.fetching.errors import (
    FetchError,
    InvalidContentTypeError,
    RawStorageError,
    ResponseTooLargeError,
    RetryableFetchError,
    TooManyRedirectsError,
)
from real_estate_crawler.fetching.models import FetchMetadata, FetchMetadataStore, FetchResult
from real_estate_crawler.fetching.rate_limit import HostRateLimiter
from real_estate_crawler.fetching.safety import PublicUrlSafetyChecker, UrlSafetyChecker
from real_estate_crawler.fetching.storage import RawObjectReference, RawResponseStore
from real_estate_crawler.frontier import (
    InvalidUrlError,
    PageType,
    SourceUrlPolicy,
    UrlNotAllowedError,
    WorkItem,
)

_RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504, 521, 522, 523, 524}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_CHALLENGE_MARKERS = (
    b"verify you are not a robot",
    b"unusual activity from your device",
    b"checking your browser",
    b"just a moment...",
)
_CHALLENGE_SCAN_BYTES = 200_000
# A verification page asks us to prove we are human; a denial page refuses us outright.
# Both must stop the crawl, but only the first was detected until bazaraki's 403 went
# unclassified for 33 days and the loop retried it on every pass.
_DENIAL_STATUSES = {401, 403}
_HTML_TYPES = {"text/html", "application/xhtml+xml"}


@dataclass
class _FetchState:
    requested_url: str
    final_url: str
    redirect_chain: list[str] = field(default_factory=list)
    status_code: int | None = None
    content_type: str | None = None
    raw_object: RawObjectReference | None = None
    wire_bytes: int | None = None


@dataclass(frozen=True)
class _Payload:
    content: bytes
    retry_after_seconds: float | None


class HttpFetcher:
    def __init__(
        self,
        source: SourceConfig,
        raw_store: RawResponseStore,
        metadata_store: FetchMetadataStore,
        rate_limiter: HostRateLimiter,
        *,
        client: httpx.AsyncClient | None = None,
        safety_checker: UrlSafetyChecker | None = None,
        max_redirects: int = 5,
    ) -> None:
        if max_redirects < 0:
            raise ValueError("max_redirects cannot be negative")
        self._source = source
        self._raw_store = raw_store
        self._metadata_store = metadata_store
        self._rate_limiter = rate_limiter
        self._policy = SourceUrlPolicy(source)
        self._safety_checker = safety_checker or PublicUrlSafetyChecker()
        self._max_redirects = max_redirects
        self._semaphore = asyncio.Semaphore(source.concurrency)
        self._blocked_reason: str | None = None
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(connect=10, read=30, write=10, pool=10),
            # Host NO_PROXY entries like "[::1]" break httpx URLPattern parsing;
            # the crawler always connects directly, so ignore environment proxies.
            trust_env=False,
        )

    @property
    def blocked_reason(self) -> str | None:
        return self._blocked_reason

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def fetch(self, item: WorkItem) -> FetchResult:
        started = time.monotonic()
        state = _FetchState(requested_url=item.url, final_url=item.url)
        try:
            if self._blocked_reason is not None:
                raise FetchError(self._blocked_reason)
            payload = await self._request(item, state)
            state.raw_object = await self._raw_store.put(
                payload.content,
                source_id=self._source.id,
                job_id=item.job_id,
            )
            if state.content_type in _HTML_TYPES and _is_challenge(payload.content):
                # Never work around a verification page; stop asking this source.
                self._blocked_reason = (
                    "source served a bot-verification challenge; "
                    "remaining URLs in this crawl were not requested"
                )
                raise FetchError(self._blocked_reason)
            if state.status_code in _DENIAL_STATUSES:
                self._blocked_reason = (
                    f"source refused access with HTTP {state.status_code}; "
                    "remaining URLs in this crawl were not requested"
                )
                raise FetchError(self._blocked_reason)
            if state.status_code in _RETRYABLE_STATUSES:
                raise RetryableFetchError(
                    f"retryable HTTP status {state.status_code}",
                    retry_after_seconds=payload.retry_after_seconds,
                )
            if state.status_code is None or not 200 <= state.status_code < 300:
                raise FetchError(f"unsuccessful HTTP status {state.status_code}")
        except FetchError as exc:
            await self._save_metadata(self._metadata(item, state, started, exc))
            raise
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            transport_error = RetryableFetchError(f"transient HTTP transport failure: {exc}")
            await self._save_metadata(self._metadata(item, state, started, transport_error))
            raise transport_error from exc
        except RawStorageError as exc:
            storage_error = RetryableFetchError(str(exc))
            await self._save_metadata(self._metadata(item, state, started, storage_error))
            raise storage_error from exc
        except (InvalidUrlError, UrlNotAllowedError) as exc:
            url_error = FetchError(str(exc))
            await self._save_metadata(self._metadata(item, state, started, url_error))
            raise url_error from exc
        except httpx.HTTPError as exc:
            http_error = FetchError(f"HTTP transport failure: {exc}")
            await self._save_metadata(self._metadata(item, state, started, http_error))
            raise http_error from exc

        metadata = self._metadata(item, state, started)
        await self._save_metadata(metadata)
        return FetchResult(metadata=metadata, content=payload.content)

    async def _request(self, item: WorkItem, state: _FetchState) -> _Payload:
        current_url = self._policy.canonicalize(item.url, item.page_type)
        state.requested_url = current_url

        for redirect_count in range(self._max_redirects + 1):
            state.final_url = current_url
            await self._safety_checker.validate(current_url)
            host = urlsplit(current_url).hostname
            if host is None:
                raise FetchError("URL must contain a host")
            await self._rate_limiter.wait(host)
            headers = {
                "User-Agent": self._source.user_agent,
                "Accept": ", ".join(self._source.allowed_content_types),
            }
            if self._source.id == "altia" and item.page_type in {
                PageType.SEED,
                PageType.PAGINATION,
            }:
                headers["X-Requested-With"] = "XMLHttpRequest"
            request = self._client.build_request("GET", current_url, headers=headers)
            async with self._semaphore:
                response = await self._client.send(request, stream=True)
                try:
                    state.status_code = response.status_code
                    location = response.headers.get("location")
                    if response.status_code in _REDIRECT_STATUSES and location:
                        if redirect_count >= self._max_redirects:
                            raise TooManyRedirectsError("maximum redirect count exceeded")
                        current_url = self._policy.validate_host(
                            location,
                            base_url=current_url,
                        )
                        state.redirect_chain.append(current_url)
                        continue

                    state.content_type = _content_type(response)
                    if state.content_type not in self._source.allowed_content_types:
                        raise InvalidContentTypeError(
                            f"unsupported content type: {state.content_type}"
                        )
                    content = await self._read_body(response)
                    state.wire_bytes = response.num_bytes_downloaded
                    return _Payload(
                        content=content,
                        retry_after_seconds=_retry_after_seconds(
                            response.headers.get("retry-after")
                        ),
                    )
                finally:
                    await response.aclose()

        raise TooManyRedirectsError("maximum redirect count exceeded")

    async def _read_body(self, response: httpx.Response) -> bytes:
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > self._source.max_response_bytes:
                raise ResponseTooLargeError(
                    f"response exceeds {self._source.max_response_bytes} bytes"
                )
            body.extend(chunk)
        return bytes(body)

    def _metadata(
        self,
        item: WorkItem,
        state: _FetchState,
        started: float,
        error: Exception | None = None,
    ) -> FetchMetadata:
        raw = state.raw_object
        return FetchMetadata(
            source_id=self._source.id,
            job_id=item.job_id,
            work_item_id=item.id,
            requested_url=state.requested_url,
            final_url=state.final_url,
            attempt=item.attempts,
            fetched_at=datetime.now(UTC),
            duration_ms=int((time.monotonic() - started) * 1000),
            redirect_chain=tuple(state.redirect_chain),
            status_code=state.status_code,
            content_type=state.content_type,
            content_sha256=raw.sha256 if raw else None,
            size_bytes=raw.original_size_bytes if raw else None,
            stored_size_bytes=raw.stored_size_bytes if raw else None,
            wire_bytes=state.wire_bytes,
            raw_object_reference=raw.uri if raw else None,
            error_type=type(error).__name__ if error else None,
            error_detail=str(error)[:2000] if error else None,
        )

    async def _save_metadata(self, metadata: FetchMetadata) -> None:
        try:
            await self._metadata_store.save(metadata)
        except Exception as exc:
            raise RetryableFetchError(f"could not persist fetch metadata: {exc}") from exc


def _content_type(response: httpx.Response) -> str | None:
    value = response.headers.get("content-type")
    return value.split(";", 1)[0].strip().lower() if value else None


def _is_challenge(content: bytes) -> bool:
    sample = content[:_CHALLENGE_SCAN_BYTES].lower()
    return any(marker in sample for marker in _CHALLENGE_MARKERS)


def _retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return max(0.0, (parsed - datetime.now(UTC)).total_seconds())
