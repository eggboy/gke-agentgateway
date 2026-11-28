from __future__ import annotations

import io
import json
import logging
import os
import pathlib
import uuid
from typing import Any

import httpx
import pytest
from a2a import types as a2a_types
from a2a.client import card_resolver
from a2a.client import client as a2a_client_mod
from a2a.client import client_factory as a2a_client_factory
from a2a.utils import constants as a2a_constants
from google.genai import types as genai_types
from opentelemetry import trace
from opentelemetry.exporter import cloud_trace as cloud_trace_exporter
from opentelemetry.sdk import trace as sdk_trace
from opentelemetry.sdk.trace import export as sdk_trace_export
from opentelemetry.sdk.trace.export import in_memory_span_exporter
from starlette import testclient

from shipping_agent import agent as shipping_agent_module
from shipping_agent import server
from shipping_agent import store
from shipping_agent import telemetry


async def _send_a2a_text(prompt: str) -> dict[str, Any]:
    """Sends `prompt` over the in-process A2A JSON-RPC client and parses the JSON reply."""
    asgi_app = server.create_app()
    async with asgi_app.router.lifespan_context(asgi_app):
        transport = httpx.ASGITransport(app=asgi_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://agw-shipping-agent.run.app",
        ) as http_client:
            resolver = card_resolver.A2ACardResolver(
                httpx_client=http_client,
                base_url="https://agw-shipping-agent.run.app",
            )
            card = await resolver.get_agent_card()
            factory = a2a_client_factory.ClientFactory(
                a2a_client_mod.ClientConfig(httpx_client=http_client),
            )
            client = factory.create(card)

            request_msg = a2a_types.SendMessageRequest(
                message=a2a_types.Message(
                    message_id=str(uuid.uuid4()),
                    role=a2a_types.Role.ROLE_USER,
                    parts=[a2a_types.Part(text=prompt)],
                )
            )
            collected_texts: list[str] = []
            async for stream_item in client.send_message(request_msg):
                if stream_item.HasField("task"):
                    for artifact in stream_item.task.artifacts:
                        for part in artifact.parts:
                            if part.text:
                                collected_texts.append(part.text)
                    if stream_item.task.status.HasField("message"):
                        for part in stream_item.task.status.message.parts:
                            if part.text:
                                collected_texts.append(part.text)
                elif stream_item.HasField("artifact_update"):
                    for part in stream_item.artifact_update.artifact.parts:
                        if part.text:
                            collected_texts.append(part.text)
                elif stream_item.HasField("status_update"):
                    if stream_item.status_update.status.HasField("message"):
                        for part in stream_item.status_update.status.message.parts:
                            if part.text:
                                collected_texts.append(part.text)
                elif stream_item.HasField("message"):
                    for part in stream_item.message.parts:
                        if part.text:
                            collected_texts.append(part.text)

            assert collected_texts
            parsed: dict[str, Any] = json.loads(collected_texts[-1])
            return parsed


def test_healthz_returns_ok(api_client: testclient.TestClient) -> None:
    response = api_client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "shipping-agent"}


def test_legacy_rest_route_not_mounted_by_default(api_client: testclient.TestClient) -> None:
    response = api_client.get("/shipping/A-1001")
    assert response.status_code == 404


def test_legacy_rest_route_not_mounted_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_LEGACY_REST", "false")
    with testclient.TestClient(server.create_app()) as client:
        response = client.get("/shipping/A-1001")
        assert response.status_code == 404


@pytest.mark.parametrize(
    ("order_id", "expected_order_id", "expected_carrier", "expected_tracking", "expected_status"),
    [
        ("A-1001", "A-1001", "CloudFreight", "CF-A-1001", "SHIPPED"),
        ("a-1001", "A-1001", "CloudFreight", "CF-A-1001", "SHIPPED"),
        ("A-1002", "A-1002", "CloudFreight", "CF-A-1002", "PROCESSING"),
        ("a-1002", "A-1002", "CloudFreight", "CF-A-1002", "PROCESSING"),
        ("A-1003", "A-1003", "CloudFreight", "CF-A-1003", "DELIVERED"),
        ("A-9999", "A-9999", "NONE", "UNASSIGNED", "NOT_FOUND"),
        ("a-9999", "A-9999", "NONE", "UNASSIGNED", "NOT_FOUND"),
    ],
)
def test_shipping_endpoint_returns_carrier_metadata(
    legacy_rest_client: testclient.TestClient,
    order_id: str,
    expected_order_id: str,
    expected_carrier: str,
    expected_tracking: str,
    expected_status: str,
) -> None:
    response = legacy_rest_client.get(f"/shipping/{order_id}")
    assert response.status_code == 200
    assert response.json() == {
        "order_id": expected_order_id,
        "carrier": expected_carrier,
        "tracking_number": expected_tracking,
        "shipping_status": expected_status,
    }


@pytest.mark.parametrize("malformed_id", ["bad-id", "12345", "A-", "B-1001", "A-1001-extra"])
def test_shipping_endpoint_rejects_malformed_order_id_with_400(
    legacy_rest_client: testclient.TestClient,
    caplog: pytest.LogCaptureFixture,
    malformed_id: str,
) -> None:
    with caplog.at_level(logging.INFO, logger="shipping_agent"):
        response = legacy_rest_client.get(f"/shipping/{malformed_id}")
    assert response.status_code == 400
    assert "Invalid order_id" in response.json()["detail"]
    assert malformed_id not in caplog.text


@pytest.mark.parametrize(
    ("raw_text", "expected"),
    [
        ("Track order A-1001", "A-1001"),
        ("a-1002", "A-1002"),
        ("Please check shipment a-1003 right now.", "A-1003"),
        ("Where is my package?", None),
        ("Order 1001 without prefix", None),
        ("   ", None),
    ],
)
def test_extract_order_id_handles_valid_and_missing_ids(
    raw_text: str,
    expected: str | None,
) -> None:
    content = genai_types.Content(role="user", parts=[genai_types.Part.from_text(text=raw_text)])
    assert shipping_agent_module.extract_order_id(content) == expected


def test_extract_order_id_returns_none_for_empty_content() -> None:
    assert shipping_agent_module.extract_order_id(None) is None
    assert shipping_agent_module.extract_order_id(genai_types.Content(role="user", parts=[])) is None


def test_store_normalizes_case_and_never_logs_malformed_input(
    caplog: pytest.LogCaptureFixture,
) -> None:
    matched = store.lookup_shipping_status("a-1002")
    assert matched.order_id == "A-1002"
    assert matched.shipping_status == "PROCESSING"

    secret_text = "raw-prompt-with-secret-4111"
    with caplog.at_level(logging.INFO):
        invalid = store.lookup_shipping_status(secret_text)
    assert invalid == store.ShippingStatusResponse(
        order_id="UNKNOWN",
        carrier="NONE",
        tracking_number="UNASSIGNED",
        shipping_status="INVALID_ORDER_ID",
    )
    assert secret_text not in caplog.text


def test_build_shipping_agent_card_typed_fields() -> None:
    card = server.build_shipping_agent_card("https://shipping.example.com/")
    assert shipping_agent_module.SHIPPING_AGENT_NAME == "shipping_agent"
    assert server.SHIPPING_AGENT_CARD_NAME == "shipping-agent"
    assert card.name == server.SHIPPING_AGENT_CARD_NAME
    assert card.description == shipping_agent_module.SHIPPING_AGENT_DESCRIPTION
    assert card.version == "1.0.0"
    assert len(card.supported_interfaces) == 1
    iface = card.supported_interfaces[0]
    assert iface.url == "https://shipping.example.com"
    assert iface.protocol_binding == a2a_constants.TransportProtocol.JSONRPC.value
    assert iface.protocol_version == a2a_constants.PROTOCOL_VERSION_CURRENT
    assert card.capabilities.streaming is True
    assert card.capabilities.push_notifications is False
    assert list(card.default_input_modes) == ["text/plain"]
    assert list(card.default_output_modes) == ["text/plain"]
    assert len(card.skills) == 1
    skill = card.skills[0]
    assert skill.id == "track_shipment"
    assert skill.name == "track_shipment"
    assert "order_id" in skill.description
    assert "shipping_status" in skill.description
    assert list(skill.tags) == ["shipping", "tracking", "carrier"]
    assert len(skill.examples) >= 1


def test_agent_card_rewrites_url_from_forwarded_headers(
    api_client: testclient.TestClient,
) -> None:
    response = api_client.get(
        "/.well-known/agent-card.json",
        headers={
            "Host": "agw-shipping-agent.run.app",
            "X-Forwarded-Proto": "https",
        },
    )
    assert response.status_code == 200
    card = response.json()
    assert card["name"] == "shipping-agent"
    assert card["version"] == "1.0.0"
    assert "url" not in card
    assert "protocolVersion" not in card
    assert "preferredTransport" not in card
    assert card["supportedInterfaces"] == [
        {
            "url": "https://agw-shipping-agent.run.app",
            "protocolBinding": a2a_constants.TransportProtocol.JSONRPC.value,
            "protocolVersion": a2a_constants.PROTOCOL_VERSION_CURRENT,
        }
    ]
    assert card["skills"][0]["id"] == "track_shipment"


def test_agent_card_prefers_public_url_env_override(
    api_client: testclient.TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PUBLIC_URL", "https://custom-shipping.example.com")
    response = api_client.get("/.well-known/agent-card.json")
    assert response.status_code == 200
    card = response.json()
    assert card["name"] == "shipping-agent"
    assert "url" not in card
    assert "protocolVersion" not in card
    assert "preferredTransport" not in card
    assert card["supportedInterfaces"][0]["url"] == "https://custom-shipping.example.com"


def test_rewrite_agent_card_urls_keeps_v1_0_only_and_handles_edge_cases() -> None:
    rewritten = server.rewrite_agent_card_urls(
        {
            "name": "shipping-agent",
            "supportedInterfaces": [
                {"url": "http://0.0.0.0:8080", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
                "non-mapping-entry",
            ],
        },
        "https://agw-shipping-agent.run.app/",
    )
    assert "url" not in rewritten
    assert "protocolVersion" not in rewritten
    assert "preferredTransport" not in rewritten
    assert rewritten["supportedInterfaces"] == [
        {"url": "https://agw-shipping-agent.run.app", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
        "non-mapping-entry",
    ]

    without_interfaces = server.rewrite_agent_card_urls(
        {"name": "shipping-agent"},
        "https://agw-shipping-agent.run.app/",
    )
    assert without_interfaces == {"name": "shipping-agent"}


def test_shipping_agent_card_manifest_matches_live_agent_card(
    api_client: testclient.TestClient,
) -> None:
    manifest_path = pathlib.Path(__file__).resolve().parents[3] / "manifests/gcp/shipping-agent-card.json"
    manifest_card = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest_card["name"] == "shipping-agent"
    assert "url" not in manifest_card
    assert "protocolVersion" not in manifest_card
    assert "preferredTransport" not in manifest_card
    assert manifest_card["supportedInterfaces"][0]["url"] == "${SHIPPING_AGENT_URL}"

    response = api_client.get("/.well-known/agent-card.json")
    assert response.status_code == 200
    live_card = response.json()
    assert live_card["name"] == "shipping-agent"
    expected_card = server.rewrite_agent_card_urls(live_card, "${SHIPPING_AGENT_URL}")
    assert manifest_card == expected_card

    rendered_card = server.rewrite_agent_card_urls(
        manifest_card,
        "https://agw-shipping-agent-123456789012.us-central1.run.app",
    )
    parsed_proto = card_resolver.parse_agent_card(rendered_card)
    assert parsed_proto.name == "shipping-agent"
    assert parsed_proto.supported_interfaces[0].url == "https://agw-shipping-agent-123456789012.us-central1.run.app"


async def test_a2a_message_send_returns_shipping_metadata() -> None:
    parsed = await _send_a2a_text("Track order A-1001")
    assert parsed == {
        "order_id": "A-1001",
        "carrier": "CloudFreight",
        "tracking_number": "CF-A-1001",
        "shipping_status": "SHIPPED",
    }


async def test_a2a_message_send_normalizes_lowercase_order_id() -> None:
    parsed = await _send_a2a_text("a-1002")
    assert parsed == {
        "order_id": "A-1002",
        "carrier": "CloudFreight",
        "tracking_number": "CF-A-1002",
        "shipping_status": "PROCESSING",
    }


async def test_a2a_message_send_returns_invalid_order_id_without_logging_prompt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_prompt = "Where is my shipment sensitive-prompt-marker-9876?"
    with caplog.at_level(logging.INFO):
        parsed = await _send_a2a_text(raw_prompt)
    assert parsed == {
        "order_id": "UNKNOWN",
        "carrier": "NONE",
        "tracking_number": "UNASSIGNED",
        "shipping_status": "INVALID_ORDER_ID",
    }
    assert "sensitive-prompt-marker-9876" not in caplog.text


def test_server_has_no_import_time_app_and_closes_runner_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(server, "app")

    app = server.create_app()
    runner = app.state.adk_runner
    assert runner.app_name == "shipping_agent"
    closed = False
    original_close = runner.close

    async def _tracked_close() -> None:
        nonlocal closed
        closed = True
        await original_close()

    monkeypatch.setattr(runner, "close", _tracked_close)
    with testclient.TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert closed is False
    assert closed is True


def test_main_loads_dotenv_configures_telemetry_and_runs_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_order: list[str] = []
    uvicorn_kwargs: dict[str, Any] = {}

    def _fake_load_dotenv() -> bool:
        call_order.append("dotenv")
        return True

    def _fake_configure_telemetry() -> None:
        call_order.append("telemetry")

    def _fake_uvicorn_run(app_target: Any, **kwargs: Any) -> None:
        call_order.append("uvicorn")
        uvicorn_kwargs["app_target"] = app_target
        uvicorn_kwargs.update(kwargs)

    monkeypatch.setenv("PORT", "9090")
    monkeypatch.setattr("shipping_agent.server.dotenv.load_dotenv", _fake_load_dotenv)
    monkeypatch.setattr("shipping_agent.server.telemetry.configure_telemetry", _fake_configure_telemetry)
    monkeypatch.setattr("shipping_agent.server.uvicorn.run", _fake_uvicorn_run)

    server.main()

    assert call_order == ["dotenv", "telemetry", "uvicorn"]
    assert uvicorn_kwargs == {
        "app_target": "shipping_agent.server:create_app",
        "host": "0.0.0.0",
        "port": 9090,
        "factory": True,
    }


def test_configure_telemetry_sets_content_capture_defaults_and_warns_without_project(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", raising=False)
    monkeypatch.delenv("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", raising=False)
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)

    with caplog.at_level(logging.WARNING):
        provider = telemetry.configure_telemetry()

    assert provider is None
    assert telemetry.get_active_tracer_provider() is None
    assert "GOOGLE_CLOUD_PROJECT" in caplog.text
    assert os.environ["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] == "NO_CONTENT"
    assert os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] == "false"


def test_create_cloud_trace_exporter_passes_default_trace_service_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    exporter_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    fake_client = object()
    real_exporter_cls: Any = cloud_trace_exporter.CloudTraceSpanExporter

    def _fake_trace_service_client(*args: Any, **kwargs: Any) -> object:
        client_calls.append((args, kwargs))
        return fake_client

    def _spy_exporter(*args: Any, **kwargs: Any) -> sdk_trace_export.SpanExporter:
        exporter_calls.append((args, kwargs))
        instance: sdk_trace_export.SpanExporter = real_exporter_cls(*args, **kwargs)
        return instance

    def _forbid_default_client() -> None:
        raise AssertionError("_create_default_client must not be called")

    monkeypatch.setattr("shipping_agent.telemetry.trace_v2.TraceServiceClient", _fake_trace_service_client)
    monkeypatch.setattr("shipping_agent.telemetry.cloud_trace_exporter.CloudTraceSpanExporter", _spy_exporter)
    monkeypatch.setattr("shipping_agent.telemetry.cloud_trace_exporter._create_default_client", _forbid_default_client)

    exporter: Any = telemetry._create_cloud_trace_exporter("agw-demo-project")

    assert client_calls == [((), {})]
    _, client_kwargs = client_calls[0]
    assert "transport" not in client_kwargs
    assert "channel" not in client_kwargs
    assert "client_options" not in client_kwargs
    assert exporter_calls == [((), {"project_id": "agw-demo-project", "client": fake_client})]
    assert exporter.project_id == "agw-demo-project"
    assert exporter.client is fake_client


def test_configure_telemetry_installs_cloud_trace_exporter_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    exporter_kwargs_seen: list[dict[str, Any]] = []
    fake_client = object()
    real_exporter_cls: Any = cloud_trace_exporter.CloudTraceSpanExporter

    def _fake_trace_service_client(*args: Any, **kwargs: Any) -> object:
        client_calls.append((args, kwargs))
        return fake_client

    def _spy_exporter(*args: Any, **kwargs: Any) -> sdk_trace_export.SpanExporter:
        assert args == ()
        exporter_kwargs_seen.append(kwargs)
        instance: sdk_trace_export.SpanExporter = real_exporter_cls(**kwargs)
        return instance

    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "prod-agw-project")
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "CUSTOM")
    monkeypatch.setattr("shipping_agent.telemetry.trace_v2.TraceServiceClient", _fake_trace_service_client)
    monkeypatch.setattr("shipping_agent.telemetry.cloud_trace_exporter.CloudTraceSpanExporter", _spy_exporter)

    provider = telemetry.configure_telemetry()
    assert provider is not None
    try:
        assert client_calls == [((), {})]
        assert exporter_kwargs_seen == [{"project_id": "prod-agw-project", "client": fake_client}]
        assert os.environ["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] == "CUSTOM"
    finally:
        provider.shutdown()


@pytest.mark.parametrize("failing_stage", ["client", "exporter"])
def test_configure_telemetry_warns_and_disables_tracing_when_exporter_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing_stage: str,
) -> None:
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "no-adc-project")

    if failing_stage == "client":

        def _failing_client(*args: Any, **kwargs: Any) -> object:
            del args, kwargs
            raise RuntimeError("ADC unavailable for no-adc-project")

        def _unexpected_exporter(*, project_id: str, client: object) -> sdk_trace_export.SpanExporter:
            del project_id, client
            raise AssertionError("Exporter must not be instantiated when TraceServiceClient fails")

        monkeypatch.setattr("shipping_agent.telemetry.trace_v2.TraceServiceClient", _failing_client)
        monkeypatch.setattr(
            "shipping_agent.telemetry.cloud_trace_exporter.CloudTraceSpanExporter",
            _unexpected_exporter,
        )
    else:
        fake_client = object()

        def _ok_client(*args: Any, **kwargs: Any) -> object:
            del args, kwargs
            return fake_client

        def _failing_exporter(*, project_id: str, client: object) -> sdk_trace_export.SpanExporter:
            assert client is fake_client
            raise RuntimeError(f"ADC unavailable for {project_id}")

        monkeypatch.setattr("shipping_agent.telemetry.trace_v2.TraceServiceClient", _ok_client)
        monkeypatch.setattr(
            "shipping_agent.telemetry.cloud_trace_exporter.CloudTraceSpanExporter",
            _failing_exporter,
        )

    with caplog.at_level(logging.WARNING, logger="shipping_agent"):
        provider = telemetry.configure_telemetry()

    assert provider is None
    assert telemetry.get_active_tracer_provider() is None
    assert "Failed to initialize CloudTraceSpanExporter" in caplog.text
    assert "ADC unavailable for no-adc-project" in caplog.text


def test_asgi_telemetry_exports_request_spans_and_excludes_healthz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_TO_CLOUD", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")
    monkeypatch.setenv("ENABLE_LEGACY_REST", "true")

    exporter = in_memory_span_exporter.InMemorySpanExporter()
    processor = sdk_trace_export.SimpleSpanProcessor(exporter)
    provider = telemetry.configure_telemetry(
        span_exporter=exporter,
        span_processor=processor,
    )
    assert provider is not None

    with testclient.TestClient(server.create_app()) as client:
        health_resp = client.get("/healthz")
        assert health_resp.status_code == 200
        assert exporter.get_finished_spans() == ()

        ship_resp = client.get("/shipping/A-1001")
        assert ship_resp.status_code == 200

    spans = exporter.get_finished_spans()
    assert len(spans) >= 1
    server_spans = [s for s in spans if s.kind == trace.SpanKind.SERVER]
    assert len(server_spans) == 1
    assert "/healthz" not in server_spans[0].name


def test_json_log_formatter_includes_cloud_trace_fields_when_span_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOG_FORMAT", "json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")
    stream = io.StringIO()
    telemetry.configure_logging(stream=stream)

    test_logger = logging.getLogger("shipping_agent.test_json")
    test_logger.info("outside-span")

    provider = sdk_trace.TracerProvider()
    tracer = provider.get_tracer("test-tracer")
    with tracer.start_as_current_span("unit-span") as span:
        expected_ctx = span.get_span_context()
        test_logger.warning("inside-span code=%d", 200)

    lines = [json.loads(line) for line in stream.getvalue().strip().splitlines()]
    assert len(lines) == 2

    outside = lines[0]
    assert outside["severity"] == "INFO"
    assert outside["message"] == "outside-span"
    assert outside["logger"] == "shipping_agent.test_json"
    assert outside["time"].endswith("Z")
    assert "logging.googleapis.com/trace" not in outside

    inside = lines[1]
    assert inside["severity"] == "WARNING"
    assert inside["message"] == "inside-span code=200"
    assert inside["logger"] == "shipping_agent.test_json"
    assert inside["logging.googleapis.com/trace"] == (
        f"projects/demo-project-123/traces/{trace.format_trace_id(expected_ctx.trace_id)}"
    )
    assert inside["logging.googleapis.com/spanId"] == trace.format_span_id(expected_ctx.span_id)
    assert inside["logging.googleapis.com/trace_sampled"] is True


@pytest.mark.parametrize("path", ["/leak-card", "/agent/query"])
def test_unrelated_routes_are_not_exposed(api_client: testclient.TestClient, path: str) -> None:
    response = api_client.get(path)
    assert response.status_code in {404, 405}


def test_debug_headers_route_returns_404_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENABLE_DEBUG_HEADERS", raising=False)
    with testclient.TestClient(server.create_app()) as client:
        response = client.get("/debug/headers")
        assert response.status_code == 404


def test_debug_headers_route_returns_404_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_DEBUG_HEADERS", "false")
    with testclient.TestClient(server.create_app()) as client:
        response = client.get("/debug/headers")
        assert response.status_code == 404


@pytest.mark.parametrize("truthy_value", ["true", "1", "yes", "TRUE"])
def test_debug_headers_returns_ordered_lowercased_headers_with_duplicates(
    monkeypatch: pytest.MonkeyPatch,
    truthy_value: str,
) -> None:
    monkeypatch.setenv("ENABLE_DEBUG_HEADERS", truthy_value)
    exact_300_value = "a" * 300
    short_spiffe_value = 'By=spiffe://mesh.example/ns/agw/sa/router;URI="spiffe://mesh.example/ns/app/sa/caller"'
    with testclient.TestClient(server.create_app()) as client:
        response = client.get(
            "/debug/headers",
            headers=[
                ("X-Mixed-Case", "alpha"),
                ("X-Duplicate", "first-val"),
                ("x-duplicate", "second-val"),
                ("X-Boundary-300", exact_300_value),
                ("X-Short-Spiffe", short_spiffe_value),
            ],
        )

    assert response.status_code == 200
    payload = response.json()
    headers = payload["headers"]
    assert isinstance(headers, list)
    assert all(entry["name"] == entry["name"].lower() for entry in headers)

    custom_entries = [
        entry
        for entry in headers
        if entry["name"] in {"x-mixed-case", "x-duplicate", "x-boundary-300", "x-short-spiffe"}
    ]
    assert custom_entries == [
        {
            "name": "x-mixed-case",
            "length": 5,
            "value": "alpha",
            "masked": False,
            "spiffe_ids": [],
        },
        {
            "name": "x-duplicate",
            "length": 9,
            "value": "first-val",
            "masked": False,
            "spiffe_ids": [],
        },
        {
            "name": "x-duplicate",
            "length": 10,
            "value": "second-val",
            "masked": False,
            "spiffe_ids": [],
        },
        {
            "name": "x-boundary-300",
            "length": 300,
            "value": exact_300_value,
            "masked": False,
            "spiffe_ids": [],
        },
        {
            "name": "x-short-spiffe",
            "length": len(short_spiffe_value),
            "value": short_spiffe_value,
            "masked": False,
            "spiffe_ids": [
                "spiffe://mesh.example/ns/agw/sa/router",
                "spiffe://mesh.example/ns/app/sa/caller",
            ],
        },
    ]


@pytest.mark.parametrize(
    ("header_name", "raw_value", "secret_tail"),
    [
        ("Authorization", "Bearer super-secret-oauth-token-987654321", "oauth-token-987654321"),
        ("X-Goog-Access-Token", "ya29.a0AfH6SMB-secret-google-access-token", "secret-google-access-token"),
        ("X-Serverless-Authorization", "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.secret-jwt-body", "secret-jwt-body"),
        ("X-Long-Header", "z" * 301, "z" * 20),
    ],
)
def test_debug_headers_masks_credentials_and_301_char_values(
    monkeypatch: pytest.MonkeyPatch,
    header_name: str,
    raw_value: str,
    secret_tail: str,
) -> None:
    monkeypatch.setenv("ENABLE_DEBUG_HEADERS", "true")
    with testclient.TestClient(server.create_app()) as client:
        response = client.get("/debug/headers", headers=[(header_name, raw_value)])

    assert response.status_code == 200
    assert secret_tail not in response.text
    matching = [entry for entry in response.json()["headers"] if entry["name"] == header_name.lower()]
    assert matching == [
        {
            "name": header_name.lower(),
            "length": len(raw_value),
            "value": f"{raw_value[:16]}...",
            "masked": True,
            "spiffe_ids": [],
        }
    ]


def test_debug_headers_extracts_spiffe_ids_from_masked_long_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_DEBUG_HEADERS", "true")
    cert_hash = "a" * 260
    long_xfcc = (
        f"Hash={cert_hash};"
        'Cert="-----BEGIN%20CERTIFICATE-----";'
        "By=spiffe://prod-proj.svc.id.goog/ns/agw-system/sa/shipping-agent;"
        'URI="spiffe://prod-proj.svc.id.goog/ns/istio-ingress/sa/agent-gateway",'
        "By=spiffe://prod-proj.svc.id.goog/ns/agw-system/sa/shipping-agent;"
        "URI=spiffe://partner.svc.id.goog/ns/orders/sa/support-agent"
    )
    assert len(long_xfcc) > 300

    with testclient.TestClient(server.create_app()) as client:
        response = client.get("/debug/headers", headers=[("X-Forwarded-Client-Cert", long_xfcc)])

    assert response.status_code == 200
    matching = [entry for entry in response.json()["headers"] if entry["name"] == "x-forwarded-client-cert"]
    assert matching == [
        {
            "name": "x-forwarded-client-cert",
            "length": len(long_xfcc),
            "value": f"{long_xfcc[:16]}...",
            "masked": True,
            "spiffe_ids": [
                "spiffe://prod-proj.svc.id.goog/ns/agw-system/sa/shipping-agent",
                "spiffe://prod-proj.svc.id.goog/ns/istio-ingress/sa/agent-gateway",
                "spiffe://prod-proj.svc.id.goog/ns/agw-system/sa/shipping-agent",
                "spiffe://partner.svc.id.goog/ns/orders/sa/support-agent",
            ],
        }
    ]
