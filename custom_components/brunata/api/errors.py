"""The error types the API package raises."""

from __future__ import annotations

import re

# An email address, also with a percent-encoded @.
_EMAIL_RE = re.compile(r"""[^\s"'<>(),;:/?&=]+(?:@|%40)[^\s"'<>(),;:/?&=]+""", re.IGNORECASE)


def redact_email(text: str) -> str:
    """Replace every email address in a text."""
    return _EMAIL_RE.sub("**REDACTED**", text)


class BrunataError(Exception):
    """Base class for every error this package raises.

    The message can quote Brunata's own text and reaches the log and the
    diagnostics download, so an email address in it is removed here.
    """

    def __init__(self, message: str = "") -> None:
        super().__init__(redact_email(message))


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
