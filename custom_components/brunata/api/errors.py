"""The error types the API package raises."""

from __future__ import annotations


class BrunataError(Exception):
    """Base class for every error this package raises."""


class BrunataAuthError(BrunataError):
    """Credentials were rejected. The user has to re-authenticate."""


class BrunataConnectionError(BrunataError):
    """The server could not be reached. Worth retrying later."""


class BrunataApiError(BrunataError):
    """The server answered, but not with something usable.

    `status` is the HTTP status when there was one. `retry_after` is set only
    for 429: the seconds Brunata asked us to wait, or None if it did not say.
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
