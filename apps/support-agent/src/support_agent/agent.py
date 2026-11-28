"""Google ADK `root_agent`, `App`, and `Runner` helpers for the support agent."""

from __future__ import annotations

import logging
import math
import os

from google.adk import agents as adk_agents
from google.adk import apps as adk_apps
from google.adk import runners as adk_runners
from google.adk import sessions as adk_sessions
from google.adk.models import google_llm
from google.adk.tools import agent_tool
from google.genai import types as genai_types

from support_agent import tools as agent_tools

logger = logging.getLogger(__name__)

DEFAULT_ADK_MODEL = "gemini-3.8-flash"
DEFAULT_ADK_TEMPERATURE = 0.2
RETRYABLE_HTTP_STATUS_CODES = (408, 429, 500, 502, 503, 504)

AGENT_INSTRUCTION = (
    "You are a customer support agent for an online store. "
    "Help customers check order status, look up shipping carrier and tracking "
    "information, and cancel orders using the available tools. "
    "Answer concisely based only on tool results, and if an action fails or "
    "is denied, clearly tell the customer it could not be completed and why."
)


def resolve_temperature(temperature: float | None = None) -> float:
    """Resolves generation temperature from `temperature` or `ADK_TEMPERATURE` (default `0.2`).

    Args:
        temperature: Optional explicit temperature override.

    Returns:
        Resolved non-negative finite temperature value.

    Raises:
        ValueError: If `temperature` or `ADK_TEMPERATURE` is non-numeric, non-finite, or negative.
    """
    if temperature is not None:
        resolved = float(temperature)
    else:
        raw = os.environ.get("ADK_TEMPERATURE", "").strip()
        if not raw:
            return DEFAULT_ADK_TEMPERATURE
        try:
            resolved = float(raw)
        except ValueError as exc:
            raise ValueError(f"Invalid ADK_TEMPERATURE={raw!r}; expected a float.") from exc

    if not math.isfinite(resolved) or resolved < 0.0:
        raise ValueError(f"Invalid temperature={resolved!r}; expected a non-negative finite float.")
    return resolved


def create_gemini_model(model_name: str = DEFAULT_ADK_MODEL) -> google_llm.Gemini:
    """Builds an ADK `Gemini` model configured with exponential-backoff HTTP retries."""
    return google_llm.Gemini(
        model=model_name,
        retry_options=genai_types.HttpRetryOptions(
            attempts=5,
            initial_delay=1.0,
            max_delay=60.0,
            exp_base=2.0,
            http_status_codes=list(RETRYABLE_HTTP_STATUS_CODES),
        ),
    )


def create_support_agent(
    model_name: str = DEFAULT_ADK_MODEL,
    *,
    mcp_url: str | None = None,
    shipping_url: str | None = None,
    temperature: float | None = None,
) -> adk_agents.Agent:
    """Creates a configured Google ADK `Agent` wired with `McpToolset` and `RemoteA2aAgent`.

    Args:
        model_name: Gemini model identifier to bind to the agent.
        mcp_url: Optional override URL for the Orders MCP server.
        shipping_url: Optional override base URL for the remote A2A Shipping Agent.
        temperature: Optional generation temperature override (defaults to `ADK_TEMPERATURE` or `0.2`).

    Returns:
        Configured `Agent` with retry-enabled `Gemini` model, `GenerateContentConfig`,
        MCP tools, A2A `AgentTool`, and tool error callbacks.
    """
    orders_toolset = agent_tools.create_orders_mcp_toolset(mcp_url=mcp_url)
    shipping_remote = agent_tools.create_shipping_remote_agent(shipping_url=shipping_url)
    resolved_temp = resolve_temperature(temperature)
    return adk_agents.Agent(
        name="support_agent",
        model=create_gemini_model(model_name),
        description="Customer support agent for order inquiries and shipping carrier tracking.",
        instruction=AGENT_INSTRUCTION,
        generate_content_config=genai_types.GenerateContentConfig(
            temperature=resolved_temp,
        ),
        tools=[
            orders_toolset,
            agent_tool.AgentTool(agent=shipping_remote),
        ],
        after_tool_callback=agent_tools.normalize_tool_response,
        on_tool_error_callback=agent_tools.handle_tool_error,
    )


# Public module-level agent instance required by Google ADK CLI discovery.
root_agent = create_support_agent(DEFAULT_ADK_MODEL)

adk_app = adk_apps.App(
    name="support_agent",
    root_agent=root_agent,
)


def create_runner(agent_instance: adk_agents.Agent | None = None) -> adk_runners.Runner:
    """Creates an ADK `Runner` backed by `InMemorySessionService` with auto-session creation."""
    target_agent = (
        agent_instance
        if agent_instance is not None
        else create_support_agent(
            os.environ.get("ADK_MODEL", DEFAULT_ADK_MODEL),
        )
    )
    app_container = adk_apps.App(name="support_agent", root_agent=target_agent)
    return adk_runners.Runner(
        app=app_container,
        session_service=adk_sessions.InMemorySessionService(),
        auto_create_session=True,
    )


async def run_agent_prompt(
    prompt: str,
    session_id: str = "demo-session",
    runner: adk_runners.Runner | None = None,
) -> str:
    """Executes a user prompt against `support_agent` using an ADK `Runner`.

    Args:
        prompt: Natural-language user prompt to send to the agent.
        session_id: Session identifier for conversation state.
        runner: Optional shared `Runner` instance; creates a temporary runner if omitted.

    Returns:
        Combined text response produced by the ADK agent.
    """
    user_id = "demo-user"
    owns_runner = runner is None
    active_runner = runner if runner is not None else create_runner()

    try:
        existing_session = await active_runner.session_service.get_session(
            app_name=active_runner.app_name,
            user_id=user_id,
            session_id=session_id,
        )
        if existing_session is None:
            await active_runner.session_service.create_session(
                app_name=active_runner.app_name,
                user_id=user_id,
                session_id=session_id,
            )

        message = genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=prompt)],
        )

        final_texts: list[str] = []
        fallback_texts: list[str] = []
        async for event in active_runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=message,
        ):
            if event.content and event.content.parts:
                for part in event.content.parts:
                    if part.text:
                        fallback_texts.append(part.text)
                        if event.is_final_response():
                            final_texts.append(part.text)

        chosen = final_texts if final_texts else fallback_texts
        final_text = "\n".join(part.strip() for part in chosen if part.strip())
        logger.info("ADK support_agent completed session_id=%s chars=%d", session_id, len(final_text))
        return final_text
    finally:
        if owns_runner:
            await active_runner.close()
