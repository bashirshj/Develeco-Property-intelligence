import pytest

from real_estate_crawler.fetching import PublicUrlSafetyChecker
from real_estate_crawler.fetching.errors import UrlSafetyError


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/listing",
        "http://10.0.0.4/listing",
        "http://169.254.169.254/listing",
        "http://[::1]/listing",
    ],
)
async def test_non_public_ip_addresses_are_rejected(url: str) -> None:
    with pytest.raises(UrlSafetyError, match="non-public"):
        await PublicUrlSafetyChecker().validate(url)


async def test_public_ip_address_is_accepted() -> None:
    await PublicUrlSafetyChecker().validate("https://8.8.8.8/listing")
