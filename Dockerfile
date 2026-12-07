# syntax=docker/dockerfile:1.7
# Two images from one file:
#   default target   the API daemon, or the MCP server with the "mcp" argument
#   --target ui      the web dashboard, which proxies API calls to BACKEND_URL

# ── Web dashboard ────────────────────────────────────────────────────────────
FROM node:22-slim AS ui-builder

WORKDIR /build/ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --ignore-scripts
COPY ui/ ./

# Next.js fixes both values at build time. An empty public URL makes the browser
# use the dashboard's own origin, so only one port has to be reachable.
ARG BACKEND_URL=http://kryptodb:8000
ENV BACKEND_URL=${BACKEND_URL} NEXT_PUBLIC_KRYPTODB_URL="" NEXT_TELEMETRY_DISABLED=1
RUN npm run build

FROM node:22-slim AS ui

WORKDIR /app
COPY --from=ui-builder /build/ui/.next/standalone ./
COPY --from=ui-builder /build/ui/.next/static ./.next/static
COPY --from=ui-builder /build/ui/public ./public
ENV NODE_ENV=production HOSTNAME=0.0.0.0 PORT=3000
USER node
EXPOSE 3000
CMD ["node", "server.js"]

# ── Python dependencies, from uv.lock ────────────────────────────────────────
FROM python:3.12-slim AS python-builder

WORKDIR /build
RUN pip install --no-cache-dir uv
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-emit-project -o requirements.txt \
    && uv pip install --no-cache --prefix=/install -r requirements.txt

# Only needed with KRYPTODB_USE_REAL_EMBEDDINGS=1; adds several hundred MB
ARG INSTALL_EMBEDDINGS=0
RUN if [ "$INSTALL_EMBEDDINGS" = "1" ]; then \
        uv pip install --no-cache --prefix=/install --torch-backend=cpu sentence-transformers; \
    fi

# ── API daemon / MCP server ──────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

LABEL org.opencontainers.image.title="KryptoDB"
LABEL org.opencontainers.image.description="GraphRAG & Multi-Agent Memory Infrastructure on Neo4j"
LABEL org.opencontainers.image.source="https://github.com/HarK-github/KryptoDB"

RUN addgroup --system kryptodb && adduser --system --ingroup kryptodb --no-create-home kryptodb

WORKDIR /app
COPY --from=python-builder /install /usr/local
COPY kryptodb/ ./kryptodb/
COPY --chmod=755 docker-entrypoint.sh ./

# Everything written at runtime goes to the volume; /app is read-only to this user
RUN mkdir -p /data && chown kryptodb:kryptodb /data
VOLUME ["/data"]
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    KRYPTODB_KEY_DB_PATH=/data/api_keys.db \
    KRYPTODB_AUDIT_DB=/data/audit.db \
    KRYPTODB_CHECKPOINT_DB=/data/checkpointer.sqlite

USER kryptodb

HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"

EXPOSE 8000
ENTRYPOINT ["./docker-entrypoint.sh"]
CMD ["web"]
