"""ASGI entrypoint exposing the native FastMCP Streamable HTTP server."""

from __future__ import annotations

import os

import dotenv
import uvicorn
from opentelemetry import trace
from opentelemetry.instrumentation import asgi as otel_asgi
from starlette import applications as starlette_applications

from orders_mcp import mcp_tools
from orders_mcp import telemetry

HEALTHZ_EXCLUDED_URLS = r"/healthz(?:\?|$)"


def create_app(
    tracer_provider: trace.TracerProvider | None = None,
) -> starlette_applications.Starlette:
    """Builds a fresh Starlette ASGI app from a new `FastMCP` server instance.

    Args:
        tracer_provider: Optional OpenTelemetry `TracerProvider`. Defaults to the
            provider initialized by `telemetry.configure_telemetry()`, if active.

    Returns:
        Configured `Starlette` ASGI application.
    """
    app = mcp_tools.create_mcp_server().streamable_http_app()
    active_provider = tracer_provider or telemetry.get_configured_tracer_provider()
    if active_provider is not None:
        app.add_middleware(
            otel_asgi.OpenTelemetryMiddleware,
            excluded_urls=HEALTHZ_EXCLUDED_URLS,
            tracer_provider=active_provider,
        )
    return app


def main() -> None:
    """Loads environment configuration, initializes telemetry, and starts Uvicorn."""
    dotenv.load_dotenv()
    provider = telemetry.configure_telemetry()
    port = int(os.environ.get("PORT", "8080"))
    try:
        uvicorn.run("orders_mcp.server:create_app", factory=True, host="0.0.0.0", port=port)
    finally:
        if provider is not None:
            provider.shutdown()


if __name__ == "__main__":
    main()
