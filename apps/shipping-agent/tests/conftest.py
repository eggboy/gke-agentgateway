from __future__ import annotations

from collections.abc import Iterator

import pytest
from starlette import testclient

from shipping_agent import server
from shipping_agent import telemetry


@pytest.fixture(autouse=True)
def reset_runtime_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolates environment variables and module-level telemetry state across tests."""
    for env_name in (
        "ENABLE_LEGACY_REST",
        "PUBLIC_URL",
        "OTEL_TO_CLOUD",
        "GOOGLE_CLOUD_PROJECT",
        "LOG_FORMAT",
    ):
        monkeypatch.delenv(env_name, raising=False)
    telemetry.reset_active_tracer_provider()
    yield
    telemetry.reset_active_tracer_provider()


@pytest.fixture
def api_client() -> Iterator[testclient.TestClient]:
    """Yields a Starlette `TestClient` bound to a default Shipping Agent A2A application.

    Yields:
        Active `TestClient` instance with `ENABLE_LEGACY_REST` unset (off).
    """
    with testclient.TestClient(server.create_app()) as client:
        yield client


@pytest.fixture
def legacy_rest_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[testclient.TestClient]:
    """Yields a Starlette `TestClient` with `ENABLE_LEGACY_REST=true` enabled.

    Yields:
        Active `TestClient` instance exposing `/shipping/{order_id}`.
    """
    monkeypatch.setenv("ENABLE_LEGACY_REST", "true")
    with testclient.TestClient(server.create_app()) as client:
        yield client
