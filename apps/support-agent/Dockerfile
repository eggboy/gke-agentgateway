FROM python:3.12-slim-trixie

COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser \
    && chmod 1777 /tmp

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache

COPY src/ ./src/
RUN uv sync --frozen --no-dev --no-cache

RUN printf '#!/bin/sh\nset -e\ncat /etc/ssl/certs/ca-certificates.crt > /tmp/combined-ca.pem\nif [ -f /etc/swp-ca/swp-ca.pem ]; then\n  printf "\\n" >> /tmp/combined-ca.pem\n  cat /etc/swp-ca/swp-ca.pem >> /tmp/combined-ca.pem\nfi\nexport SSL_CERT_FILE=/tmp/combined-ca.pem\nexport REQUESTS_CA_BUNDLE=/tmp/combined-ca.pem\nexport GRPC_DEFAULT_SSL_ROOTS_FILE_PATH=/tmp/combined-ca.pem\nexec python -m support_agent.server\n' > /app/entrypoint.sh \
    && chmod 0755 /app/entrypoint.sh

USER 10001

EXPOSE 8080

ENTRYPOINT ["/app/entrypoint.sh"]
