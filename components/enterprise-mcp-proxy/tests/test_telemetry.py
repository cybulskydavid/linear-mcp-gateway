"""Telemetry is exported to a collector when one is configured, and costs nothing otherwise."""

from __future__ import annotations

import importlib

import pytest
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider

from proxy.observability import telemetry


@pytest.fixture(autouse=True)
def installed(monkeypatch: pytest.MonkeyPatch) -> list[TracerProvider]:
    """Each test starts from an unconfigured module, and the providers it would install are kept
    here rather than replacing the process's own."""
    importlib.reload(telemetry)
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    providers: list[TracerProvider] = []
    monkeypatch.setattr(trace, "set_tracer_provider", providers.append)
    yield providers
    for provider in providers:
        provider.shutdown()
    importlib.reload(telemetry)


def test_without_a_collector_nothing_is_installed(installed: list[TracerProvider]):
    """Configures telemetry with no OTLP endpoint and checks it reports `False` and installs no
    provider, so spans stay non-recording."""
    assert telemetry.configure_telemetry("svc") is False
    assert installed == []


@pytest.mark.parametrize(
    "variable", ["OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
)
def test_a_configured_collector_gets_the_spans_once(
    monkeypatch: pytest.MonkeyPatch, installed: list[TracerProvider], variable: str
):
    """Names a collector with either standard variable, configures telemetry twice, and checks one
    provider was installed, named after the service and exporting over OTLP."""
    monkeypatch.setenv(variable, "http://127.0.0.1:4318")
    assert telemetry.configure_telemetry("svc") is True
    assert telemetry.configure_telemetry("svc") is True

    assert len(installed) == 1
    provider = installed[0]
    assert provider.resource.attributes["service.name"] == "svc"
    processors = provider._active_span_processor._span_processors
    assert [type(p.span_exporter) for p in processors] == [OTLPSpanExporter]
