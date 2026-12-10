"""What an integration's failure means to the core, whichever service it is.

A kind of operation raises these from `ready` and `execute`, translated from its integration's own
errors. Only these three say that the call certainly acted on nothing, so that the operation may be
tried again; any other failure leaves its outcome unknown.
"""

from __future__ import annotations


class IntegrationUnavailable(Exception):
    """The integration cannot be called right now, and nothing it was sent was acted on."""


class IntegrationCredentialRefused(IntegrationUnavailable):
    """The integration refused the gateway's credential before it read the request."""


class IntegrationBusy(IntegrationUnavailable):
    """The integration's rate limiter refused the request before carrying it out."""

    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__()
        # Seconds, as the integration asked for, or None if it did not say.
        self.retry_after = retry_after


class LookupUnsupported(Exception):
    """The integration's client cannot look up what an operation made, so nothing can be settled
    against it."""
