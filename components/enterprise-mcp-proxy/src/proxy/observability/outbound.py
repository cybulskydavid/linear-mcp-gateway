"""Trace requests the gateway makes to other services."""

from typing import Any

import httpx2
from opentelemetry import trace
from opentelemetry.util.types import Attributes

_tracer = trace.get_tracer("enterprise-mcp-proxy")

# Every service the gateway calls has this long to accept a connection.
_CONNECT_SECONDS = 5.0


def outbound_client(
    seconds: float, *, transport: httpx2.BaseTransport | None = None
) -> httpx2.Client:
    """A client for another service, waiting at most `seconds` for any one step of a request.

    It never follows a redirect: one could carry a credential to a host nobody configured.
    """
    return httpx2.Client(
        timeout=httpx2.Timeout(seconds, connect=min(seconds, _CONNECT_SECONDS)),
        follow_redirects=False,
        transport=transport,
    )


def traced_request(
    client: httpx2.Client,
    method: str,
    url: str,
    *,
    span_name: str,
    attributes: Attributes = None,
    **options: Any,
) -> httpx2.Response:
    """Record the attempt without exporting URLs, credentials, payloads, or exception messages."""
    with _tracer.start_as_current_span(
        span_name,
        kind=trace.SpanKind.CLIENT,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        span.set_attribute("http.request.method", method)
        try:
            response = client.request(method, url, **options)
        except httpx2.HTTPError as error:
            span.set_attribute("error.type", type(error).__name__)
            span.set_status(trace.StatusCode.ERROR)
            raise
        span.set_attribute("http.response.status_code", response.status_code)
        if response.is_error:
            span.set_attribute("error.type", str(response.status_code))
            span.set_status(trace.StatusCode.ERROR)
        return response
