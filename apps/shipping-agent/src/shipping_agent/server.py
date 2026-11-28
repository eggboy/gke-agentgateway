"""ASGI server exposing the ADK A2A shipping agent and optional legacy REST route."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Mapping
from typing import Any

import dotenv
import uvicorn
from a2a import types as a2a_types
from a2a.utils import constants as a2a_constants
from google.adk import apps as adk_apps
from google.adk import runners as adk_runners
from google.adk import sessions as adk_sessions
from google.adk.a2a.utils import agent_to_a2a
from starlette import applications as starlette_applications
from starlette import requests as starlette_requests
from starlette import responses as starlette_responses
from starlette import routing as starlette_routing
from starlette import types as starlette_types

from shipping_agent import agent as shipping_agent_module
from shipping_agent import store
from shipping_agent import telemetry

logger = logging.getLogger(__name__)

SHIPPING_AGENT_CARD_NAME = "shipping-agent"
TRACK_SHIPMENT_SKILL_ID = "track_shipment"

_WELL_KNOWN_CARD_PATHS = frozenset({"/.well-known/agent-card.json", "/.well-known/agent.json"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes"})
_MAX_UNMASKED_HEADER_LENGTH = 300
_MASKED_HEADER_PREFIX_LENGTH = 16
_CREDENTIAL_HEADER_MARKERS = ("Bearer ", "ya29.", "eyJ")
_SPIFFE_ID_PATTERN = re.compile(r'spiffe://[^\s;,"]+')


def _is_legacy_rest_enabled() -> bool:
    """Returns whether `ENABLE_LEGACY_REST=true` enables `/shipping/{order_id}`."""
    return os.environ.get("ENABLE_LEGACY_REST", "").strip().lower() in _TRUTHY_ENV_VALUES


def _is_debug_headers_enabled() -> bool:
    """Returns whether `ENABLE_DEBUG_HEADERS=true` enables `/debug/headers`."""
    return os.environ.get("ENABLE_DEBUG_HEADERS", "").strip().lower() in _TRUTHY_ENV_VALUES


def build_shipping_agent_card(rpc_url: str = "http://0.0.0.0:8080") -> a2a_types.AgentCard:
    """Builds the typed A2A `AgentCard` for `shipping_agent`.

    Args:
        rpc_url: Base JSON-RPC URL advertised in `supported_interfaces`.

    Returns:
        Typed `a2a.types.AgentCard` describing the `track_shipment` skill.
    """
    return a2a_types.AgentCard(
        name=SHIPPING_AGENT_CARD_NAME,
        description=shipping_agent_module.SHIPPING_AGENT_DESCRIPTION,
        version="1.0.0",
        supported_interfaces=[
            a2a_types.AgentInterface(
                url=rpc_url.rstrip("/"),
                protocol_binding=a2a_constants.TransportProtocol.JSONRPC.value,
                protocol_version=a2a_constants.PROTOCOL_VERSION_CURRENT,
            )
        ],
        capabilities=a2a_types.AgentCapabilities(
            streaming=True,
        ),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            a2a_types.AgentSkill(
                id=TRACK_SHIPMENT_SKILL_ID,
                name=TRACK_SHIPMENT_SKILL_ID,
                description=(
                    "Looks up shipping carrier and tracking status for an order ID matching A-<digits>. "
                    "Replies with text/plain JSON of shape "
                    '{"order_id": str, "carrier": str, "tracking_number": str, "shipping_status": str} '
                    "where shipping_status is SHIPPED, PROCESSING, DELIVERED, NOT_FOUND, or INVALID_ORDER_ID."
                ),
                tags=["shipping", "tracking", "carrier"],
                examples=[
                    "Track order A-1001",
                    "Look up shipping status for order A-1002",
                ],
            ),
        ],
    )


def resolve_public_base_url(request: starlette_requests.Request) -> str:
    """Resolves the externally reachable base URL (ending with `/`) for A2A cards."""
    configured = os.environ.get("PUBLIC_URL", "").strip()
    if configured:
        return f"{configured.rstrip('/')}/"
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    scheme = forwarded_proto or request.url.scheme or "http"
    forwarded_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    host = forwarded_host or request.headers.get("host", "").strip() or request.url.netloc or "localhost:8080"
    return f"{scheme}://{host}/"


def rewrite_agent_card_urls(card_payload: Mapping[str, Any], public_url: str) -> dict[str, Any]:
    """Rewrites advertised A2A v1.0 interface URLs in `card_payload` to `public_url`."""
    rewritten = dict(card_payload)
    # a2a-sdk 1.x serializes the v1.0 `supportedInterfaces` list. Agent Registry
    # rejects cards containing both top-level v0.3 `url` and `supportedInterfaces`,
    # so advertise RPC URLs only in `supportedInterfaces`.
    interfaces = rewritten.get("supportedInterfaces")
    if isinstance(interfaces, list):
        rpc_endpoint = public_url.rstrip("/")
        updated_interfaces: list[Any] = []
        for iface in interfaces:
            if isinstance(iface, Mapping):
                iface_copy = dict(iface)
                iface_copy["url"] = rpc_endpoint
                updated_interfaces.append(iface_copy)
            else:
                updated_interfaces.append(iface)
        rewritten["supportedInterfaces"] = updated_interfaces
    return rewritten


class DynamicAgentCardMiddleware:
    """ASGI middleware rewriting well-known A2A agent card URLs per request host."""

    def __init__(self, app: starlette_types.ASGIApp) -> None:
        self._app = app

    async def __call__(
        self,
        scope: starlette_types.Scope,
        receive: starlette_types.Receive,
        send: starlette_types.Send,
    ) -> None:
        if scope["type"] != "http" or scope.get("method") != "GET" or scope.get("path") not in _WELL_KNOWN_CARD_PATHS:
            await self._app(scope, receive, send)
            return

        filtered_headers = [
            (name, value) for name, value in scope.get("headers", []) if name.lower() != b"if-none-match"
        ]
        upstream_scope = dict(scope)
        upstream_scope["headers"] = filtered_headers

        status_code = 200
        body_chunks: list[bytes] = []

        async def _capture_send(message: starlette_types.Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    body_chunks.append(bytes(chunk))

        await self._app(upstream_scope, receive, _capture_send)
        raw_body = b"".join(body_chunks)

        if status_code != 200:
            response = starlette_responses.Response(content=raw_body, status_code=status_code)
            await response(scope, receive, send)
            return

        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except ValueError:
            response = starlette_responses.Response(
                content=raw_body,
                status_code=status_code,
                media_type="application/json",
            )
            await response(scope, receive, send)
            return

        if not isinstance(parsed, Mapping):
            json_response = starlette_responses.JSONResponse(parsed, status_code=status_code)
            await json_response(scope, receive, send)
            return

        request = starlette_requests.Request(scope, receive)
        rewritten = rewrite_agent_card_urls(parsed, resolve_public_base_url(request))
        json_response = starlette_responses.JSONResponse(rewritten, status_code=200)
        await json_response(scope, receive, send)


async def healthz(request: starlette_requests.Request) -> starlette_responses.JSONResponse:
    """Returns service readiness status for Kubernetes and Cloud Run probes."""
    del request  # Unused.
    return starlette_responses.JSONResponse({"status": "ok", "service": "shipping-agent"})


async def get_shipping_status(request: starlette_requests.Request) -> starlette_responses.JSONResponse:
    """Returns shipping carrier and tracking details for `{order_id}`."""
    order_id = str(request.path_params.get("order_id", "")).strip()
    if not store.is_valid_order_id(order_id):
        return starlette_responses.JSONResponse(
            {"detail": "Invalid order_id: expected format A-<digits>"},
            status_code=400,
        )
    shipment = store.lookup_shipping_status(order_id)
    return starlette_responses.JSONResponse(shipment.model_dump())


def _should_mask_header_value(value: str) -> bool:
    """Returns whether `value` exceeds 300 characters or contains credential markers."""
    return len(value) > _MAX_UNMASKED_HEADER_LENGTH or any(marker in value for marker in _CREDENTIAL_HEADER_MARKERS)


def _format_debug_header_entry(name: str, value: str) -> dict[str, Any]:
    """Formats a single HTTP header entry with credential masking and SPIFFE ID extraction."""
    masked = _should_mask_header_value(value)
    display_value = f"{value[:_MASKED_HEADER_PREFIX_LENGTH]}..." if masked else value
    return {
        "name": name.lower(),
        "length": len(value),
        "value": display_value,
        "masked": masked,
        "spiffe_ids": _SPIFFE_ID_PATTERN.findall(value),
    }


async def debug_headers(request: starlette_requests.Request) -> starlette_responses.JSONResponse:
    """Returns received HTTP headers in wire order with credential values masked."""
    entries = [
        _format_debug_header_entry(raw_name.decode("latin-1"), raw_value.decode("latin-1"))
        for raw_name, raw_value in request.headers.raw
    ]
    return starlette_responses.JSONResponse({"headers": entries})


def create_app() -> starlette_applications.Starlette:
    """Builds the Starlette ASGI app serving A2A endpoints, `/healthz`, and optional REST routes."""
    port = int(os.environ.get("PORT", "8080"))
    agent_instance = shipping_agent_module.create_shipping_agent()
    app_container = adk_apps.App(
        name=shipping_agent_module.SHIPPING_AGENT_NAME,
        root_agent=agent_instance,
    )
    runner = adk_runners.Runner(
        app=app_container,
        session_service=adk_sessions.InMemorySessionService(),
        auto_create_session=True,
    )

    @contextlib.asynccontextmanager
    async def _lifespan(app: starlette_applications.Starlette) -> AsyncIterator[None]:
        del app  # Unused.
        try:
            yield
        finally:
            await runner.close()

    a2a_app = agent_to_a2a.to_a2a(
        agent_instance,
        host="0.0.0.0",
        port=port,
        agent_card=build_shipping_agent_card(f"http://0.0.0.0:{port}"),
        runner=runner,
        lifespan=_lifespan,
    )
    a2a_app.state.adk_runner = runner
    routes: list[starlette_routing.BaseRoute] = [
        starlette_routing.Route("/healthz", healthz, methods=["GET"]),
    ]
    if _is_legacy_rest_enabled():
        routes.append(starlette_routing.Route("/shipping/{order_id}", get_shipping_status, methods=["GET"]))
    if _is_debug_headers_enabled():
        routes.append(starlette_routing.Route("/debug/headers", debug_headers, methods=["GET"]))
    a2a_app.routes.extend(routes)
    a2a_app.add_middleware(DynamicAgentCardMiddleware)
    telemetry.instrument_asgi_app(a2a_app)
    return a2a_app


def main() -> None:
    """Loads environment configuration, initializes telemetry, and starts Uvicorn."""
    dotenv.load_dotenv()
    telemetry.configure_telemetry()
    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run("shipping_agent.server:create_app", host="0.0.0.0", port=port, factory=True)


if __name__ == "__main__":
    main()
