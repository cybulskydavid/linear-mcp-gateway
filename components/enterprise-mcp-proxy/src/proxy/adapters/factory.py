"""Build the Linear adapter the gateway's configuration describes."""

from proxy.adapters.base import LinearAdapter
from proxy.adapters.linear import LinearGraphQLAdapter
from proxy.settings import ProxySettings


def build_linear_adapter(settings: ProxySettings) -> LinearAdapter:
    linear = settings.linear
    return LinearGraphQLAdapter(
        team_id=linear.team_id, client_id=linear.client_id, client_secret=linear.client_secret
    )
