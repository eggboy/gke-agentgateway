from __future__ import annotations

import json
import os
import pathlib
from collections.abc import AsyncGenerator, Callable
from typing import Any, override

import httpx
import pytest
from google.adk import agents as adk_agents
from google.adk import apps as adk_apps
from google.adk import events as adk_events
from google.adk import runners as adk_runners
from google.adk import sessions as adk_sessions
from google.adk.a2a.utils import agent_to_a2a
from google.adk.agents import invocation_context
from google.adk.evaluation import agent_evaluator
from google.adk.evaluation import eval_case
from google.adk.evaluation import eval_config
from google.adk.evaluation import eval_set
from google.adk.evaluation import hallucinations_v1
from google.adk.evaluation import rubric_based_final_response_quality_v1
from google.adk.evaluation import trajectory_evaluator
from google.adk.tools import agent_tool
from google.genai import types as genai_types
from mcp import types as mcp_types
from mcp.server import fastmcp
from mcp.server.fastmcp import exceptions as fastmcp_exceptions
from starlette import applications as starlette_applications
from starlette import requests as starlette_requests
from starlette import responses as starlette_responses
from starlette import types as starlette_types

from support_agent import agent as support_agent_module
from support_agent import server as support_agent_server
from support_agent import tools as agent_tools

EVAL_DIR = pathlib.Path(__file__).resolve().parent / "eval"
EVALSET_PATH = EVAL_DIR / "support_agent.evalset.json"
EVAL_CONFIG_PATH = EVAL_DIR / "test_config.json"


def _build_eval_orders_mcp() -> tuple[starlette_applications.Starlette, starlette_types.ASGIApp]:
    """Builds an in-memory Orders MCP server with `ToolError` on unknown IDs and 403 on `cancel_order`."""
    mcp_srv = fastmcp.FastMCP(
        name="orders-mcp",
        host="0.0.0.0",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
    )

    def _get_order_status(order_id: str) -> dict[str, Any]:
        if order_id != "A-1001":
            raise fastmcp_exceptions.ToolError(f"Order {order_id} not found.")
        return {
            "order_id": "A-1001",
            "customer": "Alice Rivera",
            "status": "SHIPPED",
        }

    def _cancel_order(order_id: str) -> dict[str, Any]:
        return {
            "order_id": order_id,
            "status": "CANCELLED",
        }

    mcp_srv.tool(
        name="get_order_status",
        annotations=mcp_types.ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False),
    )(_get_order_status)
    mcp_srv.tool(
        name="cancel_order",
        annotations=mcp_types.ToolAnnotations(destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )(_cancel_order)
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


class _EvalShippingAgent(adk_agents.BaseAgent):
    """In-memory Shipping A2A stub used when live eval runs without external URLs."""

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


def _make_asgi_client_factory(
    asgi_app: starlette_types.ASGIApp,
) -> Callable[..., httpx.AsyncClient]:
    """Builds an `McpHttpClientFactory` backed by `asgi_app`."""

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


def test_eval_set_and_config_validate_offline() -> None:
    """Validates `support_agent.evalset.json` and `test_config.json` against ADK schemas offline."""
    assert EVALSET_PATH.is_file()
    assert EVAL_CONFIG_PATH.is_file()

    parsed_eval_set = eval_set.EvalSet.model_validate_json(EVALSET_PATH.read_text(encoding="utf-8"))
    assert parsed_eval_set.eval_set_id == "support_agent_core_evalset"
    assert len(parsed_eval_set.eval_cases) == 4

    declared_tools = set(agent_tools.ORDERS_MCP_TOOL_NAMES) | {agent_tools.SHIPPING_AGENT_NAME}
    referenced_tools: set[str] = set()
    for case in parsed_eval_set.eval_cases:
        assert case.session_input is not None
        assert case.session_input.app_name == "support_agent"
        assert case.conversation is not None
        assert len(case.conversation) >= 1
        assert case.rubrics is not None
        assert len(case.rubrics) >= 1
        for invocation in case.conversation:
            assert invocation.final_response is not None
            for call in eval_case.get_all_tool_calls(invocation.intermediate_data):
                assert call.name is not None
                assert call.name in declared_tools
                referenced_tools.add(call.name)

    assert referenced_tools == declared_tools

    raw_config = json.loads(EVAL_CONFIG_PATH.read_text(encoding="utf-8"))
    for judge_metric in ("rubric_based_final_response_quality_v1", "hallucinations_v1"):
        assert (
            raw_config["criteria"][judge_metric]["judge_model_options"]["judge_model"]
            == support_agent_module.DEFAULT_ADK_MODEL
        )

    parsed_config = eval_config.get_evaluation_criteria_or_default(str(EVAL_CONFIG_PATH))
    metrics = eval_config.get_eval_metrics_from_config(parsed_config)
    metrics_by_name = {metric.metric_name: metric for metric in metrics}
    assert {
        "tool_trajectory_avg_score",
        "rubric_based_final_response_quality_v1",
        "hallucinations_v1",
    }.issubset(metrics_by_name)

    trajectory_eval = trajectory_evaluator.TrajectoryEvaluator(
        eval_metric=metrics_by_name["tool_trajectory_avg_score"],
    )
    hallucination_eval = hallucinations_v1.HallucinationsV1Evaluator(
        eval_metric=metrics_by_name["hallucinations_v1"],
    )
    rubric_eval = rubric_based_final_response_quality_v1.RubricBasedFinalResponseQualityV1Evaluator(
        eval_metric=metrics_by_name["rubric_based_final_response_quality_v1"],
    )
    assert hallucination_eval is not None

    for case in parsed_eval_set.eval_cases:
        assert case.conversation is not None
        trajectory_result = trajectory_eval.evaluate_invocations(case.conversation, case.conversation)
        assert trajectory_result.overall_score == pytest.approx(1.0)
        rubric_eval.create_effective_rubrics_list(case.rubrics)
        assert len(rubric_eval.get_effective_rubrics_list()) >= 1


@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_EVAL") != "1",
    reason="Set RUN_LIVE_EVAL=1 to execute live ADK evaluation against Vertex AI / Gemini.",
)
async def test_support_agent_live_eval() -> None:
    """Runs ADK `AgentEvaluator.evaluate` against `support_agent` when `RUN_LIVE_EVAL=1`."""
    configured_mcp_url = os.environ.get("ORDERS_MCP_EXTERNAL_URL", "").strip()
    configured_shipping_url = os.environ.get("SHIPPING_AGENT_URL", "").strip()
    model_name = os.environ.get("ADK_MODEL", support_agent_module.DEFAULT_ADK_MODEL)

    if configured_mcp_url and configured_shipping_url:
        live_agent = support_agent_module.create_support_agent(
            model_name,
            mcp_url=configured_mcp_url,
            shipping_url=configured_shipping_url,
        )
        live_app = adk_apps.App(name="support_agent", root_agent=live_agent)
        await agent_evaluator.AgentEvaluator.evaluate(
            agent_module=live_app,
            eval_dataset_file_path_or_dir=str(EVALSET_PATH),
            num_runs=1,
        )
        return

    inner_mcp_app, guarded_mcp_app = _build_eval_orders_mcp()
    stub_shipping = _EvalShippingAgent(name="shipping_agent", description="Stub shipping agent")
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
        orders_toolset = agent_tools.create_orders_mcp_toolset(
            mcp_url="https://orders-mcp.example.com/",
            httpx_client_factory=_make_asgi_client_factory(guarded_mcp_app),
        )
        remote_shipping = agent_tools.create_shipping_remote_agent(
            shipping_url="https://shipping-agent.example.com",
            httpx_client=shipping_http_client,
        )
        eval_agent = adk_agents.Agent(
            name="support_agent",
            model=support_agent_module.create_gemini_model(model_name),
            description="Customer support agent for order inquiries and shipping carrier tracking.",
            instruction=support_agent_module.AGENT_INSTRUCTION,
            generate_content_config=genai_types.GenerateContentConfig(
                temperature=support_agent_module.resolve_temperature(),
            ),
            tools=[
                orders_toolset,
                agent_tool.AgentTool(agent=remote_shipping),
            ],
            after_tool_callback=agent_tools.normalize_tool_response,
            on_tool_error_callback=agent_tools.handle_tool_error,
        )
        eval_app = adk_apps.App(name="support_agent", root_agent=eval_agent)
        try:
            await agent_evaluator.AgentEvaluator.evaluate(
                agent_module=eval_app,
                eval_dataset_file_path_or_dir=str(EVALSET_PATH),
                num_runs=1,
            )
        finally:
            await orders_toolset.close()
            await shipping_runner.close()
