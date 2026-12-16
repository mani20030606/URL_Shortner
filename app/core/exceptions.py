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