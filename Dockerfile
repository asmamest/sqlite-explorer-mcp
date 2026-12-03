# syntax=docker/dockerfile:1

# ---- Stage 1: build ----
FROM python:3.12-slim AS builder

WORKDIR /build
COPY pyproject.toml README.md MANIFEST.in ./
COPY src/ ./src/

RUN pip install --no-cache-dir build && \
    python -m build --wheel

# ---- Stage 2: runtime ----
FROM python:3.12-slim AS runtime

RUN groupadd -r mcp && useradd -r -g mcp -d /app -s /sbin/nologin mcp

WORKDIR /app
COPY --from=builder /build/dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm /tmp/*.whl

RUN mkdir -p /data && chown -R mcp:mcp /app /data

ENV PYTHONUNBUFFERED=1 \
    SQLITE_DB_PATH=""

USER mcp
ENTRYPOINT ["sqlite-explorer-mcp"]
