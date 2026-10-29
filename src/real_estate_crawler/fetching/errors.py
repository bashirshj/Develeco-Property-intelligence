class FetchError(RuntimeError):
    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class RetryableFetchError(FetchError):
    pass


class UrlSafetyError(FetchError):
    pass


class DnsResolutionError(RetryableFetchError):
    pass


class InvalidContentTypeError(FetchError):
    pass


class ResponseTooLargeError(FetchError):
    pass


class TooManyRedirectsError(FetchError):
    pass


class RawStorageError(RuntimeError):
    pass
