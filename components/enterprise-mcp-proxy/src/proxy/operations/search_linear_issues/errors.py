"""Why a search reached nothing: the integration could not be called, refused the gateway's
credential, or limited its rate. In each case nothing was searched.
"""

from __future__ import annotations

from proxy.shared.errors import ProxyError


class NotSearched(ProxyError):
    """The integration could not be called, so nothing was searched. The message names the
    integration as people know it."""

    template = (
        "{integration} cannot be called right now, so nothing was searched. Search again later."
    )

    def __init__(self, integration: str) -> None:
        super().__init__(self.template.format(integration=integration))
        self.integration = integration


class NotSearchedCredentialRefused(NotSearched):
    """The integration refused the gateway's credential, so nothing was searched."""

    template = (
        "{integration} refused the gateway's credential, so nothing was searched. Somebody has to "
        "fix the credential; searching again sooner does not help."
    )


class NotSearchedRateLimited(NotSearched):
    """The integration's rate limiter refused the request, so nothing was searched."""

    template = "{integration}'s rate limit is reached, so nothing was searched. Search again later."
