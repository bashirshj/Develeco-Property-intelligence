from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from fakeredis.aioredis import FakeRedis


@dataclass
class FakeClock:
    now: float = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def redis_client() -> AsyncIterator[FakeRedis]:
    client = FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def source_data() -> dict[str, Any]:
    return {
        "id": "example",
        "enabled": True,
        "allowed_hosts": ["Example.COM."],
        "seed_urls": ["https://example.com/properties"],
        "sitemap_urls": [],
        "listing_url_patterns": [r"^https://example\.com/properties/[a-z0-9-]+$"],
        "enabled_parsers": ["example_json_ld"],
        "required_fields": ["source_listing_id", "canonical_url", "price", "currency"],
    }
