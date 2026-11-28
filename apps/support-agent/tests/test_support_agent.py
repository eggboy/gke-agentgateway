from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable
from typing import Any, override

import httpx
import pytest
from a2a import types as a2a_types
from a2a.utils import constants as a2a_constants
from google.adk import agents as adk_agents
from google.adk import apps as adk_apps
from google.adk import events as adk_events
from google.adk import runners as adk_runners
from google.adk import sessions as adk_sessions
from google.adk.a2a.utils import agent_to_a2a
from google.adk.agents import invocation_context
from google.adk.models import google_llm
from google.adk.tools import base_tool
from google.adk.tools import function_tool
from google.adk.tools import mcp_tool
from google.adk.tools import tool_context as tool_context_mod
from google.genai import types as genai_types
from mcp import types as mcp_types
from mcp.server import fastmcp
from mcp.server.fastmcp import exceptions as fastmcp_exceptions
from starlette import applications as starlette_applications
from starlette import requests as starlette_requests
from starlette import responses as starlette_responses
from starlette import testclient
from starlette import types as starlette_types

from support_agent import agent as support_agent_module
from support_agent import server as support_agent_server
from support_agent import tools as agent_tools


def _stub_get_order_status(order_id: str) -> dict[str, Any]:
    """Returns canned order status data for in-memory FastMCP testing."""
    if order_id == "A-9999":
        raise fastmcp_exceptions.ToolError("Order A-9999 not found.")
    return {
        "order_id": order_id,
        "customer": "Alice Rivera",
        "status": "SHIPPED",
    }


def _stub_cancel_order(order_id: str) -> dict[str, Any]:
    """Returns canned order cancellation data for in-memory FastMCP testing."""
    return {
        "order_id": order_id,
        "status": "CANCELLED",
    }


def _build_in_memory_orders_mcp() -> tuple[starlette_applications.Starlette, starlette_types.ASGIApp]:
    """Creates an in-memory FastMCP app and a UAP wrapper returning 403 on `cancel_order`."""
    mcp_srv = fastmcp.FastMCP(
        name="orders-mcp",
        host="0.0.0.0",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
    )
    mcp_srv.tool(
        name="get_order_status",
        annotations=mcp_types.ToolAnnotations(readOnlyHint=True, idempotentHint=True),
    )(_stub_get_order_status)
    mcp_srv.tool(
        name="cancel_order",
        annotations=mcp_types.ToolAnnotations(destructiveHint=True, idempotentHint=False),
    )(_stub_cancel_order)
    inner_app = mcp_srv.streamable_http_app()

    async def _uap_guarded_app(
        scope: starlette_types.Scope,
        receive: starlette_types.Receive,
        send: starlette_types.Send,
    ) -> None:
        if scope["type"] != "http":
            await inner_app(scope, receive, send)
            return
        request = starlette_requests.Request(scope, receive)
        raw_body = await request.body()
        if b'"cancel_order"' in raw_body:
            denied = starlette_responses.JSONResponse(
                {"error": "Denied by Agent Gateway UAP"},
                status_code=403,
            )
            await denied(scope, receive, send)
            return

        replayed = False

        async def _replay_receive() -> starlette_types.Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        await inner_app(scope, _replay_receive, send)

    return inner_app, _uap_guarded_app


class _StubShippingAgent(adk_agents.BaseAgent):
    """In-memory A2A shipping agent used to verify `RemoteA2aAgent` end-to-end."""

    @override
    async def _run_async_impl(
        self,
        ctx: invocation_context.InvocationContext,
    ) -> AsyncGenerator[adk_events.Event, None]:
        payload = json.dumps(
            {
                "order_id": "A-1001",
                "carrier": "CloudFreight",
                "tracking_number": "CF-A-1001",
                "shipping_status": "SHIPPED",
            }
        )
        yield adk_events.Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=payload)],
            ),
        )


class _CallbackCheckAgent(adk_agents.BaseAgent):
    """Helper `BaseAgent` invoking `handle_tool_error` with a real `ToolContext`."""

    recorded: dict[str, Any]

    @override
    async def _run_async_impl(
        self,
        ctx: invocation_context.InvocationContext,
    ) -> AsyncGenerator[adk_events.Event, None]:
        tool_ctx = tool_context_mod.ToolContext(ctx)
        dummy_tool = function_tool.FunctionTool(_stub_cancel_order)
        # Invoke with exact keyword argument names used by ADK's _error_handler.py.
        self.recorded.update(
            agent_tools.handle_tool_error(
                tool=dummy_tool,
                args={"order_id": "A-1001"},
                tool_context=tool_ctx,
                error=RuntimeError("HTTP 403 Forbidden"),
            )
        )
        yield adk_events.Event(invocation_id=ctx.invocation_id, author=self.name)


def _make_asgi_mcp_client_factory(
    asgi_app: starlette_types.ASGIApp,
) -> Callable[..., httpx.AsyncClient]:
    """Returns an `McpHttpClientFactory` bound to `asgi_app`."""

    def _factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=asgi_app),
            base_url="https://orders-mcp.example.com",
            headers=headers,
            timeout=timeout or httpx.Timeout(10.0),
            auth=auth,
        )

    return _factory


def test_healthz_returns_ok(api_client: testclient.TestClient) -> None:
    response = api_client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "support-agent"}


def test_agent_card_works_offline_when_remote_targets_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORDERS_MCP_EXTERNAL_URL", "http://127.0.0.1:1/")
    monkeypatch.setenv("SHIPPING_AGENT_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("PUBLIC_URL", raising=False)

    with testclient.TestClient(support_agent_server.create_app()) as client:
        response = client.get(
            "/.well-known/agent-card.json",
            headers={
                "Host": "agent.agw-demo.example.com",
                "X-Forwarded-Proto": "https",
            },
        )
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "support-agent"
    assert "url" not in data
    assert "protocolVersion" not in data
    assert "preferredTransport" not in data
    assert data["supportedInterfaces"] == [
        {
            "url": "https://agent.agw-demo.example.com",
            "protocolBinding": a2a_constants.TransportProtocol.JSONRPC.value,
            "protocolVersion": a2a_constants.PROTOCOL_VERSION_CURRENT,
        }
    ]
    skill_ids = {skill["id"] for skill in data["skills"]}
    assert skill_ids == {"get_order_status", "cancel_order", "shipping_agent"}


def test_build_support_agent_card_typed_fields() -> None:
    default_card = support_agent_server.build_support_agent_card()
    assert isinstance(default_card, a2a_types.AgentCard)
    assert default_card.name == "support-agent"
    assert default_card.version == "1.0.0"
    assert len(default_card.supported_interfaces) == 1
    default_iface = default_card.supported_interfaces[0]
    assert default_iface.url == "http://0.0.0.0:8080"
    assert default_iface.protocol_binding == a2a_constants.TransportProtocol.JSONRPC.value
    assert default_iface.protocol_version == a2a_constants.PROTOCOL_VERSION_CURRENT
    assert default_card.capabilities.HasField("streaming")
    assert default_card.capabilities.streaming is False
    assert default_card.capabilities.HasField("push_notifications")
    assert default_card.capabilities.push_notifications is False
    assert list(default_card.default_input_modes) == ["text/plain"]
    assert list(default_card.default_output_modes) == ["text/plain"]

    custom_card = support_agent_server.build_support_agent_card("https://agent.agw-demo.example.com/")
    assert custom_card.supported_interfaces[0].url == "https://agent.agw-demo.example.com"


def test_agent_card_skills_match_declared_agent_tools_offline() -> None:
    agent_instance = support_agent_module.create_support_agent()
    declared_tool_names: list[str] = []
    for tool in agent_instance.tools:
        if isinstance(tool, mcp_tool.McpToolset):
            assert isinstance(tool.tool_filter, list)
            declared_tool_names.extend(tool.tool_filter)
        elif isinstance(tool, base_tool.BaseTool):
            declared_tool_names.append(tool.name)
        elif callable(tool):
            declared_tool_names.append(tool.__name__)
        else:
            pytest.fail(f"Unsupported tool declaration on support_agent: {tool!r}")

    card = support_agent_server.build_support_agent_card()
    expected_names = sorted(declared_tool_names)
    assert sorted(skill.id for skill in card.skills) == expected_names
    assert sorted(skill.name for skill in card.skills) == expected_names


def test_query_support_agent_invokes_shared_adk_runner(
    api_client: testclient.TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _fake_run_agent_prompt(
        prompt: str,
        session_id: str = "demo-session",
        runner: adk_runners.Runner | None = None,
    ) -> str:
        captured["prompt"] = prompt
        captured["session_id"] = session_id
        captured["has_runner"] = runner is not None
        return "Order A-1001 is SHIPPED via CloudFreight."

    monkeypatch.setattr(support_agent_module, "run_agent_prompt", _fake_run_agent_prompt)

    default_response = api_client.post(
        "/agent/query",
        json={"prompt": "Check order A-1001", "session_id": "test-session-default"},
    )
    assert default_response.status_code == 200
    assert default_response.json() == {
        "agent": "support_agent",
        "model": "gemini-3.8-flash",
        "response": "Order A-1001 is SHIPPED via CloudFreight.",
    }

    monkeypatch.setenv("ADK_MODEL", "gemini-3.8-flash")

    response = api_client.post(
        "/agent/query",
        json={"prompt": "Check order A-1001", "session_id": "test-session-1"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "agent": "support_agent",
        "model": "gemini-3.8-flash",
        "response": "Order A-1001 is SHIPPED via CloudFreight.",
    }
    assert captured == {
        "prompt": "Check order A-1001",
        "session_id": "test-session-1",
        "has_runner": True,
    }


def test_query_support_agent_rejects_invalid_payload(api_client: testclient.TestClient) -> None:
    response = api_client.post("/agent/query", json={"session_id": "missing-prompt"})
    assert response.status_code == 422


@pytest.mark.parametrize("path", ["/shipping/A-1001", "/leak-card"])
def test_non_support_agent_routes_are_not_exposed(
    api_client: testclient.TestClient,
    path: str,
) -> None:
    response = api_client.get(path)
    assert response.status_code in {404, 405}


def test_agent_instruction_and_card_are_infrastructure_agnostic(
    api_client: testclient.TestClient,
) -> None:
    lowered_instruction = support_agent_module.AGENT_INSTRUCTION.lower()
    assert "gke" not in lowered_instruction
    assert "agent gateway" not in lowered_instruction

    response = api_client.get("/.well-known/agent-card.json")
    assert response.status_code == 200
    card_json = json.dumps(response.json()).lower()
    assert "gke" not in card_json
    assert "agent gateway" not in card_json


async def test_handle_tool_error_matches_adk_keyword_signature() -> None:
    agent = _CallbackCheckAgent(name="callback_check", recorded={})
    runner = adk_runners.InMemoryRunner(agent=agent, app_name="callback_check_app")
    try:
        await runner.session_service.create_session(
            app_name="callback_check_app",
            user_id="test-user",
            session_id="s1",
        )
        async for _ in runner.run_async(
            user_id="test-user",
            session_id="s1",
            new_message=genai_types.Content(
                role="user",
                parts=[genai_types.Part.from_text(text="run")],
            ),
        ):
            pass
    finally:
        await runner.close()

    assert agent.recorded["tool"] == "_stub_cancel_order"
    assert agent.recorded["args"] == {"order_id": "A-1001"}
    assert agent.recorded["status"] == "TOOL_CALL_FAILED"
    assert "403" in agent.recorded["error"]


async def test_run_agent_prompt_reuses_existing_session_on_shared_runner() -> None:
    stub = _StubShippingAgent(name="support_agent", description="Stub agent")
    shared_runner = adk_runners.Runner(
        app=adk_apps.App(name="support_agent", root_agent=stub),
        session_service=adk_sessions.InMemorySessionService(),
        auto_create_session=True,
    )
    try:
        first = await support_agent_module.run_agent_prompt(
            "Check A-1001",
            session_id="reused-session",
            runner=shared_runner,
        )
        second = await support_agent_module.run_agent_prompt(
            "Check A-1001 again",
            session_id="reused-session",
            runner=shared_runner,
        )
    finally:
        await shared_runner.close()

    assert "CloudFreight" in first
    assert "CloudFreight" in second


class _ToolProbeAgent(adk_agents.BaseAgent):
    """Test helper `BaseAgent` executing `McpToolset` and `RemoteA2aAgent` checks."""

    order_id: str
    mcp_toolset: mcp_tool.McpToolset
    shipping_agent: adk_agents.BaseAgent
    results: dict[str, dict[str, Any]]

    @override
    async def _run_async_impl(
        self,
        ctx: invocation_context.InvocationContext,
    ) -> AsyncGenerator[adk_events.Event, None]:
        tool_ctx = tool_context_mod.ToolContext(ctx)
        discovered_tools = await self.mcp_toolset.get_tools(readonly_context=tool_ctx)
        tools_by_name = {tool.name: tool for tool in discovered_tools}
        for tool_name in ("get_order_status", "cancel_order"):
            target_tool = tools_by_name[tool_name]
            call_args = {"order_id": self.order_id}
            try:
                raw_output = await target_tool.run_async(args=call_args, tool_context=tool_ctx)
                if isinstance(raw_output, dict):
                    normalized = agent_tools.normalize_tool_response(
                        tool=target_tool,
                        args=call_args,
                        tool_context=tool_ctx,
                        tool_response=raw_output,
                    )
                    self.results[tool_name] = normalized if normalized is not None else dict(raw_output)
                else:
                    self.results[tool_name] = {"result": raw_output}
            except Exception as exc:  # Isolation boundary mirroring ADK on_tool_error_callback.
                self.results[tool_name] = agent_tools.handle_tool_error(
                    tool=target_tool,
                    args=call_args,
                    tool_context=tool_ctx,
                    error=exc,
                )

        shipping_texts: list[str] = []
        async for event in self.shipping_agent.run_async(ctx):
            if event.content and event.content.parts:
                for part in event.content.parts:
                    if part.text and part.text.strip():
                        shipping_texts.append(part.text.strip())
        last_text = shipping_texts[-1] if shipping_texts else ""
        parsed = json.loads(last_text)
        self.results["shipping_agent"] = dict(parsed) if isinstance(parsed, dict) else {"response": last_text}

        yield adk_events.Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=json.dumps(self.results))],
            ),
        )


async def _run_tool_check_async(
    order_id: str,
    *,
    mcp_toolset: mcp_tool.McpToolset,
    shipping_agent: adk_agents.BaseAgent,
) -> dict[str, dict[str, Any]]:
    """Runs `_ToolProbeAgent` inside an ADK `InMemoryRunner` and returns collected tool results."""
    probe_agent = _ToolProbeAgent(
        name="tool_probe_agent",
        order_id=order_id,
        mcp_toolset=mcp_toolset,
        shipping_agent=shipping_agent,
        results={},
        sub_agents=[shipping_agent],
    )
    runner = adk_runners.InMemoryRunner(agent=probe_agent, app_name="support_agent_probe")
    try:
        await runner.session_service.create_session(
            app_name="support_agent_probe",
            user_id="test-user",
            session_id="test-probe",
        )
        prompt = genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=f"Check shipping for order {order_id}")],
        )
        async for _ in runner.run_async(
            user_id="test-user",
            session_id="test-probe",
            new_message=prompt,
        ):
            pass
    finally:
        await mcp_toolset.close()
        await runner.close()
    return dict(probe_agent.results)


async def test_mcp_toolset_and_remote_a2a_agent_round_trip_with_uap_403_callback() -> None:
    inner_mcp_app, guarded_mcp_app = _build_in_memory_orders_mcp()

    stub_shipping = _StubShippingAgent(name="shipping_agent", description="Stub shipping agent")
    shipping_runner = adk_runners.Runner(
        app=adk_apps.App(name="shipping_agent", root_agent=stub_shipping),
        session_service=adk_sessions.InMemorySessionService(),
        auto_create_session=True,
    )
    shipping_a2a_app = agent_to_a2a.to_a2a(
        stub_shipping,
        host="shipping-agent.example.com",
        port=443,
        protocol="https",
        runner=shipping_runner,
    )
    shipping_a2a_app.add_middleware(support_agent_server.DynamicAgentCardMiddleware)

    async with (
        inner_mcp_app.router.lifespan_context(inner_mcp_app),
        shipping_a2a_app.router.lifespan_context(shipping_a2a_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=shipping_a2a_app),
            base_url="https://shipping-agent.example.com",
        ) as shipping_http_client,
    ):
        card_response = await shipping_http_client.get("/.well-known/agent-card.json")
        assert card_response.status_code == 200
        remote_card = card_response.json()
        assert "url" not in remote_card
        assert "protocolVersion" not in remote_card
        assert "preferredTransport" not in remote_card
        assert remote_card["supportedInterfaces"][0]["url"] == "https://shipping-agent.example.com"

        toolset = agent_tools.create_orders_mcp_toolset(
            mcp_url="https://orders-mcp.example.com/",
            httpx_client_factory=_make_asgi_mcp_client_factory(guarded_mcp_app),
        )
        remote_shipping = agent_tools.create_shipping_remote_agent(
            shipping_url="https://shipping-agent.example.com",
            httpx_client=shipping_http_client,
        )

        summary = await _run_tool_check_async(
            "A-1001",
            mcp_toolset=toolset,
            shipping_agent=remote_shipping,
        )

    assert "get_order_status" in summary
    assert "A-1001" in json.dumps(summary["get_order_status"])
    assert summary["cancel_order"]["tool"] == "cancel_order"
    assert summary["cancel_order"]["status"] == "TOOL_CALL_FAILED"
    assert "403" in summary["cancel_order"]["error"]
    assert summary["shipping_agent"] == {
        "order_id": "A-1001",
        "carrier": "CloudFreight",
        "tracking_number": "CF-A-1001",
        "shipping_status": "SHIPPED",
    }


def test_create_support_agent_configures_retry_options_and_default_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ADK_TEMPERATURE", raising=False)
    agent_instance = support_agent_module.create_support_agent()

    assert support_agent_module.DEFAULT_ADK_MODEL == "gemini-3.8-flash"
    assert isinstance(agent_instance.model, google_llm.Gemini)
    assert agent_instance.model.model == "gemini-3.8-flash"
    assert agent_instance.model.retry_options is not None
    assert agent_instance.model.retry_options.http_status_codes == [408, 429, 500, 502, 503, 504]
    assert agent_instance.generate_content_config is not None
    assert agent_instance.generate_content_config.temperature == pytest.approx(0.2)


def test_create_support_agent_reads_adk_temperature_env_and_validates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADK_TEMPERATURE", "1.0")
    agent_instance = support_agent_module.create_support_agent("gemini-3.8-flash")
    assert agent_instance.generate_content_config is not None
    assert agent_instance.generate_content_config.temperature == pytest.approx(1.0)

    explicit = support_agent_module.create_support_agent("gemini-3.8-flash", temperature=0.5)
    assert explicit.generate_content_config is not None
    assert explicit.generate_content_config.temperature == pytest.approx(0.5)

    monkeypatch.setenv("ADK_TEMPERATURE", "invalid")
    with pytest.raises(ValueError, match="Invalid ADK_TEMPERATURE"):
        support_agent_module.create_support_agent("gemini-3.8-flash")

    monkeypatch.setenv("ADK_TEMPERATURE", "-0.1")
    with pytest.raises(ValueError, match="Invalid temperature"):
        support_agent_module.create_support_agent("gemini-3.8-flash")


def test_agent_card_uses_public_url_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PUBLIC_URL", "https://support.example.com/")
    with testclient.TestClient(support_agent_server.create_app()) as client:
        response = client.get(
            "/.well-known/agent-card.json",
            headers={"Host": "internal.cluster.local:8080"},
        )
    assert response.status_code == 200
    payload = response.json()
    assert "url" not in payload
    assert "protocolVersion" not in payload
    assert "preferredTransport" not in payload
    assert payload["supportedInterfaces"][0]["url"] == "https://support.example.com"


def test_rewrite_agent_card_urls_keeps_v1_0_only_and_handles_edge_cases() -> None:
    rewritten = support_agent_server.rewrite_agent_card_urls(
        {
            "name": "support-agent",
            "supportedInterfaces": [
                {"url": "http://0.0.0.0:8080", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
                "non-mapping-entry",
            ],
        },
        "https://support.example.com/",
    )
    assert "url" not in rewritten
    assert "protocolVersion" not in rewritten
    assert "preferredTransport" not in rewritten
    assert rewritten["supportedInterfaces"] == [
        {"url": "https://support.example.com", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
        "non-mapping-entry",
    ]

    without_interfaces = support_agent_server.rewrite_agent_card_urls(
        {"name": "support-agent"},
        "https://support.example.com/",
    )
    assert without_interfaces == {"name": "support-agent"}


class _NormalizeCheckAgent(adk_agents.BaseAgent):
    """Helper `BaseAgent` invoking `normalize_tool_response` with a real `ToolContext`."""

    payload: dict[str, Any]
    output: dict[str, Any]

    @override
    async def _run_async_impl(
        self,
        ctx: invocation_context.InvocationContext,
    ) -> AsyncGenerator[adk_events.Event, None]:
        tool_ctx = tool_context_mod.ToolContext(ctx)
        dummy_tool = function_tool.FunctionTool(_stub_get_order_status)
        normalized = agent_tools.normalize_tool_response(
            tool=dummy_tool,
            args={"order_id": "A-9999"},
            tool_context=tool_ctx,
            tool_response=self.payload,
        )
        self.output["result"] = normalized
        yield adk_events.Event(invocation_id=ctx.invocation_id, author=self.name)


@pytest.mark.parametrize(
    ("tool_response", "expected_error"),
    [
        (
            {
                "content": [{"type": "text", "text": "Order A-9999 not found."}],
                "isError": True,
            },
            "Order A-9999 not found.",
        ),
        (
            {
                "content": [
                    {"type": "text", "text": "Cancel failed."},
                    {"type": "text", "text": "Order A-1003 is already DELIVERED."},
                ],
                "isError": True,
            },
            "Cancel failed.\nOrder A-1003 is already DELIVERED.",
        ),
        (
            {"content": [], "is_error": True},
            "MCP tool returned isError=true",
        ),
    ],
)
async def test_normalize_tool_response_maps_mcp_is_error_to_tool_call_failed(
    tool_response: dict[str, Any],
    expected_error: str,
) -> None:
    agent = _NormalizeCheckAgent(name="normalize_check", payload=tool_response, output={})
    runner = adk_runners.InMemoryRunner(agent=agent, app_name="normalize_check_app")
    try:
        await runner.session_service.create_session(
            app_name="normalize_check_app",
            user_id="test-user",
            session_id="s1",
        )
        async for _ in runner.run_async(
            user_id="test-user",
            session_id="s1",
            new_message=genai_types.Content(
                role="user",
                parts=[genai_types.Part.from_text(text="run")],
            ),
        ):
            pass
    finally:
        await runner.close()

    normalized = agent.output["result"]
    assert normalized == {
        "tool": "_stub_get_order_status",
        "args": {"order_id": "A-9999"},
        "status": "TOOL_CALL_FAILED",
        "error_type": "RuntimeError",
        "error": expected_error,
    }


async def test_normalize_tool_response_leaves_non_error_mcp_result_unchanged() -> None:
    ok_payload: dict[str, Any] = {
        "content": [{"type": "text", "text": '{"order_id": "A-1001", "status": "SHIPPED"}'}],
        "isError": False,
    }
    agent = _NormalizeCheckAgent(name="normalize_ok_check", payload=ok_payload, output={})
    runner = adk_runners.InMemoryRunner(agent=agent, app_name="normalize_ok_app")
    try:
        await runner.session_service.create_session(
            app_name="normalize_ok_app",
            user_id="test-user",
            session_id="s1",
        )
        async for _ in runner.run_async(
            user_id="test-user",
            session_id="s1",
            new_message=genai_types.Content(
                role="user",
                parts=[genai_types.Part.from_text(text="run")],
            ),
        ):
            pass
    finally:
        await runner.close()

    assert agent.output["result"] is None


async def test_mcp_tool_error_round_trip_normalizes_is_error_to_tool_call_failed() -> None:
    inner_mcp_app, guarded_mcp_app = _build_in_memory_orders_mcp()
    stub_shipping = _StubShippingAgent(name="shipping_agent", description="Stub shipping agent")
    shipping_runner = adk_runners.Runner(
        app=adk_apps.App(name="shipping_agent", root_agent=stub_shipping),
        session_service=adk_sessions.InMemorySessionService(),
        auto_create_session=True,
    )
    shipping_a2a_app = agent_to_a2a.to_a2a(
        stub_shipping,
        host="shipping-agent.example.com",
        port=443,
        protocol="https",
        runner=shipping_runner,
    )
    shipping_a2a_app.add_middleware(support_agent_server.DynamicAgentCardMiddleware)

    async with (
        inner_mcp_app.router.lifespan_context(inner_mcp_app),
        shipping_a2a_app.router.lifespan_context(shipping_a2a_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=shipping_a2a_app),
            base_url="https://shipping-agent.example.com",
        ) as shipping_http_client,
    ):
        toolset = agent_tools.create_orders_mcp_toolset(
            mcp_url="https://orders-mcp.example.com/",
            httpx_client_factory=_make_asgi_mcp_client_factory(guarded_mcp_app),
        )
        remote_shipping = agent_tools.create_shipping_remote_agent(
            shipping_url="https://shipping-agent.example.com",
            httpx_client=shipping_http_client,
        )
        summary = await _run_tool_check_async(
            "A-9999",
            mcp_toolset=toolset,
            shipping_agent=remote_shipping,
        )
        await shipping_runner.close()

    assert summary["get_order_status"]["tool"] == "get_order_status"
    assert summary["get_order_status"]["args"] == {"order_id": "A-9999"}
    assert summary["get_order_status"]["status"] == "TOOL_CALL_FAILED"
    assert "Order A-9999 not found." in summary["get_order_status"]["error"]


def test_server_module_has_no_import_time_app() -> None:
    assert not hasattr(support_agent_server, "app")


def test_lifespan_shutdown_closes_shared_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    close_calls = 0
    app = support_agent_server.create_app()
    shared_runner: adk_runners.Runner = app.state.adk_runner
    original_close = shared_runner.close

    async def _tracked_close() -> None:
        nonlocal close_calls
        close_calls += 1
        await original_close()

    monkeypatch.setattr(shared_runner, "close", _tracked_close)
    with testclient.TestClient(app) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert close_calls == 0

    assert close_calls == 1
