# Shipping Carrier Agent (`apps/shipping-agent`)

Google ADK `ShippingCarrierAgent(BaseAgent)` exposed over the A2A protocol via `google.adk.a2a.utils.agent_to_a2a.to_a2a()`, deployed to Cloud Run and registered in Agent Registry as an `AGENT` target.

## Endpoints

- `GET /.well-known/agent-card.json`: Typed A2A `AgentCard` (`track_shipment` skill) with dynamic `supportedInterfaces` URL resolution from `PUBLIC_URL` or `X-Forwarded-Proto` + `Host`.
- `POST /`: Native A2A JSON-RPC endpoint (`message/send`, `message/stream`). Replies with a `text/plain` JSON payload (`ShippingStatusResponse`), normalizing order ID case and returning `shipping_status="INVALID_ORDER_ID"` (`order_id="UNKNOWN"`) when no `A-<digits>` ID is present.
- `GET /healthz`: Readiness probe (`{"status": "ok", "service": "shipping-agent"}`).
- `GET /shipping/{order_id}`: Legacy compatibility REST endpoint (mounted only when `ENABLE_LEGACY_REST=true`) returning `ShippingStatusResponse` (`CloudFreight` for `A-1001`..`A-1003`, `NOT_FOUND` for unknown IDs, and HTTP `400` for malformed IDs).

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8080` | HTTP listen port for Uvicorn and fallback RPC card URL. |
| `PUBLIC_URL` | *(unset: derived from forwarded headers)* | Externally reachable base URL advertised in `/.well-known/agent-card.json`. |
| `ENABLE_LEGACY_REST` | *(off)* | Set to `true` to mount `GET /shipping/{order_id}` for raw HTTP egress checks. |
| `OTEL_TO_CLOUD` | *(off)* | Set to `true` (with `GOOGLE_CLOUD_PROJECT`) to export spans to Cloud Trace and wrap the ASGI app with `OpenTelemetryMiddleware` (excluding `/healthz`). |
| `GOOGLE_CLOUD_PROJECT` | *(unset)* | Google Cloud project ID for Cloud Trace export and structured log trace correlation. |
| `LOG_FORMAT` | `text` | Set to `json` for single-line Cloud Logging JSON records with `severity` and `logging.googleapis.com/trace`. |

> **State note:** ADK sessions (`InMemorySessionService`) and A2A tasks (`InMemoryTaskStore`) live in process memory. Deploy with `--max-instances=1` for demo runs if follow-up `GetTask` calls must hit the same instance, or configure a shared `DatabaseTaskStore` for multi-instance deployments.

## Local Development

```bash
cd apps/shipping-agent
uv sync
uv run mypy src tests
uv run pytest
uv run ruff check src tests
uv run ruff format --check src tests
uv tool run deptry .
uv lock --no-config --default-index https://pypi.org/simple
```
