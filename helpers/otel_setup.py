"""OpenTelemetry sender setup.

Enabled only when OTEL_ENABLED is true. Sends traces (and, if enabled, logs)
over OTLP/gRPC to OTEL_EXPORTER_OTLP_ENDPOINT, the observability Collector.
Service name, version and environment come from OTEL_SERVICE_NAME and
OTEL_RESOURCE_ATTRIBUTES, which the SDK reads by itself.
"""

import logging
import os

logger = logging.getLogger(__name__)

_TRUE = ("1", "true", "yes", "on")


def _flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in _TRUE


def otel_enabled() -> bool:
    return _flag("OTEL_ENABLED")


def init_tracer_provider() -> None:
    """Create the global TracerProvider. Call before Langfuse and routers are imported."""
    if not otel_enabled():
        return

    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from pydantic_ai import Agent
    from pydantic_ai.models.instrumented import InstrumentationSettings

    resource = Resource.create()  # reads OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES
    provider = TracerProvider(resource=resource)
    # BatchSpanProcessor sends from a background thread. When its queue is full
    # (OTEL_BSP_MAX_QUEUE_SIZE) new spans are dropped, so a slow or dead Collector
    # never slows down a user request. The provider flushes on normal exit.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)

    # One client span per outgoing httpx call (LLM API, BAP, Marqo, Bhashini...).
    HTTPXClientInstrumentor().instrument()

    # pydantic-ai GenAI spans. Full prompt text is off: the system prompt alone is
    # ~83k tokens per call. The question and the answer still reach the Collector
    # through the Langfuse @observe spans, where they are masked.
    Agent.instrument_all(
        InstrumentationSettings(
            include_content=_flag("OTEL_INCLUDE_CONTENT"), include_binary_content=False
        )
    )

    init_log_export(resource)

    logger.info(
        "OpenTelemetry enabled: exporting to %s",
        os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317"),
    )


def init_log_export(resource) -> None:
    """Send WARNING and above log lines to the Collector, linked to the current trace."""
    if not _flag("OTEL_LOGS_ENABLED"):
        return

    from opentelemetry._logs import set_logger_provider
    from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

    provider = LoggerProvider(resource=resource)
    provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(provider)

    level = getattr(logging, os.getenv("OTEL_LOGS_LEVEL", "WARNING").upper(), logging.WARNING)
    handler = LoggingHandler(level=level, logger_provider=provider)
    # The exporter's own warnings must not be exported again (feedback loop when
    # the Collector is down).
    handler.addFilter(lambda record: not record.name.startswith("opentelemetry"))
    logging.getLogger().addHandler(handler)


def instrument_app(app) -> None:
    """Add a server span for every HTTP request, except health checks."""
    if not otel_enabled():
        return

    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls=os.getenv("OTEL_EXCLUDED_URLS", "api/health"),
        # Skip the per-message ASGI "http send/receive" spans.
        # In the trial these were about a third of all stored rows.
        exclude_spans=["receive", "send"],
    )


def tag_language(source_lang: str | None, target_lang: str | None = None) -> None:
    """Record the request's languages on the current trace.

    chat.* keys are for ClickHouse and Grafana. langfuse.trace.metadata.* keys
    show up as trace metadata in Langfuse, so traces can be filtered by language.
    """
    if not otel_enabled():
        return

    from opentelemetry import trace

    span = trace.get_current_span()
    for name, value in (("source_lang", source_lang), ("target_lang", target_lang)):
        if value:
            span.set_attribute(f"chat.{name}", value)
            span.set_attribute(f"langfuse.trace.metadata.{name}", value)


def flush() -> None:
    """Send what is still queued. Call from the app's shutdown (lifespan)."""
    if not otel_enabled():
        return

    from opentelemetry import trace
    from opentelemetry._logs import get_logger_provider

    for provider in (trace.get_tracer_provider(), get_logger_provider()):
        force_flush = getattr(provider, "force_flush", None)
        if force_flush:
            force_flush(5000)
