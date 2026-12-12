"""What an integration's failure means to the core, whichever service it is.

A kind of operation raises these from `ready` and `execute`, translated from its integration's own
errors. Only these three say that the call certainly acted on nothing, so that the operation may be
tried again; any other failure leaves its outcome unknown.

A refusal of the gateway's credential or a rate limit holds every call to the integration for a
while, whoever makes it: `IntegrationHold` keeps that wait.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from proxy.persistence import ProxyStore

# The refusals that hold an integration, as its hold is stored.
RATE_LIMITED = "rate_limited"
CREDENTIAL_REFUSED = "credential_refused"

# After an integration refused the gateway's credential, the next attempt waits this long, whoever
# starts it on whichever replica, and twice as long each time. The credential is read at startup,
# so most often only a new deployment can change the answer.
CREDENTIAL_RETRY_SECONDS = 60.0
CREDENTIAL_RETRY_MAX_SECONDS = 900.0
# After its rate limiter refused a call, as long as the integration asks for: this long if it does
# not say, and never more than Linear's longest documented window.
RATE_LIMIT_RETRY_SECONDS = 60.0
RATE_LIMIT_RETRY_MAX_SECONDS = 3600.0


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


class IntegrationHold:
    """The wait that one integration's refusal puts on every call to it.

    The hold is in the shared database, so a rate limit or a refused credential one replica met
    keeps the others from asking the integration too.
    """

    def __init__(self, store: ProxyStore, integration: str) -> None:
        self._store = store
        self._integration = integration

    def refusal(self, now: datetime) -> str | None:
        """The refusal that holds the integration at `now`, or None if nothing does."""
        held = self._store.backoff(self._integration)
        if held.refusal is None or held.retry_at is None or held.retry_at <= now:
            return None
        return held.refusal

    def rate_limited(self, retry_after: float | None, *, now: datetime) -> float:
        """Hold the integration as long as its rate limiter asked, within bounds; returns the
        seconds it is held."""
        seconds = RATE_LIMIT_RETRY_SECONDS if retry_after is None else max(retry_after, 1.0)
        seconds = min(seconds, RATE_LIMIT_RETRY_MAX_SECONDS)
        self._store.hold(
            self._integration,
            RATE_LIMITED,
            until=now + timedelta(seconds=seconds),
            now=now,
        )
        return seconds

    def credential_refused(self, *, now: datetime) -> int:
        """Hold the integration after it refused the gateway's credential; returns how many
        refusals there have been in a row."""
        return self._store.hold_for_credential(
            self._integration,
            CREDENTIAL_REFUSED,
            now=now,
            first_wait=CREDENTIAL_RETRY_SECONDS,
            longest=CREDENTIAL_RETRY_MAX_SECONDS,
        )

    def credential_accepted(self) -> None:
        """The integration took the credential, so its next refusal waits the shortest time."""
        self._store.reset_credential_refusals(self._integration)

    def starting(self) -> None:
        """A gateway starting may have a new credential, which nothing has refused yet."""
        self._store.forget_credential_refusals(self._integration)
