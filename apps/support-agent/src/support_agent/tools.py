"""Native ADK MCP toolset, RemoteA2aAgent, and error-callback factories."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import ssl
from collections.abc import Callable, Mapping
from typing import Any, override

import httpx
from a2a.client import client as a2a_client_mod
from a2a.client import client_factory as a2a_client_factory
from google.adk.agents import remote_a2a_agent
from google.adk.tools import base_tool
from google.adk.tools import mcp_tool
from google.adk.tools import tool_context as tool_context_mod
from mcp.shared import exceptions as mcp_exceptions
from opentelemetry import context as otel_context
from opentelemetry import propagate
from opentelemetry import trace

logger = logging.getLogger(__name__)

DEFAULT_SWP_CA_CERT = "/etc/swp-ca/swp-ca.pem"
DEFAULT_EXTERNAL_MCP_URL = "http://orders-mcp:8080/"
DEFAULT_SHIPPING_AGENT_URL = "http://shipping-agent:8080"
ORDERS_MCP_TOOL_NAMES = ("get_order_status", "cancel_order")
SHIPPING_AGENT_NAME = "shipping_agent"


def get_ssl_context() -> ssl.SSLContext:
    """Builds an `ssl.SSLContext` trusting system CAs plus the Secure Web Proxy CA."""
    ssl_context = ssl.create_default_context()
    swp_ca_path = pathlib.Path(os.environ.get("SWP_CA_CERT", DEFAULT_SWP_CA_CERT))
    if swp_ca_path.is_file():
        ssl_context.load_verify_locations(cafile=str(swp_ca_path))
        logger.debug("Loaded SWP CA certificate from %s", swp_ca_path)
    return ssl_context


def _extract_jsonrpc_meta_context(raw_body: bytes) -> otel_context.Context:
    """Extracts W3C trace context from JSON-RPC `params._meta`, or returns an empty `Context`."""
    empty = otel_context.Context()
    if not raw_body:
        return empty
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, ValueError):
        return empty
    params = payload.get("params") if isinstance(payload, Mapping) else None
    meta = params.get("_meta") if isinstance(params, Mapping) else None
    if not isinstance(meta, Mapping):
        return empty
    carrier = {key: value for key, value in meta.items() if isinstance(key, str) and isinstance(value, str)}
    extracted = propagate.extract(carrier, context=empty)
    return extracted if trace.get_current_span(extracted).get_span_context().is_valid else empty


class McpTraceContextTransport(httpx.AsyncHTTPTransport):
    """`AsyncHTTPTransport` scoping each MCP request to its JSON-RPC `params._meta` trace context.

    Pooled `McpToolset` sessions send requests from a background task that snapshots the first
    turn's `contextvars`; attaching `params._meta` (or an empty `Context`) isolates each call.
    """

    @override
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        ctx = (
            _extract_jsonrpc_meta_context(await request.aread()) if request.method == "POST" else otel_context.Context()
        )
        token = otel_context.attach(ctx)
        try:
            return await super().handle_async_request(request)
        finally:
            otel_context.detach(token)


def create_swp_mcp_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
) -> httpx.AsyncClient:
    """Creates an `httpx.AsyncClient` configured with the Secure Web Proxy CA bundle.

    Args:
        headers: Optional default HTTP headers supplied by the MCP session manager.
        timeout: Optional request timeout configuration.
        auth: Optional `httpx.Auth` handler.

    Returns:
        Configured `httpx.AsyncClient` trusting system and SWP CAs and propagating
        per-request MCP `params._meta` trace contexts.
    """
    resolved_timeout = timeout if timeout is not None else httpx.Timeout(30.0)
    ssl_context = get_ssl_context()
    return httpx.AsyncClient(
        headers=headers,
        timeout=resolved_timeout,
        auth=auth,
        verify=ssl_context,
        transport=McpTraceContextTransport(verify=ssl_context),
        follow_redirects=True,
    )


def create_orders_mcp_toolset(
    mcp_url: str | None = None,
    httpx_client_factory: Callable[..., httpx.AsyncClient] | None = None,
) -> mcp_tool.McpToolset:
    """Builds an ADK `McpToolset` connected to the external Orders MCP Streamable HTTP server.

    Args:
        mcp_url: Optional override URL for the Orders MCP endpoint.
        httpx_client_factory: Optional custom `httpx.AsyncClient` factory (used in tests).

    Returns:
        Configured `McpToolset` using `StreamableHTTPConnectionParams`.
    """
    resolved_url = mcp_url or os.environ.get("ORDERS_MCP_EXTERNAL_URL", DEFAULT_EXTERNAL_MCP_URL)
    factory = httpx_client_factory if httpx_client_factory is not None else create_swp_mcp_http_client
    return mcp_tool.McpToolset(
        connection_params=mcp_tool.StreamableHTTPConnectionParams(
            url=resolved_url,
            terminate_on_close=False,
            httpx_client_factory=factory,
        ),
        tool_filter=list(ORDERS_MCP_TOOL_NAMES),
    )


def create_shipping_remote_agent(
    shipping_url: str | None = None,
    httpx_client: httpx.AsyncClient | None = None,
) -> remote_a2a_agent.RemoteA2aAgent:
    """Builds an ADK `RemoteA2aAgent` targeting the registered A2A Shipping Agent.

    Args:
        shipping_url: Optional override base URL for the Shipping Agent service.
        httpx_client: Optional custom `httpx.AsyncClient` (used in tests).

    Returns:
        Configured `RemoteA2aAgent` resolving `/.well-known/agent-card.json`.
    """
    base_url = (shipping_url or os.environ.get("SHIPPING_AGENT_URL", DEFAULT_SHIPPING_AGENT_URL)).rstrip("/")
    client = (
        httpx_client
        if httpx_client is not None
        else httpx.AsyncClient(verify=get_ssl_context(), timeout=httpx.Timeout(30.0))
    )
    factory = a2a_client_factory.ClientFactory(
        a2a_client_mod.ClientConfig(httpx_client=client),
    )
    return remote_a2a_agent.RemoteA2aAgent(
        name=SHIPPING_AGENT_NAME,
        description=(
            "Partner shipping agent that looks up carrier and tracking details for an order ID (such as A-1001)."
        ),
        agent_card=f"{base_url}{remote_a2a_agent.AGENT_CARD_WELL_KNOWN_PATH}",
        a2a_client_factory=factory,
    )


def handle_tool_error(
    tool: base_tool.BaseTool,
    args: dict[str, Any],
    tool_context: tool_context_mod.ToolContext,
    error: Exception,
) -> dict[str, Any]:
    """Converts HTTP/MCP/A2A tool execution errors into structured tool responses.

    ADK invokes `on_tool_error_callback` with keyword arguments (`tool`, `args`,
    `tool_context`, `error`). Returning a dictionary prevents an unhandled exception
    from aborting the LLM turn when a remote tool call fails or returns HTTP 401/403.

    Args:
        tool: The ADK tool instance whose invocation raised `error`.
        args: Arguments passed to the tool by the model.
        tool_context: Active ADK `ToolContext` for the invocation.
        error: Exception raised by the underlying MCP or A2A transport.

    Returns:
        Structured error dictionary surfaced back to the Gemini model.
    """
    del tool_context  # Unused.
    error_kind = "mcp_error" if isinstance(error, mcp_exceptions.McpError) else type(error).__name__
    logger.warning(
        "Tool %s failed (%s): %s",
        tool.name,
        error_kind,
        error,
    )
    return {
        "tool": tool.name,
        "args": dict(args),
        "status": "TOOL_CALL_FAILED",
        "error_type": error_kind,
        "error": str(error),
    }


def _extract_mcp_error_text(tool_response: Mapping[str, Any]) -> str:
    """Extracts joined text blocks from an MCP `CallToolResult` error payload."""
    content = tool_response.get("content")
    if isinstance(content, list):
        texts: list[str] = []
        for item in content:
            if isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    texts.append(text.strip())
            elif isinstance(item, str) and item.strip():
                texts.append(item.strip())
        if texts:
            return "\n".join(texts)
    structured = tool_response.get("structuredContent")
    if structured is not None:
        return str(structured)
    return "MCP tool returned isError=true"


def normalize_tool_response(
    tool: base_tool.BaseTool,
    args: dict[str, Any],
    tool_context: tool_context_mod.ToolContext,
    tool_response: dict[str, Any],
) -> dict[str, Any] | None:
    """Normalizes inline `McpTool` transport errors and MCP `isError` results into `TOOL_CALL_FAILED`.

    ADK 2.x `McpTool.run_async` catches mid-call HTTP errors and returns
    `{"error": "..."}` rather than raising, and MCP servers report domain errors
    as `CallToolResult(isError=True, content=[...])`. This `after_tool_callback`
    ensures raised exceptions, inline error dicts, and MCP `isError` results all
    produce the same `TOOL_CALL_FAILED` structure.

    Args:
        tool: The ADK tool instance that produced `tool_response`.
        args: Arguments passed to the tool.
        tool_context: Active ADK `ToolContext` for the invocation.
        tool_response: Raw dictionary returned by the tool.

    Returns:
        Normalized error dictionary when `tool_response` carries an `error` key
        or `isError: True` (`is_error: True`), otherwise `None` to keep the
        original tool response unchanged.
    """
    if not isinstance(tool_response, dict) or tool_response.get("status") == "TOOL_CALL_FAILED":
        return None
    if "error" in tool_response:
        return handle_tool_error(
            tool=tool,
            args=args,
            tool_context=tool_context,
            error=RuntimeError(str(tool_response["error"])),
        )
    if tool_response.get("isError") is True or tool_response.get("is_error") is True:
        return handle_tool_error(
            tool=tool,
            args=args,
            tool_context=tool_context,
            error=RuntimeError(_extract_mcp_error_text(tool_response)),
        )
    return None
