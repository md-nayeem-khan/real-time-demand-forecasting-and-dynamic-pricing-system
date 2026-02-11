"""OpenTelemetry tracing bootstrap.

Spans are exported over OTLP/gRPC to the collector, which owns the sampling
policy (1% baseline, 100% of errors and >100ms requests -- tail sampling, see
deployments/observability/otel-collector.yaml). Services therefore sample
everything (`ParentBased(ALWAYS_ON)`) and let the collector decide.
"""

from __future__ import annotations

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def setup_tracing(
    service_name: str, endpoint: str, environment: str = "local", enabled: bool = True
) -> TracerProvider | None:
    if not enabled:
        return None
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    provider = TracerProvider(
        resource=Resource.create(
            {"service.name": service_name, "deployment.environment": environment}
        )
    )
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True))
    )
    trace.set_tracer_provider(provider)
    return provider


def instrument_fastapi(app) -> None:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls="/health,/ready,/metrics")


def get_tracer(name: str):
    return trace.get_tracer(name)
