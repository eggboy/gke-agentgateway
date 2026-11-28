"""Custom Google ADK shipping carrier agent exposed over the A2A protocol."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncGenerator
from typing import override

from google.adk import agents as adk_agents
from google.adk import apps as adk_apps
from google.adk import events as adk_events
from google.adk.agents import invocation_context
from google.genai import types as genai_types

from shipping_agent import store

logger = logging.getLogger(__name__)

SHIPPING_AGENT_NAME = "shipping_agent"
SHIPPING_AGENT_DESCRIPTION = (
    "Partner shipping carrier agent that looks up carrier and tracking status for an order ID (for example, A-1001)."
)

_ORDER_ID_PATTERN = re.compile(r"\bA-\d+\b", re.IGNORECASE)


def extract_order_id(user_content: genai_types.Content | None) -> str | None:
    """Extracts an order identifier (such as `A-1001`) from `user_content`.

    Args:
        user_content: User message content received by the ADK agent.

    Returns:
        Uppercased `A-<digits>` order identifier when matched, or `None` otherwise.
    """
    if user_content is None or not user_content.parts:
        return None
    text_chunks = [part.text.strip() for part in user_content.parts if part.text and part.text.strip()]
    combined = " ".join(text_chunks).strip()
    if not combined:
        return None
    match = _ORDER_ID_PATTERN.search(combined)
    if match is None:
        return None
    return match.group(0).upper()


class ShippingCarrierAgent(adk_agents.BaseAgent):
    """Custom ADK agent returning carrier and tracking metadata for an order ID."""

    @override
    async def _run_async_impl(
        self,
        ctx: invocation_context.InvocationContext,
    ) -> AsyncGenerator[adk_events.Event, None]:
        order_id = extract_order_id(ctx.user_content)
        if order_id is None:
            logger.info("Shipment lookup rejected: prompt contained no valid order ID")
            shipment = store.invalid_order_id_response()
        else:
            shipment = store.lookup_shipping_status(order_id)
        response_content = genai_types.Content(
            role="model",
            parts=[genai_types.Part.from_text(text=shipment.model_dump_json())],
        )
        yield adk_events.Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            content=response_content,
        )


def create_shipping_agent() -> ShippingCarrierAgent:
    """Creates a configured `ShippingCarrierAgent` instance.

    Returns:
        Initialized `ShippingCarrierAgent` ready for ADK `Runner` or `to_a2a()` execution.
    """
    return ShippingCarrierAgent(
        name=SHIPPING_AGENT_NAME,
        description=SHIPPING_AGENT_DESCRIPTION,
    )


# Public module-level agent instance required by Google ADK CLI discovery.
root_agent = create_shipping_agent()

adk_app = adk_apps.App(
    name=SHIPPING_AGENT_NAME,
    root_agent=root_agent,
)
