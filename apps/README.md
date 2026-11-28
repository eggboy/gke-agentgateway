# Application Workloads (`apps/`)

Three standalone Python 3.12 services built with native FastMCP, Google ADK, and A2A SDK components for **Agent Gateway on GKE**:

| Directory | Package | Image | Role |
|---|---|---|---|
| `apps/orders-mcp/` | `orders_mcp` | `orders-mcp:${IMAGE_TAG}` | Stateless FastMCP Streamable HTTP server (`create_mcp_server().streamable_http_app()` on `/`, plus `/healthz` and opt-in `POST /leak-card` when `ENABLE_LEAK_CARD_ROUTE=true`). Runs on GKE behind the ingress Agent Gateway and on Cloud Run as the external MCP target. |
| `apps/shipping-agent/` | `shipping_agent` | `shipping-agent:${IMAGE_TAG}` | Custom Google ADK `BaseAgent` (`ShippingCarrierAgent`) exposed via `to_a2a()` (`/.well-known/agent-card.json` and A2A `POST /`), with `/healthz` and opt-in `GET /shipping/{order_id}` (`ENABLE_LEGACY_REST=true`) for raw egress checks. Runs on Cloud Run as a registered `AGENT` target behind egress IAP + UAP (and reused without `ENABLE_LEGACY_REST` for `agw-unregistered-svc`). |
| `apps/support-agent/` | `support_agent` | `support-agent:${IMAGE_TAG}` | Google ADK `Agent` (`gemini-3.8-flash`) wired with `McpToolset` (`StreamableHTTPConnectionParams`), `AgentTool(RemoteA2aAgent)`, `after_tool_callback` (`normalize_tool_response` for inline HTTP errors and MCP `isError` results), and `on_tool_error_callback`, served via `to_a2a()` alongside `/healthz` and `POST /agent/query`. Runs on GKE with Agent Identity. |

## Environment Variables

Every runtime toggle defaults to local-safe behavior when unset. See each app's `README.md` for connection URLs (`ORDERS_MCP_EXTERNAL_URL`, `SHIPPING_AGENT_URL`), Vertex AI location (`GOOGLE_CLOUD_LOCATION`), `ADK_MODEL`, `SWP_CA_CERT`, and `PORT`.

| Variable | App | Default when unset | Behavior |
|---|---|---|---|
| `ENABLE_LEAK_CARD_ROUTE` | `orders-mcp` | off | Mounts `POST /leak-card` when `true` (GKE ingress demo only). |
| `MCP_ALLOWED_HOSTS` | `orders-mcp` | off | Comma-separated `Host` allowlist (`host` or `host:*`; a bare host does not match `host:port`) enabling FastMCP DNS-rebinding protection and matching `http://` and `https://` `Origin` checks. |
| `ENABLE_LEGACY_REST` | `shipping-agent` | off | Mounts `GET /shipping/{order_id}` when `true` (`agw-shipping-agent` raw egress checks). |
| `PUBLIC_URL` | `shipping-agent`, `support-agent` | unset (uses forwarded headers) | Overrides the externally reachable base URL advertised in `/.well-known/agent-card.json` (set on Cloud Run; left unset for `support-agent` on GKE so Agent Registry scrapes the card in-cluster). |
| `OTEL_TO_CLOUD` | all | off | Exports spans to Cloud Trace via `CloudTraceSpanExporter` and wraps ASGI requests (excluding `/healthz`) when `true` and `GOOGLE_CLOUD_PROJECT` is set. |
| `OTEL_EXPORTER_GCP_TRACE_RESOURCE_REGEX` | all | unset | Read by `CloudTraceSpanExporter` itself: resource attributes whose keys match the regex are added to every span as labels. The demo sets `service.name` so Trace Explorer shows the service of each app span. |
| `LOG_FORMAT` | all | `text` | Set to `json` for Cloud Logging JSON records (`severity`, `message`, `logger`, `time`, plus `logging.googleapis.com/trace` correlation when a span is active). |
| `GOOGLE_CLOUD_PROJECT` | all | unset | Google Cloud project ID for Vertex AI (`support-agent`), Cloud Trace export, and JSON log trace correlation (logs a warning and keeps trace export off if `OTEL_TO_CLOUD=true` while unset). |
| `ADK_TEMPERATURE` | `support-agent` | `0.2` | Generation temperature on `GenerateContentConfig` (set `1.0` when using Gemini 3 models). |

## Local Development (`uv`)

Each directory is an independent `uv` project with its own `pyproject.toml`, `uv.lock`, `mypy` strict configuration, and `pytest` suite:

```bash
for app in orders-mcp shipping-agent support-agent; do
  (
    cd "apps/${app}"
    uv sync
    uv run mypy src tests
    uv run pytest
    uv run ruff check .
    uv tool run deptry .
  )
done
```

`apps/support-agent/tests/eval/support_agent.evalset.json` is validated offline during `uv run pytest`. To run the opt-in live ADK evaluation against Vertex AI (using in-process MCP and A2A stubs unless `ORDERS_MCP_EXTERNAL_URL` and `SHIPPING_AGENT_URL` are set), set `RUN_LIVE_EVAL=1`:

```bash
(
  cd apps/support-agent
  GOOGLE_GENAI_USE_VERTEXAI=TRUE \
  GOOGLE_CLOUD_PROJECT="${PROJECT_ID}" \
  GOOGLE_CLOUD_LOCATION=global \
  RUN_LIVE_EVAL=1 \
  uv run --with "google-adk[eval]>=2.14.1,<3" pytest -q tests/test_eval.py -k live_eval
)
```

When refreshing `uv.lock` on a workstation configured with a private package index, lock against public PyPI so Cloud Build can run `uv sync --frozen --no-dev --no-cache`:

```bash
for app in orders-mcp shipping-agent support-agent; do
  (cd "apps/${app}" && uv lock --no-config --default-index https://pypi.org/simple)
done
```

## Build & Push Container Images via Cloud Build

From the repository root (after configuring `.env` and running `source scripts/env.sh`):

```bash
# Build and push all three images (orders-mcp, shipping-agent, support-agent)
./scripts/build-app.sh v1

# Build a single application image
./scripts/build-app.sh v1 --app=support-agent

# Build all three images and roll out GKE deployments (orders-mcp + support-agent)
./scripts/build-app.sh v1 --deploy
```
