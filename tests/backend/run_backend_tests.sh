#!/usr/bin/env bash
# Backend tests (unit + database integration) in throwaway containers, synthetic data only.
#
#   1. builds the test image ha-core-test:latest (python:3.13-slim + the intake OCR tools +
#      src/backend[test]);
#   2. starts PostgreSQL 17 (ha-core-test-db) with the login password files that
#      src/db/roles.sql reads; each integration test creates its own database;
#   3. runs pytest in ha-core-test-runner on the same network, with the repository mounted
#      read-only (the mounted source shadows the installed copy, so edits need no rebuild
#      unless dependencies change);
#   4. removes the containers and the network.
#
# Usage (from anywhere): bash tests/backend/run_backend_tests.sh [extra pytest args]
# HEALTH_TEST_CONTAINER_PREFIX overrides the container, network and image name prefix (default ha-core-test).
# Prints PASS or FAIL.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PREFIX=${HEALTH_TEST_CONTAINER_PREFIX:-ha-core-test}
NET=$PREFIX-net
DB=$PREFIX-db
RUNNER=$PREFIX-runner
IMAGE=$PREFIX:latest
PG_IMAGE=postgres:17-bookworm
TMP=$(mktemp -d)

cleanup() {
    docker rm -fv "$DB" "$RUNNER" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    rm -rf "$TMP"
}
trap cleanup EXIT

fail() { echo "FAIL: $*"; exit 1; }
step() { echo "== $*"; }

cleanup
mkdir -p "$TMP/secrets"
chmod 0700 "$TMP/secrets"

# Throwaway credentials, random per run (never used outside these containers).
random_secret() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
for name in migrator agent web_read web_write stats_writer intake_agent device_ingest superuser; do
    random_secret > "$TMP/secrets/postgres_${name}_password"
done
chmod 0600 "$TMP/secrets"/*

step "test image $IMAGE"
docker build -q -t "$IMAGE" -f - "$ROOT/src/backend" >/dev/null <<'EOF' || fail "image build"
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends poppler-utils tesseract-ocr \
        tesseract-ocr-deu tesseract-ocr-eng >/dev/null && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml /build/pyproject.toml
COPY health_assist /build/health_assist
RUN pip install -q "/build[test]" && rm -rf /build
EOF

step "database $DB"
docker network create "$NET" >/dev/null
docker run -d --name "$DB" --network "$NET" \
    -e POSTGRES_PASSWORD="$(cat "$TMP/secrets/postgres_superuser_password")" \
    "$PG_IMAGE" >/dev/null || fail "could not start $DB"
for _ in $(seq 1 60); do
    docker exec "$DB" pg_isready -q -h 127.0.0.1 -U postgres 2>/dev/null && break
    sleep 1
done
docker exec "$DB" pg_isready -q -h 127.0.0.1 -U postgres || fail "database did not start"
docker exec "$DB" mkdir -p /run/health-postgres-secrets
for name in migrator agent web_read web_write stats_writer intake_agent device_ingest; do
    docker cp "$TMP/secrets/postgres_${name}_password" "$DB:/run/health-postgres-secrets/" >/dev/null
done
docker exec "$DB" sh -c 'chown -R postgres:postgres /run/health-postgres-secrets && chmod 0500 /run/health-postgres-secrets && chmod 0400 /run/health-postgres-secrets/*'

step "pytest"
# Secrets are copied into the runner (not bind-mounted) so file modes do not depend on the host.
docker create --name "$RUNNER" --network "$NET" \
    -v "$ROOT:/app:ro" -w /app \
    -e PYTHONPATH=/app/src/backend -e PYTHONDONTWRITEBYTECODE=1 \
    -e HEALTH_TEST_DB_HOST="$DB" -e HEALTH_TEST_DB_PORT=5432 -e HEALTH_TEST_SECRETS_DIR=/secrets \
    "$IMAGE" python -m pytest -q -rs tests/backend "$@" >/dev/null
docker cp "$TMP/secrets" "$RUNNER:/secrets" >/dev/null
if docker start -a "$RUNNER"; then
    echo "PASS"
else
    fail "pytest"
fi
