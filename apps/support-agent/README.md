# Customer Support Agent (`apps/support-agent`)

Google ADK customer support agent (`support_agent`, model `gemini-3.8-flash`) for e-commerce order inquiries, cancellations, and shipping carrier tracking.

## ADK & A2A Architecture

- **Model resilience & determinism:** `google.adk.models.google_llm.Gemini` with `HttpRetryOptions` (`408`, `429`, `500`, `502`, `503`, `504`) and `GenerateContentConfig(temperature=...)` driven by `ADK_TEMPERATURE` (default `0.2`; set `1.0` for Gemini 3 models).
- **MCP integration:** `McpToolset` (`tool_filter=["get_order_status", "cancel_order"]`) with `StreamableHTTPConnectionParams` and an `httpx_client_factory` trusting custom CA bundles (`SWP_CA_CERT` when present).
- **A2A delegation:** `AgentTool` wrapping `RemoteA2aAgent` (`a2a.client.client_factory.ClientFactory`) targeting `shipping-agent`.
- **Tool error handling:** `on_tool_error_callback=handle_tool_error` and `after_tool_callback=normalize_tool_response` convert HTTP/MCP/A2A exceptions, inline `{"error": "..."}` dicts, and MCP `CallToolResult(isError=True)` responses into structured `TOOL_CALL_FAILED` dictionaries for Gemini to report cleanly.
- **Serving:** `to_a2a()` serves typed `GET /.well-known/agent-card.json` (offline-safe at startup, rewritten via `PUBLIC_URL` or forwarded headers) and A2A `POST /`, alongside `GET /healthz` and `POST /agent/query`.
- **Observability:** `configure_telemetry()` sets privacy-safe GenAI span defaults (`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`, `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`), exports spans via `CloudTraceSpanExporter` + `OpenTelemetryMiddleware` (excluding `/healthz`) when `OTEL_TO_CLOUD=true` and `GOOGLE_CLOUD_PROJECT` is set (gracefully disabling export with a warning if credentials are unavailable), and formats structured Cloud Logging JSON when `LOG_FORMAT=json`.

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `ADK_MODEL` | `gemini-3.8-flash` | Gemini model identifier bound to `support_agent`. |
| `ADK_TEMPERATURE` | `0.2` | Generation temperature (`GenerateContentConfig.temperature`); use `1.0` for Gemini 3 models. |
| `ORDERS_MCP_EXTERNAL_URL` | `http://orders-mcp:8080/` | Streamable HTTP URL for the Orders MCP server. |
| `SHIPPING_AGENT_URL` | `http://shipping-agent:8080` | Base URL for the remote A2A Shipping Agent. |
| `SWP_CA_CERT` | `/etc/swp-ca/swp-ca.pem` | Optional Secure Web Proxy CA certificate path. |
| `PUBLIC_URL` | unset (uses `X-Forwarded-*` / `Host`) | Optional external base URL for rewritten A2A card endpoints. |
| `OTEL_TO_CLOUD` | `false` | Export OpenTelemetry spans to Cloud Trace when `true` and `GOOGLE_CLOUD_PROJECT` is set. |
| `LOG_FORMAT` | `text` | Log output format (`text` or Cloud Logging `json` with trace correlation). |
| `GOOGLE_CLOUD_PROJECT` | unset | Google Cloud project ID for Vertex AI, Cloud Trace export, and JSON log trace correlation. |
| `GOOGLE_CLOUD_LOCATION` | unset (SDK defaults to `global`) | Vertex AI location (`global`, targeting `aiplatform.googleapis.com`). |
| `PORT` | `8080` | HTTP listen port. |

## Local Development & Evaluation

```bash
cd apps/support-agent
uv sync
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src tests
uv run pytest -q
uv tool run deptry .
uv lock --no-config --default-index https://pypi.org/simple

# Run live ADK evaluation against Vertex AI (in-process MCP/A2A stubs by default)
GOOGLE_GENAI_USE_VERTEXAI=TRUE \
GOOGLE_CLOUD_PROJECT="${PROJECT_ID}" \
GOOGLE_CLOUD_LOCATION=global \
RUN_LIVE_EVAL=1 \
uv run --with "google-adk[eval]>=2.14.1,<3" pytest -q tests/test_eval.py -k live_eval
```
