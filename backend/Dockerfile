FROM python:3.11-slim AS builder

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc g++ libpq-dev && rm -rf /var/lib/apt/lists/*

# Production requirements plus the optional managed-PostgreSQL driver.
COPY backend/requirements-prod.txt backend/requirements-postgres.txt ./
RUN pip install --no-cache-dir --user -r requirements-prod.txt -r requirements-postgres.txt

FROM python:3.11-slim

LABEL maintainer="VE-JIT Platform Team"
LABEL org.opencontainers.image.title="vejit-backend"
LABEL org.opencontainers.image.version="0.5.0"

RUN groupadd -r vejit && useradd -r -g vejit vejit
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 curl && rm -rf /var/lib/apt/lists/*

COPY --from=builder /root/.local /home/vejit/.local

# Runtime payload: API, isolated skills, retailer catalog, and static UIs.
# The build context is the repository root (see docker-compose.yml / render.yaml).
COPY backend/app/ /app/app/
COPY backend/.env.example /app/.env.example
COPY skills/ /app/skills/
COPY config/ /app/config/
COPY frontend/ /app/frontend/

ENV EDGE_SKILLS_ROOT=/app/skills
ENV RETAILER_CONFIG=/app/config/retailers.demo.json
ENV PATH=/home/vejit/.local/bin:$PATH
ENV PYTHONPATH=/app

RUN mkdir -p /app/logs /app/audit_logs /app/data && chown -R vejit:vejit /app
USER vejit

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD sh -c 'curl -fsS "http://localhost:${PORT:-8000}/health/live" >/dev/null || exit 1'

# Render injects PORT (default 10000); local/compose defaults to 8000.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
