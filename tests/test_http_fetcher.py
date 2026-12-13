import gzip
from hashlib import sha256
from typing import Any
from uuid import UUID

import httpx
import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.fetching import FetchMetadata, FetchWorkHandler, HttpFetcher
from real_estate_crawler.fetching.errors import (
    FetchError,
    InvalidContentTypeError,
    RawStorageError,
    ResponseTooLargeError,
    RetryableFetchError,
)
from real_estate_crawler.fetching.storage import RawObjectReference
from real_estate_crawler.frontier import PageType, RetryableWorkError, WorkItem

JOB_ID = UUID("00000000-0000-0000-0000-000000000003")
ITEM_URL = "https://example.com/properties/home"


class MemoryRawStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = False

    async def put(self, content: bytes, *, source_id: str, job_id: UUID) -> RawObjectReference:
        if self.fail:
            raise RawStorageError("storage unavailable")
        digest = sha256(content).hexdigest()
        uri = f"memory://{source_id}/{job_id}/{digest}"
        self.objects[uri] = content
        return RawObjectReference(
            uri=uri,
            sha256=digest,
            original_size_bytes=len(content),
            stored_size_bytes=len(content),
        )


class MemoryMetadataStore:
    def __init__(self) -> None:
        self.records: list[FetchMetadata] = []
        self.fail = False

    async def save(self, metadata: FetchMetadata) -> None:
        if self.fail:
            raise RuntimeError("database unavailable")
        self.records.append(metadata)


class AllowAllSafetyChecker:
    def __init__(self) -> None:
        self.urls: list[str] = []

    async def validate(self, url: str) -> None:
        self.urls.append(url)


class RecordingRateLimiter:
    def __init__(self) -> None:
        self.hosts: list[str] = []

    async def wait(self, host: str) -> None:
        self.hosts.append(host)


def make_item() -> WorkItem:
    return WorkItem.create(
        job_id=JOB_ID,
        url=ITEM_URL,
        page_type=PageType.LISTING,
    ).model_copy(update={"attempts": 1})


def make_fetcher(
    source_data: dict[str, Any],
    transport: httpx.MockTransport,
    raw_store: MemoryRawStore | None = None,
    metadata_store: MemoryMetadataStore | None = None,
) -> tuple[
    HttpFetcher,
    MemoryRawStore,
    MemoryMetadataStore,
    RecordingRateLimiter,
    httpx.AsyncClient,
]:
    source_data["max_response_bytes"] = 1024
    raw = raw_store or MemoryRawStore()
    metadata = metadata_store or MemoryMetadataStore()
    limiter = RecordingRateLimiter()
    client = httpx.AsyncClient(transport=transport)
    fetcher = HttpFetcher(
        SourceConfig.model_validate(source_data),
        raw,
        metadata,
        limiter,
        client=client,
        safety_checker=AllowAllSafetyChecker(),
        max_redirects=2,
    )
    return fetcher, raw, metadata, limiter, client


async def test_success_captures_content_and_metadata(source_data: dict[str, Any]) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["user-agent"] == "RealEstateCrawler/0.1"
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=b"<html>ok</html>",
        )

    fetcher, raw, metadata, limiter, client = make_fetcher(
        source_data,
        httpx.MockTransport(respond),
    )
    result = await fetcher.fetch(make_item())
    await client.aclose()

    assert result.content == b"<html>ok</html>"
    assert result.metadata.status_code == 200
    assert result.metadata.content_type == "text/html"
    assert result.metadata.content_sha256 == sha256(result.content).hexdigest()
    assert result.metadata.raw_object_reference in raw.objects
    assert result.metadata.error_type is None
    assert metadata.records == [result.metadata]
    assert limiter.hosts == ["example.com"]


@pytest.mark.parametrize("source_id", ["altia", "example"])
@pytest.mark.parametrize("page_type", [PageType.SEED, PageType.PAGINATION, PageType.LISTING])
async def test_ajax_header_is_limited_to_altia_catalogues(
    source_data: dict[str, Any], source_id: str, page_type: PageType
) -> None:
    source_data.update(
        id=source_id,
        seed_urls=[ITEM_URL],
        pagination_url_patterns=[r"^https://example\.com/properties/home$"],
    )

    def respond(request: httpx.Request) -> httpx.Response:
        expected = (
            "XMLHttpRequest" if source_id == "altia" and page_type != PageType.LISTING else None
        )
        assert request.headers.get("X-Requested-With") == expected
        assert request.headers["User-Agent"] == "RealEstateCrawler/0.1"
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"ok")

    fetcher, raw, metadata, limiter, client = make_fetcher(
        source_data, httpx.MockTransport(respond)
    )
    try:
        result = await fetcher.fetch(
            WorkItem.create(job_id=JOB_ID, url=ITEM_URL, page_type=page_type)
        )
    finally:
        await client.aclose()
    assert result.metadata.raw_object_reference in raw.objects
    assert metadata.records == [result.metadata]
    assert limiter.hosts == ["example.com"]


async def test_redirects_are_followed_and_recorded(source_data: dict[str, Any]) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/properties/home":
            return httpx.Response(302, headers={"location": "/properties/canonical"})
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"canonical")

    fetcher, _, metadata, _, client = make_fetcher(source_data, httpx.MockTransport(respond))
    result = await fetcher.fetch(make_item())
    await client.aclose()

    assert result.content == b"canonical"
    assert result.metadata.final_url == "https://example.com/properties/canonical"
    assert result.metadata.redirect_chain == ("https://example.com/properties/canonical",)
    assert metadata.records[0].status_code == 200


async def test_redirect_to_unlisted_host_is_rejected(source_data: dict[str, Any]) -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(302, headers={"location": "https://other.example/home"})
    )
    fetcher, raw, metadata, _, client = make_fetcher(source_data, transport)

    with pytest.raises(FetchError, match="not allowed"):
        await fetcher.fetch(make_item())
    await client.aclose()

    assert raw.objects == {}
    assert metadata.records[0].error_type == "FetchError"


async def test_response_over_byte_limit_is_rejected(source_data: dict[str, Any]) -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"x" * 1025,
        )
    )
    fetcher, raw, metadata, _, client = make_fetcher(source_data, transport)

    with pytest.raises(ResponseTooLargeError):
        await fetcher.fetch(make_item())
    await client.aclose()

    assert raw.objects == {}
    assert metadata.records[0].status_code == 200


async def test_unsupported_content_type_is_rejected(source_data: dict[str, Any]) -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"content-type": "image/png"}, content=b"image")
    )
    fetcher, _, metadata, _, client = make_fetcher(source_data, transport)

    with pytest.raises(InvalidContentTypeError):
        await fetcher.fetch(make_item())
    await client.aclose()

    assert metadata.records[0].content_type == "image/png"


async def test_challenge_page_stops_further_requests(source_data: dict[str, Any]) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html>Verify you are not a robot</html>",
        )

    fetcher, _, metadata, _, client = make_fetcher(source_data, httpx.MockTransport(respond))

    with pytest.raises(FetchError, match="bot-verification challenge"):
        await fetcher.fetch(make_item())
    with pytest.raises(FetchError, match="bot-verification challenge"):
        await fetcher.fetch(make_item())
    await client.aclose()

    assert calls == ["/properties/home"]
    assert metadata.records[0].error_type == "FetchError"
    assert metadata.records[1].status_code is None


async def test_refused_access_stops_further_requests(source_data: dict[str, Any]) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            403,
            headers={"content-type": "text/html"},
            content=b"<html>Sorry, you have been blocked</html>",
        )

    fetcher, _, metadata, _, client = make_fetcher(source_data, httpx.MockTransport(respond))

    with pytest.raises(FetchError, match="refused access with HTTP 403"):
        await fetcher.fetch(make_item())
    with pytest.raises(FetchError, match="refused access with HTTP 403"):
        await fetcher.fetch(make_item())
    await client.aclose()

    assert fetcher.blocked_reason is not None
    assert calls == ["/properties/home"]
    assert metadata.records[0].status_code == 403
    assert metadata.records[0].error_type == "FetchError"
    assert metadata.records[1].status_code is None


async def test_retryable_status_preserves_raw_body_and_retry_after(
    source_data: dict[str, Any],
) -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            503,
            headers={"content-type": "text/html", "retry-after": "7"},
            content=b"temporarily unavailable",
        )
    )
    fetcher, _, metadata, _, client = make_fetcher(source_data, transport)

    with pytest.raises(RetryableWorkError) as caught:
        await FetchWorkHandler(fetcher)(make_item())
    await client.aclose()

    assert caught.value.retry_after_seconds == 7
    assert metadata.records[0].raw_object_reference is not None
    assert metadata.records[0].error_type == "RetryableFetchError"


@pytest.mark.parametrize("status", [521, 522, 523, 524])
async def test_cloudflare_origin_failures_are_retryable(
    source_data: dict[str, Any], status: int
) -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            status, headers={"content-type": "text/html"}, content=b"origin unreachable"
        )
    )
    fetcher, _, metadata, _, client = make_fetcher(source_data, transport)

    with pytest.raises(RetryableFetchError):
        await fetcher.fetch(make_item())
    await client.aclose()

    assert metadata.records[0].status_code == status
    assert fetcher.blocked_reason is None


async def test_wire_bytes_measure_the_compressed_transfer(source_data: dict[str, Any]) -> None:
    body = b"<html>" + b"padding" * 50 + b"</html>"
    compressed = gzip.compress(body, mtime=0)
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "text/html", "content-encoding": "gzip"},
            stream=httpx.ByteStream(compressed),
        )
    )
    fetcher, _, metadata, _, client = make_fetcher(source_data, transport)

    result = await fetcher.fetch(make_item())
    await client.aclose()

    assert result.content == body
    assert result.metadata.wire_bytes == len(compressed)
    assert result.metadata.size_bytes == len(body)
    assert metadata.records[0].wire_bytes == len(compressed)


async def test_transport_timeout_is_retryable(source_data: dict[str, Any]) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    fetcher, _, metadata, _, client = make_fetcher(source_data, httpx.MockTransport(respond))

    with pytest.raises(RetryableFetchError, match="transport failure"):
        await fetcher.fetch(make_item())
    await client.aclose()

    assert metadata.records[0].status_code is None


async def test_raw_storage_failure_is_retryable(source_data: dict[str, Any]) -> None:
    raw = MemoryRawStore()
    raw.fail = True
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"content-type": "text/html"}, content=b"ok")
    )
    fetcher, _, metadata, _, client = make_fetcher(
        source_data,
        transport,
        raw_store=raw,
    )

    with pytest.raises(RetryableFetchError, match="storage unavailable"):
        await fetcher.fetch(make_item())
    await client.aclose()

    assert metadata.records[0].error_type == "RetryableFetchError"


async def test_metadata_storage_failure_is_retryable(source_data: dict[str, Any]) -> None:
    metadata = MemoryMetadataStore()
    metadata.fail = True
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"content-type": "text/html"}, content=b"ok")
    )
    fetcher, _, _, _, client = make_fetcher(
        source_data,
        transport,
        metadata_store=metadata,
    )

    with pytest.raises(RetryableFetchError, match="could not persist"):
        await fetcher.fetch(make_item())
    await client.aclose()
