#!/usr/bin/env bash
# End-to-end test of the bundle tooling with synthetic data and throwaway containers.
#
#   legacy part: legacy DB (roles + legacy migrations 001-034 + legacy_fixture.sql)
#     -> export-legacy -> verify -> load into a fresh baseline DB (new1) -> spot checks
#   round trip: export (backup) from new1 -> load into a second baseline DB (new2) -> compare
#   plus negative tests (wrong password, tampered members, non-empty target, unsafe
#   password file, escaping symlink, existing output) and an opaque-member-name check.
#   Baseline databases get every schema file (001...); a 001-only database checks how
#   001-layout bundles meet migration 003 (profile.muscle_mass_entries removed): an empty
#   member loads, a non-empty one is refused.
#
# Usage (from the repository root): bash tests/bundle/run_bundle_test.sh
# The legacy migrations are read from $LEGACY_DB_DIR (default: ../health-assistant/database,
# the legacy repository next to this one). Without them the legacy part prints SKIP and
# new1 is seeded from tests/bundle/baseline_fixture.sql instead; everything else runs.
# Containers are named ha-bundle-test-* (HEALTH_TEST_CONTAINER_PREFIX overrides the prefix) and are
# removed on exit. Prints PASS or FAIL.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
LEGACY_DB_DIR=${LEGACY_DB_DIR:-$ROOT/../health-assistant/database}
PREFIX=${HEALTH_TEST_CONTAINER_PREFIX:-ha-bundle-test}
NET=$PREFIX-net
LEGACY=$PREFIX-legacy
NEW1=$PREFIX-new1
NEW2=$PREFIX-new2
TOOLS=$PREFIX-tools
PG_IMAGE=postgres:17-bookworm
PY_IMAGE=python:3.13-slim
TMP=$(mktemp -d)

cleanup() {
    docker rm -f "$LEGACY" "$NEW1" "$NEW2" "$TOOLS" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    rm -rf "$TMP"
}
trap cleanup EXIT

fail() { echo "FAIL: $*"; exit 1; }
step() { echo "== $*"; }

if [ -d "$LEGACY_DB_DIR/migrations" ] && [ -f "$LEGACY_DB_DIR/init/01-roles.sql" ]; then
    HAVE_LEGACY=1
else
    HAVE_LEGACY=0
    echo "SKIP: legacy end-to-end test (legacy migrations not found in $LEGACY_DB_DIR; set LEGACY_DB_DIR)"
fi

cleanup
docker network create "$NET" >/dev/null

# ---- Databases ---------------------------------------------------------------------------

db_password() { printf 'test-%s-password-0123456789' "$1"; }

start_db() {  # start_db <container> <database> <login names...>
    local container=$1 database=$2; shift 2
    local secrets="$TMP/secrets-$container"
    mkdir -p "$secrets"
    for name in "$@"; do db_password "$name" > "$secrets/postgres_${name}_password"; done
    docker run -d --name "$container" --network "$NET" \
        -e POSTGRES_PASSWORD=dummy-superuser-password -e POSTGRES_DB="$database" \
        "$PG_IMAGE" >/dev/null || fail "could not start $container"
    for _ in $(seq 1 60); do
        docker exec "$container" pg_isready -q -h 127.0.0.1 -U postgres -d "$database" 2>/dev/null && break
        sleep 1
    done
    docker exec "$container" pg_isready -q -h 127.0.0.1 -U postgres -d "$database" || fail "$container did not start"
    docker exec "$container" mkdir -p /run/health-postgres-secrets
    docker cp "$secrets/." "$container:/run/health-postgres-secrets/" >/dev/null
    docker exec "$container" sh -c 'chown -R postgres:postgres /run/health-postgres-secrets && chmod 0500 /run/health-postgres-secrets && chmod 0400 /run/health-postgres-secrets/*'
}

psql_in() {  # psql_in <container> <database> [psql args...]
    local container=$1 database=$2; shift 2
    docker exec -i "$container" psql -X -q -v ON_ERROR_STOP=1 -U postgres -d "$database" "$@"
}

query() {  # query <container> <database> <sql>  -> unaligned single value(s)
    psql_in "$1" "$2" -A -t -c "$3"
}

apply_schema() {  # apply_schema <container> <database> [last version prefix, e.g. 001]: schema files in order
    local file name
    for file in "$ROOT"/src/db/schema/[0-9][0-9][0-9]_*.sql; do
        name=$(basename "$file" .sql)
        if [ -n "${3:-}" ] && [ "$((10#${name%%_*}))" -gt "$((10#$3))" ]; then break; fi
        docker exec -i "$1" psql -X -q -v ON_ERROR_STOP=1 -U health_migrator -d "$2" --single-transaction \
            < "$file" || fail "$name on $1/$2"
    done
}

start_baseline() {  # start_baseline <container>
    start_db "$1" health migrator agent web_read web_write stats_writer intake_agent device_ingest
    psql_in "$1" health < "$ROOT/src/db/roles.sql" || fail "roles.sql on $1"
    apply_schema "$1" health
}

create_database() {  # create_database <container> <database> [last version prefix]
    psql_in "$1" health -c "CREATE DATABASE $2" >/dev/null || fail "create database $2"
    psql_in "$1" "$2" < "$ROOT/src/db/roles.sql" >/dev/null || fail "roles.sql on $1/$2"
    apply_schema "$1" "$2" "${3:-}"
}

# A table the current schema removed (migration 003) is skipped by the round-trip checks.
table_exists() {  # table_exists <container> <database> <table>
    [ "$(query "$1" "$2" "SELECT to_regclass('$3') IS NOT NULL")" = t ]
}

if [ "$HAVE_LEGACY" = 1 ]; then
    step "legacy database (roles + migrations 001-034 + synthetic fixture)"
    start_db "$LEGACY" health_assistant migrator importer reader intake reviewer reviewer_ui
    psql_in "$LEGACY" health_assistant < "$LEGACY_DB_DIR/init/01-roles.sql" >/dev/null || fail "legacy roles"
    docker exec "$LEGACY" mkdir -p /legacy
    docker cp "$LEGACY_DB_DIR/migrations" "$LEGACY:/legacy/migrations" >/dev/null
    {
        echo "BEGIN; SET ROLE health_migrator;"
        echo "CREATE SCHEMA IF NOT EXISTS health AUTHORIZATION health_migrator;"
        echo "CREATE TABLE IF NOT EXISTS health.schema_migrations (version TEXT PRIMARY KEY, sha256 TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now());"
        for file in "$LEGACY_DB_DIR"/migrations/0[0-3][0-9]_*.sql; do
            name=$(basename "$file" .sql)
            [ "$((10#${name%%_*}))" -le 34 ] || continue
            echo "\\i /legacy/migrations/$name.sql"
            echo "INSERT INTO health.schema_migrations (version, sha256) VALUES ('$name', 'test');"
        done
        echo "COMMIT;"
    } > "$TMP/apply-legacy.sql"
    psql_in "$LEGACY" health_assistant < "$TMP/apply-legacy.sql" >/dev/null || fail "legacy migrations"
    [ "$(query "$LEGACY" health_assistant "SELECT max(version) FROM health.schema_migrations")" = "034_heart_rate_stats" ] \
        || fail "legacy migrations did not end at 034"
    psql_in "$LEGACY" health_assistant < "$ROOT/tests/bundle/legacy_fixture.sql" >/dev/null || fail "legacy fixture"
fi

step "baseline databases"
start_baseline "$NEW1"
start_baseline "$NEW2"

# ---- Tools container ---------------------------------------------------------------------

step "tools container (python 3.13, psycopg, pyzipper)"
docker run -d --name "$TOOLS" --network "$NET" -v "$ROOT/src:/app/src:ro" \
    -e PYTHONPATH=/app/src/backend -e PYTHONDONTWRITEBYTECODE=1 "$PY_IMAGE" sleep infinity >/dev/null
docker exec "$TOOLS" pip install -q --disable-pip-version-check --root-user-action=ignore "psycopg[binary]>=3.1" pyzipper \
    >/dev/null || fail "pip install"

in_tools() { docker exec -i "$TOOLS" "$@"; }
bundle() { docker exec -i "$TOOLS" python -m health_assist.bundle "$@"; }

# Synthetic evidence files, secrets and password files (inside the container only).
in_tools sh -euc "
    mkdir -p /work/docs/clinical /work/docs/intake /work/docs/nested/deep /work/secrets /work/docs-bad
    umask 077
    printf '# Synthetic lab report\n' > /work/docs/clinical/lab-2024-01.md
    printf 'Synthetic upload A\n' > /work/docs/intake/upload-a.md
    printf 'hidden synthetic note\n' > /work/docs/.hidden-note
    head -c 300000 /dev/urandom > /work/docs/nested/deep/scan.bin
    ln -s clinical/lab-2024-01.md /work/docs/link-to-lab.md
    ln -s /etc/hostname /work/docs-bad/escape
    printf 'synthetic-db-secret-0123456789\n' > /work/secrets/postgres_migrator_password
    printf 'synthetic-app-token\n' > /work/secrets/app_token
    printf 'correct horse battery staple\n' > /work/bundle.pw
    printf 'wrong password\n' > /work/wrong.pw
    printf '$(db_password migrator)\n' > /work/db.pw
"

CONNECT_LEGACY=(--pg-host "$LEGACY" --pg-dbname health_assistant --pg-user health_migrator --pg-password-file /work/db.pw)
CONNECT_NEW1=(--pg-host "$NEW1" --pg-dbname health --pg-user health_migrator --pg-password-file /work/db.pw)
CONNECT_NEW2=(--pg-host "$NEW2" --pg-dbname health --pg-user health_migrator --pg-password-file /work/db.pw)

# ---- Legacy: export, verify, load ---------------------------------------------------------

if [ "$HAVE_LEGACY" = 1 ]; then

    step "export-legacy"
    bundle export-legacy "${CONNECT_LEGACY[@]}" --documents /work/docs --secrets /work/secrets \
        --secret postgres_migrator_password app_token --output /work/legacy.bundle --password-file /work/bundle.pw \
        || fail "export-legacy"
    [ "$(in_tools stat -c %a /work/legacy.bundle)" = 600 ] || fail "bundle file is not mode 0600"
    in_tools sh -c '! ls /work/*.partial 2>/dev/null' || fail "partial file left behind"

    step "verify"
    bundle verify --bundle /work/legacy.bundle --password-file /work/bundle.pw > "$TMP/verify.txt" || fail "verify"
    grep -q "^files: 5 " "$TMP/verify.txt" || fail "verify summary: expected 5 files"
    grep -q "^secrets: 2$" "$TMP/verify.txt" || fail "verify summary: expected 2 secrets"
    grep -q "synthetic\|Synthetic" "$TMP/verify.txt" && fail "verify printed member contents"
    grep -Eq "^  profile\.muscle_mass_entries +0$" "$TMP/verify.txt" \
        || fail "legacy bundle must carry an empty profile.muscle_mass_entries member (001 layout)"

    step "load into $NEW1"
    bundle load --bundle /work/legacy.bundle --password-file /work/bundle.pw "${CONNECT_NEW1[@]}" \
        --files-out /work/out1/files --secrets-out /work/out1/secrets >/dev/null || fail "load"

    step "row counts equal the legacy source"
    # baseline table = legacy table
    MAPPED_TABLES="
    health.import_runs=health.import_runs health.source_files=health.source_files
    health.source_records=health.source_records health.observations=health.observations
    health.observation_sources=health.observation_sources health.quality_issues=health.quality_issues
    health.documents=health.documents intake.documents=intake.documents intake.proposals=intake.proposals
    intake.decisions=intake.decisions intake.review_cards=intake.review_cards intake.review_intents=intake.review_intents
    health.accepted_intakes=health.accepted_intakes health.medication_orders=health.medication_orders
    health.pharmacy_sales=health.pharmacy_sales health.pharmacy_items=health.pharmacy_items
    health.intake_laboratory_results=health.intake_laboratory_results health.document_deletions=health.document_deletions
    assay.mapping_versions=assay.mapping_versions assay.mapping_decisions=assay.mapping_decisions
    assay.mapping_revocations=assay.mapping_revocations assay.result_applications=assay.result_applications
    assay.application_revocations=assay.application_revocations
    profile.entries=wellbeing_profile.entries
    profile.activity_goal_entries=wellbeing_profile.activity_goal_entries
    wellbeing.activity_sources=wellbeing_stats.activity_sources wellbeing.activity_days=wellbeing_stats.activity_days
    wellbeing.activity_day_evidence=wellbeing_stats.activity_day_evidence wellbeing.activity_hours=wellbeing_stats.activity_hours
    wellbeing.activity_hour_evidence=wellbeing_stats.activity_hour_evidence wellbeing.activity_workouts=wellbeing_stats.activity_workouts
    wellbeing.activity_workout_evidence=wellbeing_stats.activity_workout_evidence wellbeing.workout_heart_rate=wellbeing_stats.workout_heart_rate
    wellbeing.activity_imports=wellbeing_stats.activity_imports wellbeing.activity_hour_imports=wellbeing_stats.activity_hour_imports
    wellbeing.workout_heart_rate_imports=wellbeing_stats.workout_heart_rate_imports
    ops.jobs=ops.jobs ops.job_events=ops.job_events"
    checked=0
    for pair in $MAPPED_TABLES; do
        target=${pair%%=*}; source=${pair#*=}
        want=$(query "$LEGACY" health_assistant "SELECT count(*) FROM $source")
        got=$(query "$NEW1" health "SELECT count(*) FROM $target")
        [ "$want" -gt 0 ] || fail "fixture has no rows in $source"
        [ "$want" = "$got" ] || fail "$target has $got rows, legacy $source has $want"
        checked=$((checked + 1))
    done
    # 39 carried tables minus profile.muscle_mass_entries (empty legacy table, removed by 003).
    [ "$checked" = 38 ] || fail "expected 38 carried tables, checked $checked"
    echo "   $checked tables match"

    step "spot checks"
    psql_in "$NEW1" health -A -t < "$ROOT/tests/bundle/load_checks.sql" | grep -q "load checks passed" || fail "load checks"

    step "files and secrets written 0600 (dirs 0700), contents intact"
    in_tools sh -euc '
        cd /work/out1
        [ "$(find files secrets -type f | wc -l)" = 7 ]
        [ -z "$(find files secrets -type f ! -perm 0600)" ]
        [ -z "$(find files secrets -type d ! -perm 0700)" ]
        cmp files/nested/deep/scan.bin /work/docs/nested/deep/scan.bin
        cmp files/link-to-lab.md /work/docs/clinical/lab-2024-01.md
        cmp files/.hidden-note /work/docs/.hidden-note
        cmp secrets/app_token /work/secrets/app_token
        cmp secrets/postgres_migrator_password /work/secrets/postgres_migrator_password
    ' || fail "written files"
    SOURCE_BUNDLE=/work/legacy.bundle
    EXPORT=(export-legacy "${CONNECT_LEGACY[@]}")
else
    step "seed $NEW1 from the synthetic baseline fixture (no legacy)"
    psql_in "$NEW1" health < "$ROOT/tests/bundle/baseline_fixture.sql" >/dev/null || fail "baseline fixture"
    SOURCE_BUNDLE=/work/backup.bundle
    EXPORT=(export "${CONNECT_NEW1[@]}")
fi

# ---- Round trip through a new-schema backup -----------------------------------------------

step "export (backup) from $NEW1 and load into $NEW2"
bundle export "${CONNECT_NEW1[@]}" --documents /work/docs --secrets /work/secrets \
    --secret app_token postgres_migrator_password --output /work/backup.bundle --password-file /work/bundle.pw >/dev/null || fail "export"
bundle verify --bundle /work/backup.bundle --password-file /work/bundle.pw > "$TMP/verify-backup.txt" || fail "verify backup"
grep -q "^files: 5 " "$TMP/verify-backup.txt" && grep -q "^secrets: 2$" "$TMP/verify-backup.txt" \
    || fail "backup summary: expected 5 files and 2 secrets"
bundle load --bundle /work/backup.bundle --password-file /work/bundle.pw "${CONNECT_NEW2[@]}" \
    --files-out /work/out2/files --secrets-out /work/out2/secrets >/dev/null || fail "load backup"

step "member names are opaque (no file paths or secret names in the zip directory)"
BUNDLES=/work/backup.bundle
[ "$HAVE_LEGACY" = 1 ] && BUNDLES="$BUNDLES /work/legacy.bundle"
for b in $BUNDLES; do
    in_tools python - "$b" <<'EOF' || fail "member names of $b reveal content"
import re, sys, zipfile
names = zipfile.ZipFile(sys.argv[1]).namelist()
pattern = re.compile(r"^(manifest\.json|tables/[a-z_]+\.[a-z_]+\.csv|files/[0-9]{6}|secrets/[0-9]{6})$")
bad = [n for n in names if not pattern.match(n)]
assert not bad, bad
assert sum(n.startswith("files/") for n in names) == 5
assert sum(n.startswith("secrets/") for n in names) == 2
EOF
done

step "round trip: every table identical in $NEW1 and $NEW2"
TABLES=$(in_tools python -c 'from health_assist.bundle.tables import LOAD_ORDER; print(" ".join(LOAD_ORDER))')
for table in $TABLES; do
    if ! table_exists "$NEW1" health "$table"; then
        table_exists "$NEW2" health "$table" && fail "$table exists in $NEW2 only"
        continue
    fi
    digest="SELECT count(*) || ':' || coalesce(md5(string_agg(t::text, E'\n' ORDER BY t::text)), '') FROM $table t"
    a=$(query "$NEW1" health "$digest"); b=$(query "$NEW2" health "$digest")
    [ "$a" = "$b" ] || fail "$table differs after round trip ($a vs $b)"
done
in_tools sh -euc '
    diff -r /work/docs /work/out2/files
    cmp /work/secrets/app_token /work/out2/secrets/app_token
    cmp /work/secrets/postgres_migrator_password /work/out2/secrets/postgres_migrator_password
    [ -z "$(find /work/out2 -type f ! -perm 0600)" ] && [ -z "$(find /work/out2 -type d ! -perm 0700)" ]
' || fail "files differ after round trip"
[ "$(query "$NEW2" health "SELECT nextval(pg_get_serial_sequence('health.observations', 'id')) = max(id) + 1 FROM health.observations")" = t ] \
    || fail "sequence not reset after round trip"

# ---- 001-layout bundles and migration 003 ------------------------------------------------

step "backup of a >=003 database omits profile.muscle_mass_entries"
grep -q "muscle_mass" "$TMP/verify-backup.txt" && fail "backup lists the removed muscle mass table"
table_exists "$NEW2" health profile.muscle_mass_entries && fail "$NEW2 still has the muscle mass table"

step "001-layout bundles into a >=003 database"
create_database "$NEW2" health_v001 001
psql_in "$NEW2" health_v001 < "$ROOT/tests/bundle/baseline_fixture.sql" >/dev/null || fail "baseline fixture (001)"
query "$NEW2" health_v001 "INSERT INTO profile.muscle_mass_entries (subject_key, measured_day, mass_kg, recorded_by)
    VALUES ('default', '2024-01-05', 35.2, 'local:test')" >/dev/null
CONNECT_V001=(--pg-host "$NEW2" --pg-dbname health_v001 --pg-user health_migrator --pg-password-file /work/db.pw)
CONNECT_TARGET=(--pg-host "$NEW2" --pg-dbname health_target --pg-user health_migrator --pg-password-file /work/db.pw)
bundle export "${CONNECT_V001[@]}" --output /work/v001-rows.bundle --password-file /work/bundle.pw >/dev/null 2>&1 \
    || fail "export from a 001 database"
bundle verify --bundle /work/v001-rows.bundle --password-file /work/bundle.pw | grep -Eq "^  profile\.muscle_mass_entries +1$" \
    || fail "001 export must carry the muscle mass member"
create_database "$NEW2" health_target
if bundle load --bundle /work/v001-rows.bundle --password-file /work/bundle.pw "${CONNECT_TARGET[@]}" \
        > "$TMP/load-003.out" 2>&1; then
    fail "a non-empty muscle mass member loaded into a >=003 database"
fi
grep -q "profile.muscle_mass_entries: the bundle carries 1 row(s), but the target schema removed this table" \
    "$TMP/load-003.out" || { cat "$TMP/load-003.out"; fail "unclear refusal message"; }
[ "$(query "$NEW2" health_target "SELECT count(*) FROM health.observations")" = 0 ] || fail "refused load wrote rows"
echo "   ok: non-empty profile.muscle_mass_entries refused"
query "$NEW2" health_v001 "DELETE FROM profile.muscle_mass_entries" >/dev/null
bundle export "${CONNECT_V001[@]}" --output /work/v001-empty.bundle --password-file /work/bundle.pw >/dev/null 2>&1 \
    || fail "export from a 001 database (empty muscle mass)"
bundle load --bundle /work/v001-empty.bundle --password-file /work/bundle.pw "${CONNECT_TARGET[@]}" \
    > "$TMP/load-003.out" 2>&1 || { cat "$TMP/load-003.out"; fail "empty muscle mass member must load"; }
grep -q "profile.muscle_mass_entries: empty, removed by 003_profile_without_muscle_mass; skipped" "$TMP/load-003.out" \
    || fail "skipped table not reported"
for table in health.observations health.documents profile.entries ops.jobs access.principals; do
    [ "$(query "$NEW2" health_v001 "SELECT count(*) FROM $table")" = "$(query "$NEW2" health_target "SELECT count(*) FROM $table")" ] \
        || fail "$table differs after loading a 001-layout bundle"
done
echo "   ok: empty profile.muscle_mass_entries skipped, data loaded"

# ---- Negative tests ----------------------------------------------------------------------

expect_failure() {  # expect_failure <description> <pattern> <command...>
    local description=$1 pattern=$2; shift 2
    if "$@" > "$TMP/neg.out" 2>&1; then fail "$description: command succeeded"; fi
    grep -qi -- "$pattern" "$TMP/neg.out" || { cat "$TMP/neg.out"; fail "$description: expected '$pattern'"; }
    echo "   ok: $description"
}

step "negative tests"
expect_failure "wrong password" "wrong password" \
    bundle verify --bundle "$SOURCE_BUNDLE" --password-file /work/wrong.pw

# (a) one byte flipped inside an encrypted member: the AES HMAC fails.
in_tools python - "$SOURCE_BUNDLE" <<'EOF'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as zf:
    info = zf.getinfo("tables/health.observations.csv")
data = bytearray(open(sys.argv[1], "rb").read())
name_len = int.from_bytes(data[info.header_offset + 26:info.header_offset + 28], "little")
extra_len = int.from_bytes(data[info.header_offset + 28:info.header_offset + 30], "little")
start = info.header_offset + 30 + name_len + extra_len
data[start + 40] ^= 0x01
open("/work/flipped.bundle", "wb").write(data)
EOF
expect_failure "byte flipped in encrypted member" "corrupt or tampered" \
    bundle verify --bundle /work/flipped.bundle --password-file /work/bundle.pw

# (b) zip rewritten with the right password and one changed byte in a member.
in_tools python - "$SOURCE_BUNDLE" <<'EOF'
import sys, pyzipper
src = pyzipper.AESZipFile(sys.argv[1])
src.setpassword(b"correct horse battery staple")
with pyzipper.AESZipFile("/work/rewritten.bundle", "w", compression=pyzipper.ZIP_DEFLATED,
                         encryption=pyzipper.WZ_AES) as dst:
    dst.setpassword(b"correct horse battery staple")
    for name in src.namelist():
        data = bytearray(src.read(name))
        if name == "tables/ops.jobs.csv":
            data[-3] ^= 0x01
        dst.writestr(name, bytes(data))
EOF
expect_failure "member changed under the same password" "does not match its manifest" \
    bundle verify --bundle /work/rewritten.bundle --password-file /work/bundle.pw
expect_failure "tampered bundle refused by load" "does not match its manifest" \
    bundle load --bundle /work/rewritten.bundle --password-file /work/bundle.pw "${CONNECT_NEW2[@]}" \
    --files-out /work/out3/files --secrets-out /work/out3/secrets

expect_failure "non-empty target" "not empty" \
    bundle load --bundle "$SOURCE_BUNDLE" --password-file /work/bundle.pw "${CONNECT_NEW1[@]}" \
    --files-out /work/out4/files --secrets-out /work/out4/secrets
in_tools sh -c '[ ! -e /work/out4 ]' || fail "refused load wrote files"

in_tools sh -c 'cp /work/bundle.pw /work/shared.pw && chmod 0640 /work/shared.pw'
expect_failure "group-readable password file" "group or others" \
    bundle verify --bundle "$SOURCE_BUNDLE" --password-file /work/shared.pw

expect_failure "symlink escaping the documents directory" "outside the documents directory" \
    bundle "${EXPORT[@]}" --documents /work/docs-bad --output /work/bad.bundle \
    --password-file /work/bundle.pw
in_tools sh -c '[ ! -e /work/bad.bundle ] && [ ! -e /work/bad.bundle.partial ]' || fail "failed export left a file"

expect_failure "existing output is not overwritten" "already exists" \
    bundle "${EXPORT[@]}" --output "$SOURCE_BUNDLE" --password-file /work/bundle.pw

echo "PASS"
