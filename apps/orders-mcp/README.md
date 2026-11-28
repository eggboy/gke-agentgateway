# Orders FastMCP Server (`apps/orders-mcp`)

Stateless FastMCP Streamable HTTP server (`orders-mcp`) built with `FastMCP(..., host="0.0.0.0", stateless_http=True, json_response=True, streamable_http_path="/")` and `create_mcp_server().streamable_http_app()`.

## Tools & Custom Routes

- `POST /` (with `Accept: application/json, text/event-stream`): Native FastMCP Streamable HTTP JSON-RPC endpoint exposing `get_order_status` (`readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=True`, `openWorldHint=False`) and `cancel_order` (`readOnlyHint=False`, `destructiveHint=True`, `idempotentHint=False`, `openWorldHint=False`). Both tools validate `order_id` against `^A-\d+$`, return typed `OrderRecord` payloads, and report unknown IDs or non-cancellable (`DELIVERED`, `CANCELLED`) orders as MCP tool errors (`isError: true`).
- `GET /healthz`: Readiness probe (`{"status": "ok", "service": "orders-mcp"}`).
- `POST /leak-card`: Simulated response leak containing test card `4111111111111111` for Model Armor response SDP screening. Mounted only when `ENABLE_LEAK_CARD_ROUTE=true` (GKE ingress backend).

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8080` | Uvicorn listen port. |
| `ENABLE_LEAK_CARD_ROUTE` | off | Mount `POST /leak-card` when set to `true` (GKE demo only). |
| `MCP_ALLOWED_HOSTS` | off | Comma-separated `Host` allowlist (`host` or `host:*`) enabling FastMCP DNS-rebinding protection and matching `https://`/`http://` `Origin` checks. |
| `OTEL_TO_CLOUD` | off | Export server spans to Cloud Trace via `CloudTraceSpanExporter` and wrap ASGI requests (excluding `/healthz`) when `true` and `GOOGLE_CLOUD_PROJECT` is set. |
| `GOOGLE_CLOUD_PROJECT` | unset | GCP project ID for Cloud Trace export and `logging.googleapis.com/trace` log correlation. |
| `LOG_FORMAT` | `text` | Set to `json` for Cloud Logging structured JSON (`severity`, `message`, `logger`, `time`, plus trace correlation fields when a span is active). |

## Local Development

```bash
cd apps/orders-mcp
uv sync
uv run mypy src tests
uv run pytest
uv run ruff check src tests
uv tool run deptry .
uv lock --no-config --default-index https://pypi.org/simple
```
