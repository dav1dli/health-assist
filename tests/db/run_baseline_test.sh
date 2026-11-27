#!/usr/bin/env bash
# Apply src/db/roles.sql and src/db/schema/001_baseline.sql to a throwaway PostgreSQL 17
# container and run tests/db/baseline_checks.sql; then apply 002_admin_jobs.sql and run
# tests/db/schema_002_checks.sql. Prints PASS or FAIL.
# HEALTH_TEST_CONTAINER_PREFIX overrides the container name (default ha-baseline-test).
# Usage (from the repository root): bash tests/db/run_baseline_test.sh
set -euo pipefail

CONTAINER=${HEALTH_TEST_CONTAINER_PREFIX:-ha-baseline-test}
IMAGE=postgres:17-bookworm
DATABASE=health_test
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SECRETS=$(mktemp -d)

cleanup() {
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
    rm -rf "$SECRETS"
}
trap cleanup EXIT

fail() { echo "FAIL: $*"; exit 1; }

# Dummy passwords (never used to log in; the test connects over the local socket).
for name in migrator agent web_read web_write stats_writer; do
    printf 'dummy-%s-password-0123456789\n' "$name" > "$SECRETS/postgres_${name}_password"
done

docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
docker run -d --name "$CONTAINER" \
    -e POSTGRES_PASSWORD=dummy-superuser-password \
    -e POSTGRES_DB="$DATABASE" \
    "$IMAGE" >/dev/null || fail "could not start container"

# The init phase runs a socket-only server; wait for the final server on TCP.
for _ in $(seq 1 60); do
    if docker exec "$CONTAINER" pg_isready -q -h 127.0.0.1 -U postgres -d "$DATABASE" 2>/dev/null; then
        break
    fi
    sleep 1
done
docker exec "$CONTAINER" pg_isready -q -h 127.0.0.1 -U postgres -d "$DATABASE" || fail "database did not start"

docker exec "$CONTAINER" mkdir -p /run/health-postgres-secrets
docker cp "$SECRETS/." "$CONTAINER:/run/health-postgres-secrets/" >/dev/null
docker exec "$CONTAINER" sh -c 'chown -R postgres:postgres /run/health-postgres-secrets && chmod 0500 /run/health-postgres-secrets && chmod 0400 /run/health-postgres-secrets/*'

psql_as() {  # psql_as <user> [extra psql args...] < file
    local user=$1; shift
    docker exec -i "$CONTAINER" psql -X -q -v ON_ERROR_STOP=1 -U "$user" -d "$DATABASE" "$@"
}

echo "== roles.sql"
psql_as postgres < "$ROOT/src/db/roles.sql" || fail "roles.sql"
echo "== roles.sql (second run, idempotency)"
psql_as postgres < "$ROOT/src/db/roles.sql" || fail "roles.sql is not idempotent"
echo "== 001_baseline.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/001_baseline.sql" || fail "001_baseline.sql"
echo "== baseline_checks.sql"
psql_as postgres < "$ROOT/tests/db/baseline_checks.sql" || fail "baseline checks"
echo "== 002_admin_jobs.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/002_admin_jobs.sql" || fail "002_admin_jobs.sql"
echo "== schema_002_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_002_checks.sql" || fail "002 checks"

echo "PASS"
