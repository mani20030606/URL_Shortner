class ShortenerError(Exception):
    """Base exception for URL shortener domain errors."""


class URLNotFoundError(ShortenerError):
    pass


class URLExpiredError(ShortenerError):
    pass


class AliasAlreadyExistsError(ShortenerError):
    pass


class ReservedAliasError(ShortenerError):
    pass


class InvalidTargetURLError(ShortenerError):
    """Target URL is not allowed (e.g. points back at this service, or a blocked host)."""


class AuthenticationRequiredError(ShortenerError):
    pass


class PermissionDeniedError(ShortenerError):
    pass


class RateLimitExceededError(ShortenerError):
    def __init__(self, message: str, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
