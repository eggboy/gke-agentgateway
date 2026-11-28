from __future__ import annotations

import io
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.exporter import cloud_trace
from opentelemetry.instrumentation import httpx as httpx_instrumentation
from opentelemetry.sdk import trace as sdk_trace
from opentelemetry.sdk.trace.export import in_memory_span_exporter
from starlette import testclient

from support_agent import server as support_agent_server
from support_agent import telemetry
from support_agent import tools as agent_tools


def test_configure_telemetry_stays_off_by_default_and_sets_privacy_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OTEL_TO_CLOUD", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", raising=False)
    monkeypatch.delenv("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", raising=False)

    provider = telemetry.configure_telemetry(set_global_provider=False)
    assert provider is None
    assert telemetry.get_active_tracer_provider() is None
    assert os.environ["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] == "NO_CONTENT"
    assert os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] == "false"


def test_configure_telemetry_preserves_explicit_privacy_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "SPAN_ONLY")
    monkeypatch.setenv("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", "true")
    monkeypatch.delenv("OTEL_TO_CLOUD", raising=False)

    telemetry.configure_telemetry(set_global_provider=False)
    assert os.environ["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] == "SPAN_ONLY"
    assert os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] == "true"


def test_configure_telemetry_warns_when_project_id_missing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)

    with caplog.at_level(logging.WARNING, logger=telemetry.__name__):
        provider = telemetry.configure_telemetry(set_global_provider=False)

    assert provider is None
    assert "GOOGLE_CLOUD_PROJECT is unset" in caplog.text


def test_configure_telemetry_builds_cloud_trace_exporter_when_project_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeCloudTraceExporter(in_memory_span_exporter.InMemorySpanExporter):
        def __init__(self, project_id: str | None = None) -> None:
            super().__init__()
            captured["project_id"] = project_id

    monkeypatch.setattr(cloud_trace, "CloudTraceSpanExporter", _FakeCloudTraceExporter)
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")

    provider = telemetry.configure_telemetry(set_global_provider=False)
    assert provider is not None
    try:
        assert captured["project_id"] == "demo-project-123"
    finally:
        provider.shutdown()


def test_configure_telemetry_handles_exporter_init_failure_gracefully(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _failing_exporter(project_id: str | None = None) -> Any:
        del project_id
        raise RuntimeError("DefaultCredentialsError: ADC unavailable")

    monkeypatch.setattr(cloud_trace, "CloudTraceSpanExporter", _failing_exporter)
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")

    with caplog.at_level(logging.WARNING, logger=telemetry.__name__):
        provider = telemetry.configure_telemetry(set_global_provider=False)

    assert provider is None
    assert telemetry.get_active_tracer_provider() is None
    assert "Failed to initialize CloudTraceSpanExporter" in caplog.text


def test_configure_telemetry_guards_global_tracer_provider_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = in_memory_span_exporter.InMemorySpanExporter()
    existing_provider = sdk_trace.TracerProvider()
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: existing_provider)
    set_calls: list[Any] = []
    monkeypatch.setattr(trace, "set_tracer_provider", set_calls.append)

    provider = telemetry.configure_telemetry(
        span_exporter=exporter,
        set_global_provider=True,
    )
    assert provider is not None
    try:
        assert set_calls == []
    finally:
        existing_provider.shutdown()
        provider.shutdown()


def test_asgi_middleware_exports_server_spans_and_excludes_healthz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = in_memory_span_exporter.InMemorySpanExporter()
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")

    provider = telemetry.configure_telemetry(
        span_exporter=exporter,
        set_global_provider=False,
    )
    assert provider is not None
    try:
        with testclient.TestClient(support_agent_server.create_app(tracer_provider=provider)) as client:
            health_resp = client.get("/healthz")
            assert health_resp.status_code == 200
            provider.force_flush()
            assert exporter.get_finished_spans() == ()

            card_resp = client.get("/.well-known/agent-card.json")
            assert card_resp.status_code == 200
            provider.force_flush()
            spans = exporter.get_finished_spans()
            assert len(spans) >= 1
            assert any("/.well-known/agent-card.json" in span.name or span.attributes for span in spans)
    finally:
        provider.shutdown()


def test_json_log_formatter_includes_cloud_trace_fields_when_span_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")
    stream = io.StringIO()
    handler = telemetry.configure_logging("json", stream=stream)
    test_logger = logging.getLogger("support_agent.test_json")

    provider = sdk_trace.TracerProvider()
    tracer = provider.get_tracer(__name__)
    try:
        test_logger.info("outside span")
        with tracer.start_as_current_span("order-lookup") as span:
            ctx = span.get_span_context()
            expected_trace = f"projects/demo-project-123/traces/{ctx.trace_id:032x}"
            expected_span_id = f"{ctx.span_id:016x}"
            test_logger.warning("inside span order=%s", "A-1001")
    finally:
        provider.shutdown()
        telemetry.configure_logging("text")
        del handler

    lines = [json.loads(line) for line in stream.getvalue().strip().splitlines()]
    assert len(lines) == 2

    outside = lines[0]
    assert outside["severity"] == "INFO"
    assert outside["message"] == "outside span"
    assert outside["logger"] == "support_agent.test_json"
    assert outside["time"].endswith("Z")
    assert "logging.googleapis.com/trace" not in outside

    inside = lines[1]
    assert inside["severity"] == "WARNING"
    assert inside["message"] == "inside span order=A-1001"
    assert inside["logger"] == "support_agent.test_json"
    assert inside["logging.googleapis.com/trace"] == expected_trace
    assert inside["logging.googleapis.com/spanId"] == expected_span_id
    assert isinstance(inside["logging.googleapis.com/trace_sampled"], bool)


class _AsyncBytesStream:
    """Minimal async byte stream satisfying `httpx.AsyncHTTPTransport` response reading."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._payload

    async def aclose(self) -> None:
        return None


class _CoreResponse:
    """Minimal response object returned by `_RecordingAsyncPool` and `_RecordingSyncPool`."""

    def __init__(self, stream: Any) -> None:
        self.status = 200
        self.headers = [(b"content-type", b"application/json")]
        self.stream = stream
        self.extensions: dict[str, Any] = {"http_version": b"HTTP/1.1"}


class _RecordingAsyncPool:
    """In-memory connection pool capturing wire headers sent by `httpx.AsyncHTTPTransport`."""

    def __init__(self) -> None:
        self.captured_headers: list[dict[str, str]] = []

    async def __aenter__(self) -> _RecordingAsyncPool:
        return self

    async def __aexit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        del exc_type, exc_value, traceback

    async def handle_async_request(self, request: Any) -> _CoreResponse:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in request.headers}
        self.captured_headers.append(headers)
        return _CoreResponse(stream=_AsyncBytesStream(b'{"ok":true}'))

    async def aclose(self) -> None:
        return None


class _RecordingSyncPool:
    """In-memory connection pool capturing wire headers sent by `httpx.HTTPTransport`."""

    def __init__(self) -> None:
        self.captured_headers: list[dict[str, str]] = []

    def __enter__(self) -> _RecordingSyncPool:
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        del exc_type, exc_value, traceback

    def handle_request(self, request: Any) -> _CoreResponse:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in request.headers}
        self.captured_headers.append(headers)
        stream: Iterator[bytes] = iter((b'{"ok":true}',))
        return _CoreResponse(stream=stream)

    def close(self) -> None:
        return None


async def test_httpx_instrumentation_stays_off_when_otel_to_cloud_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OTEL_TO_CLOUD", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)

    provider = telemetry.configure_telemetry(set_global_provider=False)
    assert provider is None
    assert httpx_instrumentation.HTTPXClientInstrumentor().is_instrumented_by_opentelemetry is False

    manual_provider = sdk_trace.TracerProvider()
    tracer = manual_provider.get_tracer(__name__)
    async_pool = _RecordingAsyncPool()
    try:
        async with agent_tools.create_swp_mcp_http_client() as client:
            assert isinstance(client._transport, httpx.AsyncHTTPTransport)
            monkeypatch.setattr(client._transport, "_pool", async_pool)
            with tracer.start_as_current_span("uninstrumented-parent"):
                resp = await client.get("https://orders-mcp.example.com/healthz")
                assert resp.status_code == 200
    finally:
        manual_provider.shutdown()

    assert len(async_pool.captured_headers) == 1
    assert "traceparent" not in async_pool.captured_headers[0]


async def test_outgoing_httpx_requests_propagate_w3c_traceparent_and_reset_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = in_memory_span_exporter.InMemorySpanExporter()
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")

    provider = telemetry.configure_telemetry(
        span_exporter=exporter,
        set_global_provider=False,
    )
    assert provider is not None
    assert httpx_instrumentation.HTTPXClientInstrumentor().is_instrumented_by_opentelemetry is True

    tracer = provider.get_tracer(__name__)
    async_pool = _RecordingAsyncPool()
    sync_pool = _RecordingSyncPool()

    async with httpx.AsyncClient(verify=agent_tools.get_ssl_context()) as async_client:
        assert isinstance(async_client._transport, httpx.AsyncHTTPTransport)
        monkeypatch.setattr(async_client._transport, "_pool", async_pool)

        with httpx.Client() as sync_client:
            assert isinstance(sync_client._transport, httpx.HTTPTransport)
            monkeypatch.setattr(sync_client._transport, "_pool", sync_pool)

            with tracer.start_as_current_span("support-agent-turn") as parent_span:
                expected_trace_id = f"{parent_span.get_span_context().trace_id:032x}"
                parent_span_id = parent_span.get_span_context().span_id

                async_resp = await async_client.post(
                    "https://shipping-agent.example.com/",
                    json={"jsonrpc": "2.0", "id": 1, "method": "message/send"},
                )
                assert async_resp.status_code == 200

                sync_resp = sync_client.get("https://aiplatform.googleapis.com/v1/models")
                assert sync_resp.status_code == 200

    provider.force_flush()
    finished_spans = exporter.get_finished_spans()
    client_spans = [span for span in finished_spans if span.kind == trace.SpanKind.CLIENT]
    assert len(client_spans) == 2
    exported_client_span_ids: set[str] = set()
    for client_span in client_spans:
        span_ctx = client_span.get_span_context()
        assert span_ctx is not None
        assert f"{span_ctx.trace_id:032x}" == expected_trace_id
        assert client_span.parent is not None
        assert client_span.parent.span_id == parent_span_id
        exported_client_span_ids.add(f"{span_ctx.span_id:016x}")

    traceparent_pattern = re.compile(rf"^00-{expected_trace_id}-([0-9a-f]{{16}})-([0-9a-f]{{2}})$")
    async_traceparent = async_pool.captured_headers[0].get("traceparent", "")
    sync_traceparent = sync_pool.captured_headers[0].get("traceparent", "")
    async_match = traceparent_pattern.match(async_traceparent)
    sync_match = traceparent_pattern.match(sync_traceparent)
    assert async_match is not None, f"Unexpected async traceparent={async_traceparent!r}"
    assert sync_match is not None, f"Unexpected sync traceparent={sync_traceparent!r}"
    assert int(async_match.group(2), 16) & 0x01 == 0x01
    assert int(sync_match.group(2), 16) & 0x01 == 0x01
    assert {async_match.group(1), sync_match.group(1)} == exported_client_span_ids

    # Resetting telemetry uninstruments httpx cleanly for subsequent tests.
    telemetry.reset_active_tracer_provider()
    assert httpx_instrumentation.HTTPXClientInstrumentor().is_instrumented_by_opentelemetry is False

    post_reset_pool = _RecordingAsyncPool()
    manual_provider = sdk_trace.TracerProvider()
    try:
        async with httpx.AsyncClient() as uninstrumented_client:
            assert isinstance(uninstrumented_client._transport, httpx.AsyncHTTPTransport)
            monkeypatch.setattr(uninstrumented_client._transport, "_pool", post_reset_pool)
            with manual_provider.get_tracer(__name__).start_as_current_span("after-reset"):
                await uninstrumented_client.get("https://shipping-agent.example.com/healthz")
    finally:
        manual_provider.shutdown()

    assert "traceparent" not in post_reset_pool.captured_headers[0]


class _InMemoryMcpJsonRpcPool:
    """In-memory `httpcore` async pool answering Streamable HTTP MCP JSON-RPC calls."""

    def __init__(self) -> None:
        self.recorded_requests: list[tuple[str, dict[str, str], dict[str, Any] | None]] = []

    async def __aenter__(self) -> _InMemoryMcpJsonRpcPool:
        return self

    async def __aexit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        del exc_type, exc_value, traceback

    async def aclose(self) -> None:
        return None

    async def handle_async_request(self, request: Any) -> _CoreResponse:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in request.headers}
        raw_chunks = [chunk async for chunk in request.stream]
        raw_body = b"".join(raw_chunks)
        body: dict[str, Any] | None = json.loads(raw_body.decode("utf-8")) if raw_body else None
        rpc_method = str(body.get("method", request.method.decode("latin-1"))) if isinstance(body, dict) else "HTTP"
        self.recorded_requests.append((rpc_method, headers, body))

        if not isinstance(body, dict) or "id" not in body:
            resp = _CoreResponse(stream=_AsyncBytesStream(b""))
            resp.status = 202
            resp.headers = []
            return resp

        req_id = body["id"]
        if rpc_method == "initialize":
            rpc_result: dict[str, Any] = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "orders-mcp", "version": "0.1.0"},
            }
        elif rpc_method == "tools/list":
            rpc_result = {
                "tools": [
                    {
                        "name": "get_order_status",
                        "description": "Get order status",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"order_id": {"type": "string"}},
                            "required": ["order_id"],
                        },
                    }
                ]
            }
        else:
            args = body.get("params", {}).get("arguments", {})
            rpc_result = {
                "content": [{"type": "text", "text": json.dumps({"order_id": args.get("order_id"), "status": "OK"})}],
                "isError": False,
            }

        encoded = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": rpc_result}).encode("utf-8")
        resp = _CoreResponse(stream=_AsyncBytesStream(encoded))
        resp.headers = [(b"content-type", b"application/json"), (b"mcp-session-id", b"pooled-session-1")]
        return resp


async def test_pooled_mcp_toolset_propagates_each_turn_traceparent_and_never_reuses_stale_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = in_memory_span_exporter.InMemorySpanExporter()
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")

    provider = telemetry.configure_telemetry(span_exporter=exporter, set_global_provider=False)
    assert provider is not None
    tracer = provider.get_tracer(__name__)

    mcp_pool = _InMemoryMcpJsonRpcPool()
    created_clients: list[httpx.AsyncClient] = []

    def _pooled_swp_client_factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        client = agent_tools.create_swp_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
        assert isinstance(client._transport, agent_tools.McpTraceContextTransport)
        monkeypatch.setattr(client._transport, "_pool", mcp_pool)
        created_clients.append(client)
        return client

    toolset = agent_tools.create_orders_mcp_toolset(
        mcp_url="https://orders-mcp.example.com/",
        httpx_client_factory=_pooled_swp_client_factory,
    )
    try:
        # Turn 1 opens the pooled MCP session under trace_1.
        with tracer.start_as_current_span("turn-1") as span_1:
            trace_1_id = f"{span_1.get_span_context().trace_id:032x}"
            tools_turn_1 = await toolset.get_tools()
            assert len(tools_turn_1) == 1
            res_1 = await tools_turn_1[0].run_async(args={"order_id": "A-1001"}, tool_context=None)
            assert "A-1001" in json.dumps(res_1)

        # Turn 2 reuses the exact same pooled MCP session/client under a brand-new root trace_2.
        with tracer.start_as_current_span("turn-2", context=otel_context.Context()) as span_2:
            trace_2_id = f"{span_2.get_span_context().trace_id:032x}"
            assert trace_2_id != trace_1_id
            tools_turn_2 = await toolset.get_tools()
            assert len(tools_turn_2) == 1
            res_2 = await tools_turn_2[0].run_async(args={"order_id": "A-1002"}, tool_context=None)
            assert "A-1002" in json.dumps(res_2)
    finally:
        await toolset.close()

    # Confirm both turns shared a single pooled httpx.AsyncClient / SessionContext.
    assert len(created_clients) == 1

    tool_calls = [(headers, body) for method, headers, body in mcp_pool.recorded_requests if method == "tools/call"]
    assert len(tool_calls) == 2
    assert trace_1_id in tool_calls[0][0]["traceparent"]
    assert trace_2_id in tool_calls[1][0]["traceparent"]
    assert trace_1_id not in tool_calls[1][0]["traceparent"]

    # Requests without `params._meta` (such as `tools/list`) run under an empty OpenTelemetry context.
    list_calls = [headers for method, headers, _ in mcp_pool.recorded_requests if method == "tools/list"]
    assert len(list_calls) == 2
    assert trace_1_id not in list_calls[0].get("traceparent", "")
    assert trace_1_id not in list_calls[1].get("traceparent", "")
    assert trace_2_id not in list_calls[1].get("traceparent", "")
