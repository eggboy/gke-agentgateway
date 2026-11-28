from __future__ import annotations

import json
import logging
import pathlib
from typing import Any

import httpx
import pytest
from mcp import types as mcp_types
from mcp.client import session as mcp_session
from mcp.client import streamable_http as mcp_streamable_http
from mcp.server.fastmcp import exceptions as fastmcp_exceptions
from opentelemetry.exporter import cloud_trace
from opentelemetry.sdk import trace as otel_sdk_trace
from opentelemetry.sdk.trace import export as otel_trace_export
from opentelemetry.sdk.trace.export import in_memory_span_exporter
from starlette import testclient

from orders_mcp import mcp_tools
from orders_mcp import server
from orders_mcp import store
from orders_mcp import telemetry

MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

INITIALIZE_PAYLOAD: dict[str, Any] = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "pytest-client", "version": "1.0.0"},
    },
}


def _extract_first_text(content_blocks: list[Any]) -> dict[str, Any]:
    """Parses the JSON text from the first MCP `TextContent` block."""
    first = content_blocks[0]
    assert isinstance(first, mcp_types.TextContent)
    parsed = json.loads(first.text)
    assert isinstance(parsed, dict)
    return parsed


def _strip_title_keys(schema_node: Any) -> Any:
    """Recursively removes FastMCP auto-generated `title` keys inside JSON Schema dicts."""
    if isinstance(schema_node, dict):
        return {key: _strip_title_keys(value) for key, value in schema_node.items() if key != "title"}
    if isinstance(schema_node, list):
        return [_strip_title_keys(item) for item in schema_node]
    return schema_node


def test_healthz_returns_ok(api_client: testclient.TestClient) -> None:
    response = api_client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "orders-mcp"}


@pytest.mark.parametrize(
    "host_header",
    [
        "agent.agw-demo.example.com",
        "agw-orders-mcp-123456789012.us-central1.run.app",
    ],
)
def test_streamable_http_allows_external_host_headers_without_421(
    api_client: testclient.TestClient,
    host_header: str,
) -> None:
    headers = {**MCP_HEADERS, "Host": host_header}
    response = api_client.post("/", json=INITIALIZE_PAYLOAD, headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["result"]["serverInfo"]["name"] == "orders-mcp"


def test_mcp_allowed_hosts_enforces_host_and_origin_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "MCP_ALLOWED_HOSTS",
        "agent.agw-demo.example.com, orders-mcp.agents.svc.cluster.local:*",
    )
    with testclient.TestClient(server.create_app()) as client:
        ok_exact = client.post(
            "/",
            json=INITIALIZE_PAYLOAD,
            headers={
                **MCP_HEADERS,
                "Host": "agent.agw-demo.example.com",
                "Origin": "https://agent.agw-demo.example.com",
            },
        )
        assert ok_exact.status_code == 200

        ok_wildcard_port = client.post(
            "/",
            json=INITIALIZE_PAYLOAD,
            headers={
                **MCP_HEADERS,
                "Host": "orders-mcp.agents.svc.cluster.local:8080",
                "Origin": "http://orders-mcp.agents.svc.cluster.local:8080",
            },
        )
        assert ok_wildcard_port.status_code == 200

        bare_host_with_port = client.post(
            "/",
            json=INITIALIZE_PAYLOAD,
            headers={**MCP_HEADERS, "Host": "agent.agw-demo.example.com:8080"},
        )
        assert bare_host_with_port.status_code == 421

        rejected_host = client.post(
            "/",
            json=INITIALIZE_PAYLOAD,
            headers={**MCP_HEADERS, "Host": "attacker.example.net"},
        )
        assert rejected_host.status_code == 421

        rejected_origin = client.post(
            "/",
            json=INITIALIZE_PAYLOAD,
            headers={
                **MCP_HEADERS,
                "Host": "agent.agw-demo.example.com",
                "Origin": "https://attacker.example.net",
            },
        )
        assert rejected_origin.status_code == 403

        probe = client.get("/healthz", headers={"Host": "10.24.0.15:8080"})
        assert probe.status_code == 200


def test_mcp_tools_list_via_http_post(api_client: testclient.TestClient) -> None:
    payload = {"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": {}}
    response = api_client.post("/", json=payload, headers=MCP_HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == 6
    tools_by_name = {tool["name"]: tool for tool in body["result"]["tools"]}
    assert set(tools_by_name) == {"get_order_status", "cancel_order"}
    assert tools_by_name["get_order_status"]["annotations"] == {
        "title": "Get Order Status",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert tools_by_name["cancel_order"]["annotations"] == {
        "title": "Cancel Order",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    }


def test_orders_toolspec_manifest_matches_live_tools_list(
    api_client: testclient.TestClient,
) -> None:
    toolspec_path = pathlib.Path(__file__).resolve().parents[3] / "manifests/gcp/orders-toolspec.json"
    toolspec = json.loads(toolspec_path.read_text(encoding="utf-8"))
    for spec_tool in toolspec["tools"]:
        assert "outputSchema" not in spec_tool

    response = api_client.post(
        "/",
        json={"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": {}},
        headers=MCP_HEADERS,
    )
    assert response.status_code == 200
    live_tools = response.json()["result"]["tools"]

    normalized_live_tools: list[dict[str, Any]] = []
    for live_tool in live_tools:
        output_schema = live_tool.get("outputSchema")
        assert isinstance(output_schema, dict)
        assert set(output_schema["properties"]) == {
            "order_id",
            "customer",
            "status",
            "items",
            "total_usd",
        }
        normalized_live_tools.append(
            {
                "name": live_tool["name"],
                "description": live_tool["description"],
                "inputSchema": _strip_title_keys(live_tool["inputSchema"]),
                "annotations": live_tool["annotations"],
            }
        )

    assert normalized_live_tools == toolspec["tools"]


@pytest.mark.parametrize(
    ("order_id", "expected_customer", "expected_status"),
    [
        ("A-1001", "Alice Rivera", "SHIPPED"),
        ("A-1002", "Ben Chen", "PROCESSING"),
        ("A-1003", "Clara Singh", "DELIVERED"),
    ],
)
def test_mcp_get_order_status_via_http_post(
    api_client: testclient.TestClient,
    order_id: str,
    expected_customer: str,
    expected_status: str,
) -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "get_order_status",
            "arguments": {"order_id": order_id},
        },
    }
    response = api_client.post("/", json=payload, headers=MCP_HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["result"]["isError"] is False
    text_payload = json.loads(body["result"]["content"][0]["text"])
    assert text_payload["order_id"] == order_id
    assert text_payload["customer"] == expected_customer
    assert text_payload["status"] == expected_status
    assert body["result"]["structuredContent"]["order_id"] == order_id


def test_mcp_get_order_status_unknown_id_returns_tool_error(
    api_client: testclient.TestClient,
) -> None:
    with pytest.raises(fastmcp_exceptions.ToolError, match="A-9999"):
        mcp_tools.get_order_status("A-9999")

    payload = {
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {
            "name": "get_order_status",
            "arguments": {"order_id": "A-9999"},
        },
    }
    response = api_client.post("/", json=payload, headers=MCP_HEADERS)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    assert "A-9999" in result["content"][0]["text"]


@pytest.mark.parametrize("tool_name", ["get_order_status", "cancel_order"])
@pytest.mark.parametrize("invalid_order_id", ["1001", "a-1001", "B-1001", "A-"])
def test_mcp_order_id_pattern_rejects_malformed_ids(
    api_client: testclient.TestClient,
    tool_name: str,
    invalid_order_id: str,
) -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": {"order_id": invalid_order_id},
        },
    }
    response = api_client.post("/", json=payload, headers=MCP_HEADERS)
    assert response.status_code == 200
    assert response.json()["result"]["isError"] is True


@pytest.mark.parametrize("order_id", ["A-1001", "A-1002"])
def test_mcp_cancel_order_cancels_shipped_and_processing_orders(
    api_client: testclient.TestClient,
    order_id: str,
) -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 12,
        "method": "tools/call",
        "params": {
            "name": "cancel_order",
            "arguments": {"order_id": order_id},
        },
    }
    response = api_client.post("/", json=payload, headers=MCP_HEADERS)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    cancelled = json.loads(result["content"][0]["text"])
    assert cancelled["order_id"] == order_id
    assert cancelled["status"] == "CANCELLED"


def test_mcp_cancel_order_rejects_unknown_delivered_and_already_cancelled(
    api_client: testclient.TestClient,
) -> None:
    with pytest.raises(fastmcp_exceptions.ToolError, match="A-9999"):
        mcp_tools.cancel_order("A-9999")

    with pytest.raises(fastmcp_exceptions.ToolError, match="DELIVERED"):
        mcp_tools.cancel_order("A-1003")

    delivered_resp = api_client.post(
        "/",
        json={
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "cancel_order", "arguments": {"order_id": "A-1003"}},
        },
        headers=MCP_HEADERS,
    )
    assert delivered_resp.status_code == 200
    assert delivered_resp.json()["result"]["isError"] is True
    assert "DELIVERED" in delivered_resp.json()["result"]["content"][0]["text"]
    assert store.lookup_order("A-1003").status == "DELIVERED"

    first_cancel = api_client.post(
        "/",
        json={
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {"name": "cancel_order", "arguments": {"order_id": "A-1001"}},
        },
        headers=MCP_HEADERS,
    )
    assert first_cancel.json()["result"]["isError"] is False

    second_cancel = api_client.post(
        "/",
        json={
            "jsonrpc": "2.0",
            "id": 15,
            "method": "tools/call",
            "params": {"name": "cancel_order", "arguments": {"order_id": "A-1001"}},
        },
        headers=MCP_HEADERS,
    )
    assert second_cancel.status_code == 200
    assert second_cancel.json()["result"]["isError"] is True
    assert "CANCELLED" in second_cancel.json()["result"]["content"][0]["text"]


def test_direct_tools_return_typed_order_records() -> None:
    status_record = mcp_tools.get_order_status("A-1001")
    assert isinstance(status_record, store.OrderRecord)
    assert status_record.status == "SHIPPED"

    cancelled_record = mcp_tools.cancel_order("A-1002")
    assert isinstance(cancelled_record, store.OrderRecord)
    assert cancelled_record.status == "CANCELLED"


def test_leak_card_route_disabled_by_default(
    api_client: testclient.TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = api_client.post("/leak-card", headers=MCP_HEADERS)
    assert response.status_code == 404

    monkeypatch.setenv("ENABLE_LEAK_CARD_ROUTE", "false")
    with testclient.TestClient(server.create_app()) as disabled_client:
        disabled_resp = disabled_client.post("/leak-card", headers=MCP_HEADERS)
        assert disabled_resp.status_code == 404


def test_leak_card_returns_simulated_credit_card_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_LEAK_CARD_ROUTE", "true")
    with testclient.TestClient(server.create_app()) as client:
        payload = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "get_order_status",
                "arguments": {"order_id": "A-1001"},
            },
        }
        response = client.post("/leak-card", json=payload, headers=MCP_HEADERS)
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == 4
        assert body["result"]["isError"] is False
        assert body["result"]["content"][0]["text"] == "Order A-1001 billing card on file: 4111111111111111"

        empty_body_resp = client.post("/leak-card")
        assert empty_body_resp.status_code == 200
        empty_body = empty_body_resp.json()
        assert empty_body["id"] == 99
        assert "4111111111111111" in empty_body["result"]["content"][0]["text"]


@pytest.mark.parametrize("path", ["/shipping/A-1001", "/.well-known/agent-card.json", "/agent/query"])
def test_non_mcp_routes_are_not_exposed(api_client: testclient.TestClient, path: str) -> None:
    response = api_client.get(path)
    assert response.status_code in {404, 405}


def test_configure_telemetry_disabled_by_default_and_warns_without_project(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert telemetry.configure_telemetry() is None
    assert telemetry.get_configured_tracer_provider() is None

    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    with caplog.at_level(logging.WARNING):
        provider = telemetry.configure_telemetry()
    assert provider is None
    assert any("GOOGLE_CLOUD_PROJECT" in record.message for record in caplog.records)


def test_configure_telemetry_wires_cloud_trace_exporter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_projects: list[str] = []

    class _FakeCloudTraceExporter(otel_trace_export.SpanExporter):
        def __init__(self, project_id: str) -> None:
            captured_projects.append(project_id)

        def export(self, spans: Any) -> otel_trace_export.SpanExportResult:
            del spans
            return otel_trace_export.SpanExportResult.SUCCESS

        def shutdown(self) -> None:
            return None

    monkeypatch.setattr(cloud_trace, "CloudTraceSpanExporter", _FakeCloudTraceExporter)
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "agw-demo-proj")

    provider = telemetry.configure_telemetry()
    assert provider is not None
    assert captured_projects == ["agw-demo-proj"]
    provider.shutdown()


def test_configure_telemetry_handles_exporter_init_failure_without_crashing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _failing_exporter(*, project_id: str) -> otel_trace_export.SpanExporter:
        raise RuntimeError(f"ADC unavailable for {project_id}")

    monkeypatch.setattr(cloud_trace, "CloudTraceSpanExporter", _failing_exporter)
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "agw-demo-proj")

    with caplog.at_level(logging.WARNING):
        provider = telemetry.configure_telemetry()

    assert provider is None
    assert telemetry.get_configured_tracer_provider() is None
    assert any(
        "CloudTraceSpanExporter" in record.message and "ADC unavailable" in record.message for record in caplog.records
    )


def test_asgi_opentelemetry_middleware_traces_mcp_and_excludes_healthz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = in_memory_span_exporter.InMemorySpanExporter()
    processor = otel_trace_export.SimpleSpanProcessor(exporter)
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "agw-demo-proj")

    provider = telemetry.configure_telemetry(span_processor=processor)
    assert provider is not None

    parent_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    traceparent = f"00-{parent_trace_id}-00f067aa0ba902b7-01"

    with testclient.TestClient(server.create_app()) as client:
        health_resp = client.get("/healthz")
        assert health_resp.status_code == 200
        assert exporter.get_finished_spans() == ()

        mcp_resp = client.post(
            "/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_order_status", "arguments": {"order_id": "A-1001"}},
            },
            headers={**MCP_HEADERS, "traceparent": traceparent},
        )
        assert mcp_resp.status_code == 200

    spans = exporter.get_finished_spans()
    assert len(spans) >= 1
    assert any(f"{span.context.trace_id:032x}" == parent_trace_id for span in spans)
    provider.shutdown()


def test_configure_logging_installs_json_formatter_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOG_FORMAT", "json")
    telemetry.configure_logging()
    stream_handlers = [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.StreamHandler) and not handler.__class__.__module__.startswith("_pytest.")
    ]
    assert len(stream_handlers) == 1
    assert isinstance(stream_handlers[0].formatter, telemetry.CloudLoggingJsonFormatter)


def test_cloud_logging_json_formatter_emits_severity_and_active_span_correlation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    formatter = telemetry.CloudLoggingJsonFormatter()
    record_outside_span = logging.LogRecord(
        name="orders_mcp.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=42,
        msg="Order lookup matched order_id=%s",
        args=("A-1001",),
        exc_info=None,
    )
    plain_json = json.loads(formatter.format(record_outside_span))
    assert plain_json["severity"] == "INFO"
    assert plain_json["message"] == "Order lookup matched order_id=A-1001"
    assert plain_json["logger"] == "orders_mcp.test"
    assert plain_json["time"].endswith("Z")
    assert "logging.googleapis.com/trace" not in plain_json

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "agw-demo-proj")
    provider = otel_sdk_trace.TracerProvider()
    tracer = provider.get_tracer("orders-mcp-test")
    with tracer.start_as_current_span("handle-order") as span:
        span_ctx = span.get_span_context()
        record_in_span = logging.LogRecord(
            name="orders_mcp.store",
            level=logging.WARNING,
            pathname=__file__,
            lineno=55,
            msg="Order lookup missed for order_id=%s",
            args=("A-9999",),
            exc_info=None,
        )
        correlated_json = json.loads(formatter.format(record_in_span))

    assert correlated_json["severity"] == "WARNING"
    assert correlated_json["logging.googleapis.com/trace"] == (
        f"projects/agw-demo-proj/traces/{span_ctx.trace_id:032x}"
    )
    assert correlated_json["logging.googleapis.com/spanId"] == f"{span_ctx.span_id:016x}"
    assert correlated_json["logging.googleapis.com/trace_sampled"] is True
    provider.shutdown()


async def test_native_mcp_client_session_over_asgi_transport() -> None:
    asgi_app = server.create_app()
    async with asgi_app.router.lifespan_context(asgi_app):
        transport = httpx.ASGITransport(app=asgi_app)
        async with (
            httpx.AsyncClient(
                transport=transport,
                base_url="https://agent.agw-demo.example.com",
            ) as http_client,
            mcp_streamable_http.streamable_http_client(
                "https://agent.agw-demo.example.com/",
                http_client=http_client,
                terminate_on_close=False,
            ) as (read_stream, write_stream, _),
            mcp_session.ClientSession(read_stream, write_stream) as session,
        ):
            init_result = await session.initialize()
            assert init_result.serverInfo.name == "orders-mcp"

            tools_result = await session.list_tools()
            tool_names = {tool.name for tool in tools_result.tools}
            assert tool_names == {"get_order_status", "cancel_order"}

            status_result = await session.call_tool("get_order_status", {"order_id": "A-1001"})
            assert status_result.isError is False
            status_payload = _extract_first_text(status_result.content)
            assert status_payload["order_id"] == "A-1001"
            assert status_payload["status"] == "SHIPPED"

            cancel_result = await session.call_tool("cancel_order", {"order_id": "A-1001"})
            assert cancel_result.isError is False
            cancel_payload = _extract_first_text(cancel_result.content)
            assert cancel_payload["order_id"] == "A-1001"
            assert cancel_payload["status"] == "CANCELLED"

            repeat_cancel = await session.call_tool("cancel_order", {"order_id": "A-1001"})
            assert repeat_cancel.isError is True


@pytest.mark.parametrize("tracing_enabled", [True, False])
def test_main_configures_telemetry_runs_factory_and_shuts_down_provider(
    monkeypatch: pytest.MonkeyPatch,
    tracing_enabled: bool,
) -> None:
    events: list[str] = []
    uvicorn_kwargs: dict[str, Any] = {}

    class _FakeProvider:
        def shutdown(self) -> None:
            events.append("shutdown")

    fake_provider = _FakeProvider() if tracing_enabled else None

    def _fake_load_dotenv() -> bool:
        events.append("dotenv")
        return True

    def _fake_configure_telemetry() -> Any:
        events.append("telemetry")
        return fake_provider

    def _fake_uvicorn_run(app_target: Any, **kwargs: Any) -> None:
        events.append("uvicorn")
        uvicorn_kwargs["app_target"] = app_target
        uvicorn_kwargs.update(kwargs)

    monkeypatch.setenv("PORT", "9091")
    monkeypatch.setattr("orders_mcp.server.dotenv.load_dotenv", _fake_load_dotenv)
    monkeypatch.setattr("orders_mcp.server.telemetry.configure_telemetry", _fake_configure_telemetry)
    monkeypatch.setattr("orders_mcp.server.uvicorn.run", _fake_uvicorn_run)

    server.main()

    expected_events = (
        ["dotenv", "telemetry", "uvicorn", "shutdown"] if tracing_enabled else ["dotenv", "telemetry", "uvicorn"]
    )
    assert events == expected_events
    assert uvicorn_kwargs == {
        "app_target": "orders_mcp.server:create_app",
        "factory": True,
        "host": "0.0.0.0",
        "port": 9091,
    }
