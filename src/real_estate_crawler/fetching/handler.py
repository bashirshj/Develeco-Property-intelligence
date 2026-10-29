from real_estate_crawler.fetching.errors import RetryableFetchError
from real_estate_crawler.fetching.http import HttpFetcher
from real_estate_crawler.frontier import RetryableWorkError, WorkItem


class FetchWorkHandler:
    def __init__(self, fetcher: HttpFetcher) -> None:
        self._fetcher = fetcher

    async def __call__(self, item: WorkItem) -> None:
        try:
            await self._fetcher.fetch(item)
        except RetryableFetchError as exc:
            raise RetryableWorkError(
                str(exc),
                retry_after_seconds=exc.retry_after_seconds,
            ) from exc
