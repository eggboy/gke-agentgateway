from __future__ import annotations

from collections.abc import Iterator

import pytest
from starlette import testclient

from support_agent import server
from support_agent import telemetry

_MANAGED_ENV_VARS = (
    "OTEL_TO_CLOUD",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "LOG_FORMAT",
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
    "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS",
    "ADK_MODEL",
    "ADK_TEMPERATURE",
    "PUBLIC_URL",
)


@pytest.fixture(autouse=True)
def reset_telemetry_and_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Resets telemetry state and managed environment variables around every test."""
    telemetry.reset_active_tracer_provider()
    for var_name in _MANAGED_ENV_VARS:
        monkeypatch.delenv(var_name, raising=False)
    telemetry.configure_logging("text")
    yield
    telemetry.reset_active_tracer_provider()
    telemetry.configure_logging("text")


@pytest.fixture
def api_client() -> Iterator[testclient.TestClient]:
    """Yields a Starlette `TestClient` bound to a fresh Support Agent application.

    Yields:
        Active `TestClient` instance with the ADK `to_a2a` lifespan initialized.
    """
    with testclient.TestClient(server.create_app()) as client:
        yield client
