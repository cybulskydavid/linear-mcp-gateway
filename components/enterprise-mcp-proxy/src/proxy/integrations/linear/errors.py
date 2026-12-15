"""Exceptions raised by the Linear adapters."""

from __future__ import annotations


class IssueLookupUnsupported(Exception):
    """The adapter cannot look up an issue for reconciliation."""


class LinearIssueIdMismatch(RuntimeError):
    """Linear reported creation but returned a different UUID from the one requested."""


class LinearGraphQLResponseError(RuntimeError):
    """Linear returned GraphQL errors or an unusable result."""

    def __init__(self, payload: object) -> None:
        super().__init__("Linear returned an unsuccessful GraphQL response")
        self.payload = payload


class LinearUnavailable(Exception):
    """Linear cannot be called right now, and nothing it was sent was acted on.

    An adapter raises this only when it is certain. A creation that fails this way is tried again,
    so a failure that leaves any doubt must be raised as something else.
    """


class LinearRefusedCredential(LinearUnavailable):
    """Linear refused the gateway's credential, which it checks before it reads a request."""


class LinearRateLimited(LinearUnavailable):
    """Linear's rate limiter refused the request, which it does before carrying it out."""

    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__()
        # Seconds, as Linear asked for, or None if it did not say.
        self.retry_after = retry_after


class LinearIssueNotFound(Exception):
    """Linear answered that it has no such issue that this credential may see.

    It does not say whether there is one the credential may not see, so this is no proof that an
    issue was never created. Raised for that answer alone: a lookup that failed in any other way
    must be raised as something else.
    """

    def __init__(self) -> None:
        super().__init__("Linear has no such issue")
