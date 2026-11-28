"""OpenTelemetry Cloud Trace export and Cloud Logging JSON formatting."""

from __future__ import annotations

import datetime
import json
import logging
import os
import sys
from typing import Any, TextIO

from opentelemetry import trace
from opentelemetry.exporter import cloud_trace
from opentelemetry.instrumentation import httpx as httpx_instrumentation
from opentelemetry.sdk import resources
from opentelemetry.sdk import trace as sdk_trace
from opentelemetry.sdk.trace import export as sdk_trace_export

logger = logging.getLogger(__name__)

DEFAULT_SERVICE_NAME = "support-agent"
DEFAULT_LOG_FORMAT = "text"
TEXT_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
EXCLUDED_TRACE_URLS = r"/healthz(?:\?|$)"

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_active_tracer_provider: sdk_trace.TracerProvider | None = None


def _is_truthy(value: str | None) -> bool:
    """Returns `True` when an environment variable string represents an enabled boolean."""
    if value is None:
        return False
    return value.strip().lower() in _TRUTHY_VALUES


def set_adk_privacy_defaults() -> None:
    """Sets privacy-safe ADK/GenAI span content capture defaults when unset in `os.environ`."""
    os.environ.setdefault("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "NO_CONTENT")
    os.environ.setdefault("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", "false")


def get_active_tracer_provider() -> sdk_trace.TracerProvider | None:
    """Returns the `TracerProvider` installed by the most recent `configure_telemetry()` call."""
    return _active_tracer_provider


def reset_active_tracer_provider() -> None:
    """Uninstruments `httpx` and shuts down/clears the active `TracerProvider` (used in tests)."""
    global _active_tracer_provider
    instrumentor = httpx_instrumentation.HTTPXClientInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
    if _active_tracer_provider is not None:
        _active_tracer_provider.shutdown()
        _active_tracer_provider = None


class CloudJsonLogFormatter(logging.Formatter):
    """Formats `logging.LogRecord` entries as single-line JSON for Google Cloud Logging.

    Emits `severity`, `message`, `logger`, and `time`, and attaches Cloud Trace
    correlation fields when an OpenTelemetry span is active and `GOOGLE_CLOUD_PROJECT`
    is known.
    """

    def __init__(self, project_id: str | None = None) -> None:
        super().__init__()
        self._project_id = project_id

    def format(self, record: logging.LogRecord) -> str:
        """Serializes `record` into a Cloud Logging structured JSON line."""
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        if record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"

        timestamp = datetime.datetime.fromtimestamp(record.created, tz=datetime.UTC).isoformat().replace("+00:00", "Z")
        payload: dict[str, Any] = {
            "severity": record.levelname,
            "message": message,
            "logger": record.name,
            "time": timestamp,
        }

        project_id = (
            self._project_id if self._project_id is not None else os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        )
        span_context = trace.get_current_span().get_span_context()
        if project_id and span_context.is_valid:
            payload["logging.googleapis.com/trace"] = f"projects/{project_id}/traces/{span_context.trace_id:032x}"
            payload["logging.googleapis.com/spanId"] = f"{span_context.span_id:016x}"
            payload["logging.googleapis.com/trace_sampled"] = bool(span_context.trace_flags.sampled)

        return json.dumps(payload, ensure_ascii=False)


def configure_logging(
    log_format: str | None = None,
    *,
    project_id: str | None = None,
    stream: TextIO | None = None,
) -> logging.Handler:
    """Configures root stdlib logging for `text` (default) or `json` (`LOG_FORMAT`).

    Args:
        log_format: Optional override for `LOG_FORMAT` (`"text"` or `"json"`).
        project_id: Optional GCP project ID override for trace correlation fields.
        stream: Optional output stream (defaults to `sys.stderr`).

    Returns:
        The configured `logging.StreamHandler` installed on the root logger.
    """
    resolved_format = (log_format or os.environ.get("LOG_FORMAT", DEFAULT_LOG_FORMAT)).strip().lower()
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    if resolved_format == "json":
        handler.setFormatter(CloudJsonLogFormatter(project_id=project_id))
    else:
        handler.setFormatter(logging.Formatter(TEXT_LOG_FORMAT))

    root_logger = logging.getLogger()
    preserved_handlers = [existing for existing in root_logger.handlers if type(existing) is not logging.StreamHandler]
    root_logger.handlers = [*preserved_handlers, handler]
    root_logger.setLevel(logging.INFO)
    return handler


def configure_telemetry(
    *,
    service_name: str = DEFAULT_SERVICE_NAME,
    span_exporter: sdk_trace_export.SpanExporter | None = None,
    set_global_provider: bool = True,
) -> sdk_trace.TracerProvider | None:
    """Configures ADK privacy defaults, stdlib logging, and optional Cloud Trace export.

    When `OTEL_TO_CLOUD=true` and `GOOGLE_CLOUD_PROJECT` is set, installs a
    `TracerProvider` with `BatchSpanProcessor(CloudTraceSpanExporter(project_id=...))`.
    When `OTEL_TO_CLOUD=true` without `GOOGLE_CLOUD_PROJECT`, or when exporter
    initialization fails, logs a warning and keeps trace export off.

    Args:
        service_name: OpenTelemetry `service.name` resource attribute.
        span_exporter: Optional custom `SpanExporter` (such as `InMemorySpanExporter` in tests).
        set_global_provider: Whether to register the provider via `trace.set_tracer_provider`.

    Returns:
        Configured `TracerProvider` when tracing is enabled, or `None` when disabled.
    """
    global _active_tracer_provider
    set_adk_privacy_defaults()
    configure_logging()

    exporter: sdk_trace_export.SpanExporter | None = span_exporter
    if exporter is None and _is_truthy(os.environ.get("OTEL_TO_CLOUD")):
        project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        if not project_id:
            logger.warning("OTEL_TO_CLOUD is enabled, but GOOGLE_CLOUD_PROJECT is unset; trace export stays off.")
        else:
            try:
                exporter = cloud_trace.CloudTraceSpanExporter(project_id=project_id)  # type: ignore[no-untyped-call]
            except Exception as exc:
                logger.warning("Failed to initialize CloudTraceSpanExporter; trace export stays off: %s", exc)

    if exporter is None:
        reset_active_tracer_provider()
        return None

    provider = sdk_trace.TracerProvider(
        resource=resources.Resource.create({"service.name": service_name}),
    )
    provider.add_span_processor(sdk_trace_export.BatchSpanProcessor(exporter))
    _active_tracer_provider = provider
    if set_global_provider and not isinstance(trace.get_tracer_provider(), sdk_trace.TracerProvider):
        trace.set_tracer_provider(provider)
    httpx_instrumentation.HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    return provider
