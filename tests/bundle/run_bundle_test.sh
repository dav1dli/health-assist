#!/usr/bin/env bash
# End-to-end test of the bundle tooling with synthetic data and throwaway containers.
#
#   round trip: baseline_fixture.sql -> export (backup) from new1 -> load into a second baseline DB (new2) -> compare
#   plus negative tests (wrong password, tampered members, non-empty target, unsafe
#   password file, escaping symlink, existing output) and an opaque-member-name check.
#   Baseline databases get every schema file (001...); a 001-only database checks how
#   001-layout bundles meet migration 003 (profile.muscle_mass_entries removed): an empty
#   member loads, a non-empty one is refused. A bundle as the retired legacy app wrote it
#   (source legacy-034, no health.subjects) still loads into a chosen subject.
#
# Usage (from the repository root): bash tests/bundle/run_bundle_test.sh
# Containers are named ha-bundle-test-* (HEALTH_TEST_CONTAINER_PREFIX overrides the prefix) and are
# removed on exit. Prints PASS or FAIL.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PREFIX=${HEALTH_TEST_CONTAINER_PREFIX:-ha-bundle-test}
NET=$PREFIX-net
NEW1=$PREFIX-new1
NEW2=$PREFIX-new2
TOOLS=$PREFIX-tools
PG_IMAGE=postgres:17-bookworm
PY_IMAGE=python:3.13-slim
TMP=$(mktemp -d)

cleanup() {
    docker rm -fv "$NEW1" "$NEW2" "$TOOLS" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    rm -rf "$TMP"
}
trap cleanup EXIT

fail() { echo "FAIL: $*"; exit 1; }
step() { echo "== $*"; }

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

CONNECT_NEW1=(--pg-host "$NEW1" --pg-dbname health --pg-user health_migrator --pg-password-file /work/db.pw)
CONNECT_NEW2=(--pg-host "$NEW2" --pg-dbname health --pg-user health_migrator --pg-password-file /work/db.pw)

step "seed $NEW1 from the synthetic baseline fixture"
psql_in "$NEW1" health < "$ROOT/tests/bundle/baseline_fixture.sql" >/dev/null || fail "baseline fixture"
SOURCE_BUNDLE=/work/backup.bundle

# ---- Round trip through a new-schema backup -----------------------------------------------

step "export (backup) from $NEW1 and load into $NEW2"
bundle export "${CONNECT_NEW1[@]}" --documents /work/docs --secrets /work/secrets \
    --secret app_token postgres_migrator_password --output /work/backup.bundle --password-file /work/bundle.pw >/dev/null || fail "export"
bundle verify --bundle /work/backup.bundle --password-file /work/bundle.pw > "$TMP/verify-backup.txt" || fail "verify backup"
grep -q "^files: 5 " "$TMP/verify-backup.txt" && grep -q "^secrets: 2$" "$TMP/verify-backup.txt" \
    || fail "backup summary: expected 5 files and 2 secrets"
grep -q "synthetic\|Synthetic" "$TMP/verify-backup.txt" && fail "verify printed member contents"
[ "$(in_tools stat -c %a /work/backup.bundle)" = 600 ] || fail "bundle file is not mode 0600"
in_tools sh -c '! ls /work/*.partial 2>/dev/null' || fail "partial file left behind"
bundle load --bundle /work/backup.bundle --password-file /work/bundle.pw "${CONNECT_NEW2[@]}" \
    --files-out /work/out2/files --secrets-out /work/out2/secrets >/dev/null || fail "load backup"

step "member names are opaque (no file paths or secret names in the zip directory)"
in_tools python - "$SOURCE_BUNDLE" <<'EOF' || fail "member names reveal content"
import re, sys, zipfile
names = zipfile.ZipFile(sys.argv[1]).namelist()
pattern = re.compile(r"^(manifest\.json|tables/[a-z_]+\.[a-z_]+\.csv|files/[0-9]{6}|secrets/[0-9]{6})$")
bad = [n for n in names if not pattern.match(n)]
assert not bad, bad
assert sum(n.startswith("files/") for n in names) == 5
assert sum(n.startswith("secrets/") for n in names) == 2
EOF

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

# ---- Bundles of the retired legacy app -----------------------------------------------------

step "a legacy bundle (source legacy-034, no subjects or access tables) loads into a chosen subject"
in_tools python - <<'EOF' || fail "could not write the legacy-form bundle"
import csv
from health_assist.bundle import archive
password = b"correct horse battery staple"
drop = ("health.subjects", "access.principals", "access.principal_events", "access.chat_links")
with archive.BundleReader("/work/v001-empty.bundle", password) as src, \
        archive.BundleWriter("/work/legacy.bundle", password, "legacy-034") as dst:
    dst.manifest["subjects"] = ["default"]
    for entry in src.manifest["tables"]:
        if entry["name"] in drop:
            continue
        with src.open_member(entry["member"]) as handle:
            data = b"".join(iter(lambda: handle.read(1 << 20), b""))
        # The legacy app had one subject: drop the fixture's rows of the second one (only these
        # tables have any; every other member is copied verbatim).
        rows = entry["rows"]
        if entry["name"] in ("health.source_files", "profile.entries"):
            lines, at = data.decode().splitlines(keepends=True), entry["columns"].index("subject_key")
            lines = lines[:1] + [line for line in lines[1:] if next(csv.reader([line]))[at] != "second"]
            rows, data = len(lines) - 1, "".join(lines).encode()
        dst.add_table(entry["name"], entry["columns"], rows, lambda write, data=data: write(data))
EOF
create_database "$NEW2" health_legacy
query "$NEW2" health_legacy "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')" >/dev/null
bundle load --bundle /work/legacy.bundle --password-file /work/bundle.pw --pg-host "$NEW2" --pg-dbname health_legacy \
    --pg-user health_migrator --pg-password-file /work/db.pw --target-subject alex > "$TMP/load-legacy.out" 2>&1 \
    || { cat "$TMP/load-legacy.out"; fail "a legacy bundle must load"; }
[ "$(query "$NEW2" health_legacy "SELECT count(*) > 0 AND bool_and(subject_key = 'alex') FROM health.observations")" = t ] \
    || fail "legacy rows were not mapped to the chosen subject"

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
    bundle export "${CONNECT_NEW1[@]}" --documents /work/docs-bad --output /work/bad.bundle \
    --password-file /work/bundle.pw
in_tools sh -c '[ ! -e /work/bad.bundle ] && [ ! -e /work/bad.bundle.partial ]' || fail "failed export left a file"

expect_failure "existing output is not overwritten" "already exists" \
    bundle export "${CONNECT_NEW1[@]}" --output "$SOURCE_BUNDLE" --password-file /work/bundle.pw

echo "PASS"
