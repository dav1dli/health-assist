#!/usr/bin/env bash
# Apply src/db/roles.sql and src/db/schema/001_baseline.sql to a throwaway PostgreSQL 17
# container and run tests/db/baseline_checks.sql; then apply 002_admin_jobs.sql and run
# tests/db/schema_002_checks.sql; checks that 003_profile_without_muscle_mass.sql refuses a
# database whose muscle mass table holds rows, then applies it and runs
# tests/db/schema_003_checks.sql; then applies 004_wellbeing.sql and runs
# tests/db/schema_004_checks.sql; then applies 005_backups.sql and runs
# tests/db/schema_005_checks.sql; then applies 006_sleep_coverage.sql and runs
# tests/db/schema_006_checks.sql; then applies 007_intake_write.sql and runs
# tests/db/schema_007_checks.sql; then applies 008_intake_discard.sql and runs
# tests/db/schema_008_checks.sql; then applies 009_intake_transcriptions.sql and runs
# tests/db/schema_009_checks.sql; then applies 010_intake_chat.sql and runs
# tests/db/schema_010_checks.sql; then applies 011_assay_write.sql and runs
# tests/db/schema_011_checks.sql; then applies 012_profile_sex_waist.sql and runs
# tests/db/schema_012_checks.sql; then applies 013_intake_answers.sql and runs
# tests/db/schema_013_checks.sql; then applies 014_device_sync.sql and runs
# tests/db/schema_014_checks.sql; then 015_device_sync_import.sql and schema_015_checks.sql;
# then 016_device_sync_rebuild.sql and schema_016_checks.sql; then 017_bp_time_pairing.sql and
# schema_017_checks.sql; then 018_sync_identity_per_type.sql and schema_018_checks.sql;
# then 019_synced_workouts.sql and schema_019_checks.sql;
# then 020_sample_reads.sql and schema_020_checks.sql.
# Prints PASS or FAIL.
# HEALTH_TEST_CONTAINER_PREFIX overrides the container name (default ha-baseline-test).
# Usage (from the repository root): bash tests/db/run_baseline_test.sh
set -euo pipefail

CONTAINER=${HEALTH_TEST_CONTAINER_PREFIX:-ha-baseline-test}
IMAGE=postgres:17-bookworm
DATABASE=health_test
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SECRETS=$(mktemp -d)

cleanup() {
    docker rm -fv "$CONTAINER" >/dev/null 2>&1 || true
    rm -rf "$SECRETS"
}
trap cleanup EXIT

fail() { echo "FAIL: $*"; exit 1; }

# Dummy passwords (never used to log in; the test connects over the local socket).
for name in migrator agent web_read web_write stats_writer intake_agent device_ingest; do
    printf 'dummy-%s-password-0123456789\n' "$name" > "$SECRETS/postgres_${name}_password"
done

docker rm -fv "$CONTAINER" >/dev/null 2>&1 || true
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
echo "== 003_profile_without_muscle_mass.sql refuses a table with rows"
{
    echo "INSERT INTO profile.muscle_mass_entries (subject_key, measured_day, mass_kg, recorded_by)"
    echo "VALUES ('default', DATE '2020-01-01', 30, 'local:test');"
    cat "$ROOT/src/db/schema/003_profile_without_muscle_mass.sql"
} > "$SECRETS/003-with-rows.sql"
if psql_as health_migrator --single-transaction < "$SECRETS/003-with-rows.sql" > "$SECRETS/003.out" 2>&1; then
    fail "003 dropped a muscle mass table that holds rows"
fi
grep -q "refusing to drop" "$SECRETS/003.out" || { cat "$SECRETS/003.out"; fail "003 refusal message"; }
[ "$(psql_as postgres -A -t -c "SELECT to_regclass('profile.muscle_mass_entries') IS NOT NULL")" = t ] \
    || fail "refused 003 changed the schema"
echo "== 003_profile_without_muscle_mass.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/003_profile_without_muscle_mass.sql" || fail "003"
echo "== schema_003_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_003_checks.sql" || fail "003 checks"
echo "== 004_wellbeing.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/004_wellbeing.sql" || fail "004_wellbeing.sql"
echo "== schema_004_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_004_checks.sql" || fail "004 checks"
echo "== 005_backups.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/005_backups.sql" || fail "005_backups.sql"
echo "== schema_005_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_005_checks.sql" || fail "005 checks"
echo "== 006_sleep_coverage.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/006_sleep_coverage.sql" || fail "006_sleep_coverage.sql"
echo "== schema_006_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_006_checks.sql" || fail "006 checks"
echo "== 007_intake_write.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/007_intake_write.sql" || fail "007_intake_write.sql"
echo "== schema_007_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_007_checks.sql" || fail "007 checks"
echo "== 008_intake_discard.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/008_intake_discard.sql" || fail "008_intake_discard.sql"
echo "== schema_008_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_008_checks.sql" || fail "008 checks"
echo "== 009_intake_transcriptions.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/009_intake_transcriptions.sql" || fail "009_intake_transcriptions.sql"
echo "== schema_009_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_009_checks.sql" || fail "009 checks"
echo "== 010_intake_chat.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/010_intake_chat.sql" || fail "010_intake_chat.sql"
echo "== schema_010_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_010_checks.sql" || fail "010 checks"
echo "== 011_assay_write.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/011_assay_write.sql" || fail "011_assay_write.sql"
echo "== schema_011_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_011_checks.sql" || fail "011 checks"
echo "== 012_profile_sex_waist.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/012_profile_sex_waist.sql" || fail "012_profile_sex_waist.sql"
echo "== schema_012_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_012_checks.sql" || fail "012 checks"
echo "== 013_intake_answers.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/013_intake_answers.sql" || fail "013_intake_answers.sql"
echo "== schema_013_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_013_checks.sql" || fail "013 checks"
echo "== 014_device_sync.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/014_device_sync.sql" || fail "014_device_sync.sql"
echo "== schema_014_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_014_checks.sql" || fail "014 checks"
echo "== 015_device_sync_import.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/015_device_sync_import.sql" || fail "015_device_sync_import.sql"
echo "== schema_015_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_015_checks.sql" || fail "015 checks"
echo "== 016_device_sync_rebuild.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/016_device_sync_rebuild.sql" || fail "016_device_sync_rebuild.sql"
echo "== schema_016_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_016_checks.sql" || fail "016 checks"
echo "== 017_bp_time_pairing.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/017_bp_time_pairing.sql" || fail "017_bp_time_pairing.sql"
echo "== schema_017_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_017_checks.sql" || fail "017 checks"
echo "== 018_sync_identity_per_type.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/018_sync_identity_per_type.sql" || fail "018_sync_identity_per_type.sql"
echo "== schema_018_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_018_checks.sql" || fail "018 checks"
echo "== 019_synced_workouts.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/019_synced_workouts.sql" || fail "019_synced_workouts.sql"
echo "== schema_019_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_019_checks.sql" || fail "019 checks"
echo "== 020_sample_reads.sql (as health_migrator, one transaction)"
psql_as health_migrator --single-transaction < "$ROOT/src/db/schema/020_sample_reads.sql" || fail "020_sample_reads.sql"
echo "== schema_020_checks.sql"
psql_as postgres < "$ROOT/tests/db/schema_020_checks.sql" || fail "020 checks"

echo "PASS"
