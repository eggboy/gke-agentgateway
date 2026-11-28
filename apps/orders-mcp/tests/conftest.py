from __future__ import annotations

from collections.abc import Iterator

import pytest
from starlette import testclient

from orders_mcp import server
from orders_mcp import store
from orders_mcp import telemetry

_MANAGED_ENV_VARS = (
    "ENABLE_LEAK_CARD_ROUTE",
    "MCP_ALLOWED_HOSTS",
    "OTEL_TO_CLOUD",
    "LOG_FORMAT",
    "GOOGLE_CLOUD_PROJECT",
)


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Resets in-memory state, telemetry globals, and service env vars per test."""
    for env_name in _MANAGED_ENV_VARS:
        monkeypatch.delenv(env_name, raising=False)
    store.reset_order_store()
    telemetry.reset_telemetry_for_tests()
    yield
    telemetry.reset_telemetry_for_tests()


@pytest.fixture
def api_client() -> Iterator[testclient.TestClient]:
    """Yields a Starlette `TestClient` bound to a fresh Orders FastMCP ASGI app.

    Yields:
        Active `TestClient` instance with the FastMCP Streamable HTTP lifespan started.
    """
    with testclient.TestClient(server.create_app()) as client:
        yield client
