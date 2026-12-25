#!/usr/bin/env bash
# Web UI tests: typecheck, unit tests, build, then a headless smoke over every route for each
# role against the real backend and a throwaway database (synthetic data only).
#
#   1. src/web: npm ci, npm run typecheck, npm test, npm run build (host Node >= 22, or a
#      node container when HEALTH_WEB_NODE=docker or npm is missing);
#   2. builds the backend test image $PREFIX:latest (as tests/backend/run_backend_tests.sh);
#   3. starts PostgreSQL ($PREFIX-db) and a runner ($PREFIX-runner) that seeds a database with
#      tests/web/seed.py (backend test fixtures + invented recent device data, then a stats
#      refresh) and runs one `health-assist web serve` per identity on loopback ports, each
#      with HEALTH_DEV_IDENTITY and the built app (HEALTH_STATIC_DIR):
#        8601 local admin   8602 admin@example.com   8603 user@example.com
#        8604 reader@example.com   8605 stranger@example.com (no principal)
#        8606 local admin, database unreachable   8607 local admin, empty schema
#   4. runs tests/web/smoke.mjs with Playwright ($PREFIX-browser) in the runner's network
#      namespace: every route per role, no console errors, no failed API calls except the
#      expected 403s, the right menu items; HEALTH_WEB_SCREENSHOTS=1 also saves full-page
#      screenshots (desktop and 390 px) to tests/web/screenshots/;
#   5. removes the containers and the network.
#
# Usage (from anywhere): bash tests/web/run_web_test.sh
# HEALTH_TEST_CONTAINER_PREFIX overrides the container, network and image name prefix
# (default ha-web-test). HEALTH_WEB_SERVE=1 keeps the stack running after the smoke (Ctrl-C
# to stop), for manual inspection with `docker exec`. Prints PASS or FAIL.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PREFIX=${HEALTH_TEST_CONTAINER_PREFIX:-ha-web-test}
NET=$PREFIX-net
DB=$PREFIX-db
RUNNER=$PREFIX-runner
BROWSER=$PREFIX-browser
NODE_RUNNER=$PREFIX-node
IMAGE=$PREFIX:latest
PG_IMAGE=postgres:17-bookworm
NODE_IMAGE=node:24-bookworm-slim
PLAYWRIGHT_VERSION=1.65.1
PLAYWRIGHT_IMAGE=mcr.microsoft.com/playwright:v$PLAYWRIGHT_VERSION-noble
WEB=$ROOT/src/web
TMP=$(mktemp -d)

cleanup() {
    docker rm -fv "$DB" "$RUNNER" "$BROWSER" "$NODE_RUNNER" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    rm -rf "$TMP"
}
trap cleanup EXIT

fail() { echo "FAIL: $*"; exit 1; }
step() { echo "== $*"; }

cleanup

# ---- 1. frontend ------------------------------------------------------------------------------
node_major() { node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0; }
if [ "${HEALTH_WEB_SKIP_FRONTEND:-0}" = 1 ]; then
    step "frontend skipped (HEALTH_WEB_SKIP_FRONTEND=1)"
    [ -f "$WEB/dist/index.html" ] || fail "no build in src/web/dist"
elif [ "${HEALTH_WEB_NODE:-host}" = host ] && command -v npm >/dev/null && [ "$(node_major)" -ge 22 ]; then
    step "frontend (host node $(node --version))"
    (cd "$WEB" && npm ci --no-audit --no-fund --loglevel=error) || fail "npm ci"
    (cd "$WEB" && npm run -s typecheck) || fail "typecheck"
    (cd "$WEB" && npm test --silent) || fail "unit tests"
    (cd "$WEB" && npm run -s build >/dev/null) || fail "build"
else
    step "frontend ($NODE_IMAGE)"
    # A copy without node_modules, so the host's native packages are left alone.
    docker create --name "$NODE_RUNNER" -w /web "$NODE_IMAGE" sh -ec '
        npm ci --no-audit --no-fund --loglevel=error
        npm run -s typecheck
        npm test --silent
        npm run -s build >/dev/null' >/dev/null
    tar -C "$WEB" --exclude=node_modules --exclude=dist -cf - . | docker cp - "$NODE_RUNNER:/web" >/dev/null
    docker start -a "$NODE_RUNNER" || fail "frontend checks"
    rm -rf "$WEB/dist"
    docker cp "$NODE_RUNNER:/web/dist" "$WEB/dist" >/dev/null
fi
[ -f "$WEB/dist/index.html" ] || fail "build produced no index.html"

# ---- 2.-3. backend and data -------------------------------------------------------------------
mkdir -p "$TMP/secrets"
chmod 0700 "$TMP/secrets"
random_secret() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
for name in migrator agent web_read web_write stats_writer intake_agent device_ingest superuser; do
    random_secret > "$TMP/secrets/postgres_${name}_password"
done
chmod 0600 "$TMP/secrets"/*

step "test image $IMAGE"
docker build -q -t "$IMAGE" -f - "$ROOT/src/backend" >/dev/null <<'EOF' || fail "image build"
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
COPY pyproject.toml /build/pyproject.toml
COPY health_assist /build/health_assist
RUN pip install -q "/build[test]" && rm -rf /build
EOF

step "database $DB"
docker network create "$NET" >/dev/null
docker run -d --name "$DB" --network "$NET" \
    -e POSTGRES_PASSWORD="$(cat "$TMP/secrets/postgres_superuser_password")" "$PG_IMAGE" >/dev/null \
    || fail "could not start $DB"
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

step "runner $RUNNER (seed, refresh, servers)"
docker create --name "$RUNNER" --network "$NET" \
    -v "$ROOT:/app:ro" -w /app \
    -e PYTHONPATH=/app/src/backend -e PYTHONDONTWRITEBYTECODE=1 \
    -e HEALTH_TEST_DB_HOST="$DB" -e HEALTH_TEST_DB_PORT=5432 -e HEALTH_TEST_SECRETS_DIR=/secrets \
    "$IMAGE" sleep infinity >/dev/null
docker cp "$TMP/secrets" "$RUNNER:/secrets" >/dev/null
docker start "$RUNNER" >/dev/null
docker exec "$RUNNER" python tests/web/seed.py /work/env /work/docs /work/seed-secrets || fail "seed"
docker exec "$RUNNER" python -c '
import sys; sys.path.insert(0, "tests/backend")
from pathlib import Path
from conftest import create_test_database, make_base_env, make_secrets_dir
env = create_test_database(make_base_env(make_secrets_dir(Path("/work/empty-secrets"))))
Path("/work/env-empty").write_text("".join(f"{k}={v}\n" for k, v in env.items()))' || fail "empty database"

serve() {  # port identity env-file [extra KEY=VALUE...]
    local port=$1 identity=$2 envfile=$3
    shift 3
    docker exec -d "$RUNNER" sh -c "set -a; . $envfile; set +a; export $* HEALTH_DEV_IDENTITY='$identity' \
        HEALTH_BIND_HOST=127.0.0.1 HEALTH_BIND_PORT=$port HEALTH_ALLOWED_HOSTS=127.0.0.1:$port HEALTH_ALLOWED_ORIGINS=http://127.0.0.1:$port HEALTH_STATIC_DIR=/app/src/web/dist \
        HEALTH_READ_RATE_LIMIT=100000 HEALTH_WRITE_RATE_LIMIT=100000 HEALTH_LOG_LEVEL=WARNING; \
        exec python -m health_assist web serve > /work/serve-$port.log 2>&1"
}
serve 8601 local:admin /work/env
serve 8602 google:admin@example.com /work/env
serve 8603 google:user@example.com /work/env
serve 8604 google:reader@example.com /work/env
serve 8605 google:stranger@example.com /work/env
serve 8606 local:admin /work/env HEALTH_DB_PORT=1 HEALTH_DB_CONNECT_TIMEOUT=1
serve 8607 local:admin /work/env-empty
docker exec "$RUNNER" python -c '
import time, urllib.request
for port in range(8601, 8608):
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/healthz", timeout=2).read()
            break
        except Exception:
            time.sleep(0.5)
    else:
        raise SystemExit(f"server on {port} did not start: " + open(f"/work/serve-{port}.log").read()[-2000:])
' || fail "servers"

# ---- 4. browser smoke ---------------------------------------------------------------------------
if [ "${HEALTH_WEB_SKIP_SMOKE:-0}" = 1 ]; then
    echo "Stack running without the smoke (ports 8601-8607 inside $RUNNER). Ctrl-C to stop."
    while true; do sleep 3600; done
fi
step "browser smoke ($PLAYWRIGHT_IMAGE)"
SHOTS=0
if [ "${HEALTH_WEB_SCREENSHOTS:-0}" = 1 ]; then
    SHOTS=1
    mkdir -p "$TMP/shots"
    chmod 0777 "$TMP/shots"
fi
docker create --name "$BROWSER" --network "container:$RUNNER" --ipc=host -w /smoke \
    -e SCREENSHOTS="$SHOTS" "$PLAYWRIGHT_IMAGE" sh -ec "
        cp /smoke.mjs smoke.mjs
        npm init -y >/dev/null
        npm i --no-audit --no-fund --loglevel=error playwright@$PLAYWRIGHT_VERSION >/dev/null
        node smoke.mjs" >/dev/null
docker cp "$ROOT/tests/web/smoke.mjs" "$BROWSER:/smoke.mjs" >/dev/null
status=0
docker start -a "$BROWSER" || status=$?
if [ "$SHOTS" = 1 ]; then
    rm -rf "$ROOT/tests/web/screenshots"
    docker cp "$BROWSER:/smoke/screenshots" "$ROOT/tests/web/screenshots" >/dev/null 2>&1 || true
fi
if [ "$status" -ne 0 ]; then
    for port in $(seq 8601 8607); do
        docker exec "$RUNNER" sh -c "grep -iE 'error|traceback' /work/serve-$port.log | tail -5" || true
    done
    fail "browser smoke"
fi

if [ "${HEALTH_WEB_SERVE:-0}" = 1 ]; then
    echo "Stack running (ports 8601-8607 inside $RUNNER). Ctrl-C to stop."
    while true; do sleep 3600; done
fi
echo "PASS"
