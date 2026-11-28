"""Cloud Trace OpenTelemetry setup and structured Cloud Logging formatter."""

from __future__ import annotations

import datetime
import json
import logging
import os
import warnings
from collections.abc import Callable
from typing import TextIO, cast, override

from google.cloud import trace_v2
from opentelemetry import trace
from opentelemetry.exporter import cloud_trace as cloud_trace_exporter
from opentelemetry.instrumentation import asgi as asgi_instrumentation
from opentelemetry.sdk import resources
from opentelemetry.sdk import trace as sdk_trace
from opentelemetry.sdk.trace import export as sdk_trace_export
from starlette import applications as starlette_applications

logger = logging.getLogger(__name__)

_TEXT_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_HEALTHZ_EXCLUDED_URLS = r"/healthz($|\?)"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes"})

_active_tracer_provider: sdk_trace.TracerProvider | None = None


def _is_truthy_env(var_name: str) -> bool:
    """Returns whether environment variable `var_name` is set to a truthy value."""
    return os.environ.get(var_name, "").strip().lower() in _TRUTHY_ENV_VALUES


class CloudLoggingJsonFormatter(logging.Formatter):
    """Formats `LogRecord` entries as Cloud Logging structured JSON lines."""

    def __init__(self, project_id: str | None = None) -> None:
        super().__init__()
        self._project_id = project_id

    def _resolve_project_id(self) -> str:
        if self._project_id is not None:
            return self._project_id.strip()
        return os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()

    @override
    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.datetime.fromtimestamp(record.created, tz=datetime.UTC).isoformat().replace("+00:00", "Z")
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        if record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"

        payload: dict[str, object] = {
            "severity": record.levelname,
            "message": message,
            "logger": record.name,
            "time": timestamp,
        }

        project_id = self._resolve_project_id()
        span_ctx = trace.get_current_span().get_span_context()
        if project_id and span_ctx.is_valid:
            payload["logging.googleapis.com/trace"] = (
                f"projects/{project_id}/traces/{trace.format_trace_id(span_ctx.trace_id)}"
            )
            payload["logging.googleapis.com/spanId"] = trace.format_span_id(span_ctx.span_id)
            payload["logging.googleapis.com/trace_sampled"] = bool(span_ctx.trace_flags.sampled)

        return json.dumps(payload, separators=(",", ":"))


def configure_logging(*, stream: TextIO | None = None) -> logging.Handler:
    """Configures root stdlib logging in `text` (default) or `json` (`LOG_FORMAT=json`) mode.

    Args:
        stream: Optional text stream for the handler (defaults to `sys.stderr`).

    Returns:
        The installed `logging.StreamHandler` instance.
    """
    log_format = os.environ.get("LOG_FORMAT", "text").strip().lower()
    handler: logging.StreamHandler[TextIO] = logging.StreamHandler(stream)
    if log_format == "json":
        handler.setFormatter(CloudLoggingJsonFormatter())
    else:
        handler.setFormatter(logging.Formatter(_TEXT_LOG_FORMAT))

    root_logger = logging.getLogger()
    root_logger.handlers = [
        existing for existing in root_logger.handlers if type(existing) is not logging.StreamHandler
    ]
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)
    return handler


def _create_cloud_trace_exporter(project_id: str) -> sdk_trace_export.SpanExporter:
    """Instantiates `CloudTraceSpanExporter` for `project_id` with a default `TraceServiceClient`."""
    exporter_cls = cast(
        Callable[..., sdk_trace_export.SpanExporter],
        cloud_trace_exporter.CloudTraceSpanExporter,
    )
    # CloudTraceSpanExporter._create_default_client() pre-creates a gRPC channel pinned to
    # the regular endpoint. Building TraceServiceClient() with default options lets the
    # client library pick the endpoint and credentials for the runtime it runs in.
    trace_client = trace_v2.TraceServiceClient()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return exporter_cls(project_id=project_id, client=trace_client)


def get_active_tracer_provider() -> sdk_trace.TracerProvider | None:
    """Returns the `TracerProvider` installed by `configure_telemetry()`, if active."""
    return _active_tracer_provider


def reset_active_tracer_provider() -> None:
    """Clears the module-tracked `TracerProvider` (intended for test teardown)."""
    global _active_tracer_provider
    _active_tracer_provider = None


def configure_telemetry(
    *,
    service_name: str = "shipping-agent",
    span_exporter: sdk_trace_export.SpanExporter | None = None,
    span_processor: sdk_trace.SpanProcessor | None = None,
    log_stream: TextIO | None = None,
) -> sdk_trace.TracerProvider | None:
    """Configures ADK content-capture defaults, stdlib logging, and Cloud Trace export.

    When `OTEL_TO_CLOUD=true` and `GOOGLE_CLOUD_PROJECT` is set, installs a
    `TracerProvider` with `BatchSpanProcessor(CloudTraceSpanExporter(project_id=..., client=...))`.
    When `OTEL_TO_CLOUD=true` without `GOOGLE_CLOUD_PROJECT`, logs a warning and keeps
    trace export disabled.

    Args:
        service_name: OpenTelemetry `service.name` resource attribute.
        span_exporter: Optional custom exporter (for example, `InMemorySpanExporter` in tests).
        span_processor: Optional custom span processor overriding `BatchSpanProcessor`.
        log_stream: Optional stream passed to `configure_logging()`.

    Returns:
        Configured `TracerProvider` when Cloud Trace export is enabled, otherwise `None`.
    """
    global _active_tracer_provider

    os.environ.setdefault("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "NO_CONTENT")
    os.environ.setdefault("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", "false")

    configure_logging(stream=log_stream)

    if not _is_truthy_env("OTEL_TO_CLOUD"):
        _active_tracer_provider = None
        return None

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if not project_id:
        logger.warning(
            "OTEL_TO_CLOUD is enabled, but GOOGLE_CLOUD_PROJECT is not set; Cloud Trace export stays disabled."
        )
        _active_tracer_provider = None
        return None

    if span_exporter is not None:
        exporter = span_exporter
    else:
        try:
            exporter = _create_cloud_trace_exporter(project_id)
        except Exception as exc:
            logger.warning(
                "Failed to initialize CloudTraceSpanExporter for project_id=%s (%s); "
                "Cloud Trace export stays disabled.",
                project_id,
                exc,
            )
            _active_tracer_provider = None
            return None
    processor = span_processor if span_processor is not None else sdk_trace_export.BatchSpanProcessor(exporter)
    provider = sdk_trace.TracerProvider(
        resource=resources.Resource.create({"service.name": service_name}),
    )
    provider.add_span_processor(processor)
    _active_tracer_provider = provider
    if not isinstance(trace.get_tracer_provider(), sdk_trace.TracerProvider):
        trace.set_tracer_provider(provider)
    return provider


def instrument_asgi_app(
    app: starlette_applications.Starlette,
    *,
    tracer_provider: sdk_trace.TracerProvider | None = None,
) -> None:
    """Wraps `app` with `OpenTelemetryMiddleware` (excluding `/healthz`) when tracing is active.

    Args:
        app: Starlette application to instrument.
        tracer_provider: Explicit `TracerProvider`, falling back to `get_active_tracer_provider()`.
    """
    resolved_provider = tracer_provider if tracer_provider is not None else _active_tracer_provider
    if resolved_provider is not None:
        app.add_middleware(
            asgi_instrumentation.OpenTelemetryMiddleware,
            excluded_urls=_HEALTHZ_EXCLUDED_URLS,
            tracer_provider=resolved_provider,
        )
