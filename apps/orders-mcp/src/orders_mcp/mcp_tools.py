"""Native FastMCP Streamable HTTP server and custom routes for order operations."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Annotated

import pydantic
from mcp import types as mcp_types
from mcp.server import fastmcp
from mcp.server import transport_security
from mcp.server.fastmcp import exceptions as fastmcp_exceptions
from starlette import requests as starlette_requests
from starlette import responses as starlette_responses

from orders_mcp import store
from orders_mcp import telemetry

logger = logging.getLogger(__name__)

OrderId = Annotated[
    str,
    pydantic.Field(
        description="Order identifier in the format A-<digits> (for example, A-1001).",
        pattern=r"^A-\d+$",
    ),
]

GET_ORDER_STATUS_DESCRIPTION = (
    "Returns the current status, customer, line items, and USD total for an order ID matching "
    "A-<digits> (for example, A-1001). Read-only with no side effects. Returns a tool error if "
    "the order ID does not exist or fails format validation."
)

CANCEL_ORDER_DESCRIPTION = (
    "Cancels an order with ID matching A-<digits> (for example, A-1001) by setting its status "
    "to CANCELLED in the order store, and returns the updated order record. Only PROCESSING and "
    "SHIPPED orders can be cancelled; returns a tool error if the order ID does not exist, "
    "fails format validation, or is already DELIVERED or CANCELLED."
)


def get_order_status(order_id: OrderId) -> store.OrderRecord:
    """Returns the current status and metadata of an order by its identifier.

    Args:
        order_id: Order identifier matching `^A-\\d+$`.

    Returns:
        Matching `OrderRecord` from the order store.

    Raises:
        fastmcp_exceptions.ToolError: If `order_id` does not exist.
    """
    try:
        return store.lookup_order(order_id)
    except store.OrderNotFoundError as exc:
        raise fastmcp_exceptions.ToolError(str(exc)) from exc


def cancel_order(order_id: OrderId) -> store.OrderRecord:
    """Cancels an order by its identifier and returns the updated order record.

    Args:
        order_id: Order identifier matching `^A-\\d+$`.

    Returns:
        Updated `OrderRecord` with `status="CANCELLED"`.

    Raises:
        fastmcp_exceptions.ToolError: If `order_id` does not exist or cannot be cancelled.
    """
    try:
        return store.cancel_existing_order(order_id)
    except (store.OrderNotFoundError, store.OrderCancellationError) as exc:
        raise fastmcp_exceptions.ToolError(str(exc)) from exc


def build_transport_security_settings(
    raw_allowed_hosts: str | None = None,
) -> transport_security.TransportSecuritySettings | None:
    """Builds FastMCP DNS-rebinding settings when `MCP_ALLOWED_HOSTS` is configured.

    Args:
        raw_allowed_hosts: Optional comma-separated host allowlist override; reads
            `MCP_ALLOWED_HOSTS` from the environment when `None`.

    Returns:
        `TransportSecuritySettings` with DNS-rebinding protection enabled when at least
        one host is configured, or `None` when unset/empty.
    """
    source = os.environ.get("MCP_ALLOWED_HOSTS", "") if raw_allowed_hosts is None else raw_allowed_hosts
    allowed_hosts = [entry.strip() for entry in source.split(",") if entry.strip()]
    if not allowed_hosts:
        return None

    allowed_origins = [f"{scheme}://{host}" for host in allowed_hosts for scheme in ("https", "http")]
    return transport_security.TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


async def healthz(request: starlette_requests.Request) -> starlette_responses.JSONResponse:
    """Returns service readiness status for Kubernetes and Cloud Run probes."""
    del request  # Unused.
    return starlette_responses.JSONResponse({"status": "ok", "service": "orders-mcp"})


async def handle_leak_card(request: starlette_requests.Request) -> starlette_responses.JSONResponse:
    """Simulates a backend MCP response leaking a test card number for SDP screening."""
    payload: object = None
    body = await request.body()
    if body:
        try:
            payload = await request.json()
        except ValueError:
            payload = None
    request_id = payload.get("id", 99) if isinstance(payload, Mapping) else 99
    logger.warning("Returning simulated leaked credit card in MCP response id=%s", request_id)
    return starlette_responses.JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "Order A-1001 billing card on file: 4111111111111111",
                    }
                ],
                "isError": False,
            },
        }
    )


def create_mcp_server() -> fastmcp.FastMCP:
    """Creates a stateless FastMCP server configured for Streamable HTTP on `/`."""
    server = fastmcp.FastMCP(
        name="orders-mcp",
        host="0.0.0.0",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        transport_security=build_transport_security_settings(),
    )
    server.tool(
        name="get_order_status",
        description=GET_ORDER_STATUS_DESCRIPTION,
        annotations=mcp_types.ToolAnnotations(
            title="Get Order Status",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )(get_order_status)
    server.tool(
        name="cancel_order",
        description=CANCEL_ORDER_DESCRIPTION,
        annotations=mcp_types.ToolAnnotations(
            title="Cancel Order",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )(cancel_order)
    server.custom_route("/healthz", methods=["GET"], include_in_schema=False)(healthz)
    if telemetry.is_truthy_env("ENABLE_LEAK_CARD_ROUTE"):
        server.custom_route("/leak-card", methods=["POST"], include_in_schema=False)(handle_leak_card)
    return server
