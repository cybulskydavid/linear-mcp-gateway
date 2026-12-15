"""OpenTelemetry setup for the gateway.

The MCP SDK already instruments both sides of every call: a client injects W3C trace
context into the request `_meta`, and the server middleware extracts it. That
instrumentation records nothing until a `TracerProvider` is installed, which is all this
module does. Instrumented code uses `opentelemetry.trace.get_tracer` directly; before this
runs, spans are simply non-recording.

Spans go to the OTLP collector the standard `OTEL_EXPORTER_OTLP_*` variables name. Without an
endpoint nothing is installed and spans cost nothing.
"""

from __future__ import annotations

import logging
import os

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_logger = logging.getLogger(__name__)
_configured = False


def configure_telemetry(service_name: str) -> bool:
    """Install a TracerProvider for this process and return True if spans are exported.

    Safe to call more than once; only the first call installs a provider.
    """
    global _configured  # noqa: PLW0603 - telemetry is configured once per process
    if _configured:
        return True
    if not (
        os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    ):
        _logger.info("No OTLP endpoint is configured; spans are not exported.")
        return False

    # The provider flushes and shuts down its processors at interpreter exit by default, so a
    # process that stops still sends its last batch. `OTEL_SERVICE_NAME`, if set, still names it.
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    # Batched on a background thread, so an unreachable collector never blocks a request.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _configured = True
    return True
