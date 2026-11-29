# health-assist: one image for the services web, agent-api, worker and tools (and the
# Hermes MCP registration helper). Build context: the repository root (see .dockerignore).
#
#   docker compose build            (from the repository root, with COMPOSE_FILE set in .env)
#
# Stage 1 builds the React app (src/web) with the locked dependencies; stage 2 is the
# Python runtime with the backend package, the schema files and the built app. The image
# runs as an unprivileged user and writes nothing outside /tmp, so services can run with a
# read-only root filesystem.

FROM node:24-bookworm-slim AS web
WORKDIR /build
COPY src/web/package.json src/web/package-lock.json ./
RUN npm ci --no-audit --no-fund --loglevel=error
COPY src/web/ ./
RUN npm run -s build

FROM python:3.13-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    HOME=/tmp \
    HEALTH_SCHEMA_DIR=/opt/health-assist/schema \
    HEALTH_STATIC_DIR=/opt/health-assist/web
# Intake extraction (worker): PDF text layer and rendering (poppler), OCR in German and English.
RUN apt-get update \
    && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-deu tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY src/backend/pyproject.toml /build/pyproject.toml
COPY src/backend/health_assist /build/health_assist
# PyYAML only for agent/register_medical_mcp.py (Hermes configuration); not a backend dependency.
RUN pip install -q /build "PyYAML==6.0.2" && rm -rf /build \
    && useradd --system --uid 10001 --user-group --no-create-home --home-dir /nonexistent \
               --shell /usr/sbin/nologin health
COPY src/db/schema /opt/health-assist/schema
COPY --from=web /build/dist /opt/health-assist/web
RUN chmod -R a+rX /opt/health-assist
USER 10001:10001
WORKDIR /tmp
ENTRYPOINT ["health-assist"]
CMD ["--help"]
