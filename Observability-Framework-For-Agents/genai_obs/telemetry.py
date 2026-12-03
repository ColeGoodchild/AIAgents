# genai_obs/telemetry.py
from __future__ import annotations

import logging
import os

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from .instruments import VIEW_BUCKETS

_tracer_provider: TracerProvider | None = None
_meter_provider: MeterProvider | None = None
_logger_provider: LoggerProvider | None = None


def setup_telemetry(
    service_name: str | None = None,
    service_version: str | None = None,
    environment: str | None = None,
    endpoint: str | None = None,
    metric_export_interval_ms: int = 15_000,
) -> None:
    """Initialise OpenTelemetry once, at process start, before any LLM calls."""
    global _tracer_provider, _meter_provider, _logger_provider
    if _tracer_provider is not None:  # idempotent
        return

    endpoint = endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    insecure = endpoint.startswith("http://")

    # OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES env vars are picked up automatically
    # by Resource.create(); only pass explicit values when the caller provided them.
    attrs: dict[str, str] = {}
    if service_name:
        attrs["service.name"] = service_name
    if service_version:
        attrs["service.version"] = service_version
    if environment:
        attrs["deployment.environment.name"] = environment
    resource = Resource.create(attrs)

    # ---- Traces ----
    _tracer_provider = TracerProvider(resource=resource)
    _tracer_provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=insecure))
    )
    trace.set_tracer_provider(_tracer_provider)

    # ---- Metrics (with LLM-appropriate histogram buckets) ----
    views = [
        View(instrument_name=name, aggregation=ExplicitBucketHistogramAggregation(buckets))
        for name, buckets in VIEW_BUCKETS.items()
    ]
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=endpoint, insecure=insecure),
        export_interval_millis=metric_export_interval_ms,
    )
    _meter_provider = MeterProvider(resource=resource, metric_readers=[reader], views=views)
    metrics.set_meter_provider(_meter_provider)

    # ---- Logs (bridge stdlib logging -> OTLP) ----
    _logger_provider = LoggerProvider(resource=resource)
    _logger_provider.add_log_record_processor(
        BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint, insecure=insecure))
    )
    root = logging.getLogger()
    root.addHandler(LoggingHandler(level=logging.INFO, logger_provider=_logger_provider))
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)


def shutdown_telemetry() -> None:
    """Flush and stop all exporters. Call on process exit."""
    for provider in (_tracer_provider, _meter_provider, _logger_provider):
        if provider is not None:
            provider.shutdown()
