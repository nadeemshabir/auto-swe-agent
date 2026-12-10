# docker/api.Dockerfile
# Packages the FastAPI gateway (app/main.py) — the public face of the system.
#
# Responsibilities:
#   • Receive GitHub webhook events (HMAC-verified)
#   • Enqueue run_issue tasks onto the Redis/Celery broker
#   • Serve the read API for run status and step traces (backed by PostgreSQL)
#
# This image does NOT contain heavy ML deps (sentence-transformers, chromadb).
# It only needs FastAPI, its transport layer, the DB client, and the Celery
# client (to enqueue tasks — it never executes them).
#
# Build:
#   docker build -f docker/api.Dockerfile -t auto-swe-api:latest .
#
# Run (standalone, for local testing):
#   docker run --env-file .env -p 8000:8000 auto-swe-api:latest
#
# In production use docker-compose / Kubernetes to wire it to Redis & Postgres.

# ── Base ─────────────────────────────────────────────────────────────────────
# Pin to a specific digest in production for a reproducible supply chain.
FROM python:3.12-slim-bookworm

# ── System deps ───────────────────────────────────────────────────────────────
# We only need libpq for the psycopg2-binary wheel and curl for healthchecks.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl \
    && rm -rf /var/lib/apt/lists/*

# ── App user (non-root) ───────────────────────────────────────────────────────
# Running as non-root is mandatory for hardened production deployments.
RUN groupadd --gid 1001 appgroup \
    && useradd --uid 1001 --gid appgroup --shell /bin/bash --create-home appuser

# ── Working directory ─────────────────────────────────────────────────────────
WORKDIR /app

# ── Python dependencies ───────────────────────────────────────────────────────
# Copy ONLY requirements first so Docker can cache this layer separately.
# The heavy ML deps (sentence-transformers, chromadb, tree-sitter) are NOT
# needed here — they live in the worker image only.
COPY requirements.txt .

# Install a trimmed set: FastAPI stack + Celery client + DB driver, at the
# versions requirements.txt pins, so the api and migrate images run the same
# library versions as the worker and the tests. Unpinned, a rebuild takes
# whatever is newest: SQLAlchemy 2.1 made psycopg 3 the default driver for
# postgresql:// URLs, and with only psycopg2 installed the migrate container
# failed and the api never started. The count check fails the build if a
# package here loses its pin in requirements.txt.
ARG API_PACKAGES="fastapi uvicorn.standard. httpx celery redis packaging sqlalchemy alembic psycopg2-binary python-dotenv anthropic google-genai"
RUN pattern="^($(echo $API_PACKAGES | tr ' ' '|'))==" \
    && grep -iE "$pattern" requirements.txt > /tmp/api-requirements.txt \
    && test "$(wc -l < /tmp/api-requirements.txt)" -eq "$(echo $API_PACKAGES | wc -w)" \
    && pip install --no-cache-dir -r /tmp/api-requirements.txt \
    && rm /tmp/api-requirements.txt

# Fail the build, not the deploy, when a release changes what these import:
# Celery's Redis transport (kombu 5.7 dropped its `packaging` dependency but
# still imports it, which broke every enqueue) and the driver SQLAlchemy picks
# for postgresql:// URLs (create_engine imports it without connecting).
RUN python -c "import kombu.transport.redis; from sqlalchemy import create_engine; create_engine('postgresql://agent@postgres/auto_swe_agent')"

# ── Application source ────────────────────────────────────────────────────────
# Copy the source packages the API needs. We deliberately exclude venv/,
# agent/retrieval.py heavy deps, and other worker-only code.
COPY app/       ./app/
COPY agent/     ./agent/
COPY workers/   ./workers/
COPY db/        ./db/
COPY alembic.ini .

# ── Ownership ─────────────────────────────────────────────────────────────────
RUN chown -R appuser:appgroup /app
USER appuser

# ── Port ──────────────────────────────────────────────────────────────────────
EXPOSE 8000

# ── Healthcheck ───────────────────────────────────────────────────────────────
# Docker and Kubernetes use this to know when the container is ready.
# /healthz is a lightweight endpoint in app/main.py.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/healthz || exit 1

# ── Entrypoint ────────────────────────────────────────────────────────────────
# Run uvicorn with 2 worker processes. For more scale, increase --workers
# or use a Kubernetes HPA to spin up more replicas of this container.
CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "2", \
     "--log-level", "info"]
