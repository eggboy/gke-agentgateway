"""Cloud Trace OpenTelemetry setup and Cloud Logging JSON formatting for `orders-mcp`."""

from __future__ import annotations

import datetime
import json
import logging
import os
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter import cloud_trace
from opentelemetry.sdk import resources as otel_resources
from opentelemetry.sdk import trace as otel_sdk_trace
from opentelemetry.sdk.trace import export as otel_trace_export

logger = logging.getLogger(__name__)

_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})
_TEXT_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

_configured_tracer_provider: otel_sdk_trace.TracerProvider | None = None


def is_truthy_env(name: str) -> bool:
    """Returns whether environment variable `name` is set to a truthy boolean value.

    Args:
        name: Environment variable name to inspect.

    Returns:
        `True` when the stripped, lowercased value is `1`, `true`, or `yes`.
    """
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


class CloudLoggingJsonFormatter(logging.Formatter):
    """Formats stdlib log records as single-line Cloud Logging JSON objects."""

    def __init__(self, project_id: str | None = None) -> None:
        super().__init__()
        self._project_id = project_id.strip() if project_id else ""

    def format(self, record: logging.LogRecord) -> str:
        """Serializes `record` with Cloud Logging severity and active span correlation.

        Args:
            record: Standard library `LogRecord` to format.

        Returns:
            Single-line JSON string ready for stdout/stderr ingestion.
        """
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

        project_id = self._project_id or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        span_context = trace.get_current_span().get_span_context()
        if project_id and span_context.is_valid:
            payload["logging.googleapis.com/trace"] = f"projects/{project_id}/traces/{span_context.trace_id:032x}"
            payload["logging.googleapis.com/spanId"] = f"{span_context.span_id:016x}"
            payload["logging.googleapis.com/trace_sampled"] = bool(span_context.trace_flags.sampled)

        return json.dumps(payload, separators=(",", ":"))


def configure_logging() -> None:
    """Configures the root logger according to `LOG_FORMAT` (`text` or `json`)."""
    log_format = os.environ.get("LOG_FORMAT", "text").strip().lower()
    if log_format == "json":
        project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip() or None
        formatter: logging.Formatter = CloudLoggingJsonFormatter(project_id=project_id)
    else:
        formatter = logging.Formatter(_TEXT_LOG_FORMAT)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    preserved_handlers = [
        handler for handler in root_logger.handlers if handler.__class__.__module__.startswith("_pytest.")
    ]
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root_logger.handlers = [stream_handler, *preserved_handlers]


def configure_telemetry(
    *,
    span_exporter: otel_trace_export.SpanExporter | None = None,
    span_processor: otel_sdk_trace.SpanProcessor | None = None,
) -> otel_sdk_trace.TracerProvider | None:
    """Configures root logging and, when enabled, Cloud Trace span export.

    When `OTEL_TO_CLOUD=true` and `GOOGLE_CLOUD_PROJECT` is non-empty, creates a
    `TracerProvider` exporting spans to Cloud Trace (or `span_exporter` in tests).

    Args:
        span_exporter: Optional custom exporter used for unit testing.
        span_processor: Optional custom span processor used for unit testing.

    Returns:
        Configured `TracerProvider` if tracing was enabled, otherwise `None`.
    """
    global _configured_tracer_provider  # noqa: PLW0603

    configure_logging()
    _configured_tracer_provider = None

    if not is_truthy_env("OTEL_TO_CLOUD"):
        return None

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if not project_id:
        logger.warning("OTEL_TO_CLOUD is enabled but GOOGLE_CLOUD_PROJECT is not set; Cloud Trace export stays off.")
        return None

    if span_processor is not None:
        processor = span_processor
    else:
        if span_exporter is not None:
            exporter = span_exporter
        else:
            try:
                exporter = cloud_trace.CloudTraceSpanExporter(project_id=project_id)  # type: ignore[no-untyped-call]
            except Exception as exc:
                logger.warning(
                    "Failed to initialize CloudTraceSpanExporter for project %s; Cloud Trace export stays off: %s",
                    project_id,
                    exc,
                )
                return None
        processor = otel_trace_export.BatchSpanProcessor(exporter)

    resource = otel_resources.Resource.create({"service.name": "orders-mcp"})
    provider = otel_sdk_trace.TracerProvider(resource=resource)
    provider.add_span_processor(processor)

    _configured_tracer_provider = provider
    if not isinstance(trace.get_tracer_provider(), otel_sdk_trace.TracerProvider):
        trace.set_tracer_provider(provider)

    return provider


def get_configured_tracer_provider() -> otel_sdk_trace.TracerProvider | None:
    """Returns the active `TracerProvider` configured by `configure_telemetry()`, if any."""
    return _configured_tracer_provider


def reset_telemetry_for_tests() -> None:
    """Clears the module-level configured `TracerProvider` between tests."""
    global _configured_tracer_provider  # noqa: PLW0603
    _configured_tracer_provider = None
