#!/usr/bin/env bash
# Deployment test: the real image, Compose file, nginx front door, bootstrap and backup, with
# throwaway secrets and synthetic data only.
#
#   1. builds the image (containers/Dockerfile) as ha-deploy-test:latest;
#   2. project ha-deploy-test-<rand>: generated secrets in a temp dir; web and proxy start
#      while PostgreSQL is down and report "unavailable";
#   3. src/scripts/bootstrap.sh on the same project (keeps every secret, starts PostgreSQL,
#      migrates, starts the services): status ok;
#   4. front door: the main listener without Google answers 503 and never proxies; the
#      local-admin listener needs Basic Auth, ignores forged X-Health-* / X-Forwarded-* /
#      X-Auth-Request-* headers, and its CIDR allowlist denies other clients; the backend
#      is not published;
#   5. Google sign-in: the real oauth2-proxy (no session -> 401 for the API, sign-in redirect
#      to Google with PKCE, /oauth2/auth not reachable), then a test stub in its place to
#      sign in as chosen emails: role from access.principals, forged identity headers ignored;
#   6. agent API: no token -> 401, `agent smoke` passes; the worker runs a database_check job;
#   7. backups: encrypted bundles, retention keeps N, Admin > Operations shows the last one;
#   8. restore: bootstrap of a second project ha-deploy-test-<rand>-restore from the newest
#      backup: data, documents and the carried secrets (htpasswd, agent token, TLS) arrive,
#      fresh database passwords, agent smoke passes;
#   9. removes both projects with their containers, networks and volumes, and the image.
#
# Usage (from anywhere): bash tests/deploy/run_deploy_test.sh
# HEALTH_DEPLOY_KEEP_IMAGE=1 keeps the image (faster reruns). Never touches other projects,
# containers, volumes or networks. Prints PASS or FAIL.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
RAND=$(LC_ALL=C tr -dc 'a-z0-9' < /dev/urandom | head -c 6 || true)
P1=ha-deploy-test-$RAND
P2=ha-deploy-test-$RAND-restore
IMAGE=ha-deploy-test:latest
TMP=$(mktemp -d)
ADMIN_PASSWORD="synthetic admin password $RAND"
CURL=(curl -sk --max-time 20)

fail() {
    if [ -s "$TMP/tools.err" ]; then
        grep -v -E '^ *(Container|Network|Volume) ' "$TMP/tools.err" | tail -n 15 || true
    fi
    echo "FAIL: $*"
    exit 1
}
step() { echo "== $*"; }
ok() { echo "   ok: $*"; }

compose_in() {  # compose_in <project dir> [compose args...]
    local dir=$1; shift
    (cd "$ROOT" && docker compose --env-file "$dir/env" "$@")
}
c1() { compose_in "$TMP/p1" "$@"; }
c2() { compose_in "$TMP/p2" "$@"; }
# Compose progress and command errors go to $TMP/tools.err (printed when the test fails).
tools1() { c1 run --rm -T --no-deps tools "$@" 2>>"$TMP/tools.err"; }
tools2() { c2 run --rm -T --no-deps tools "$@" 2>>"$TMP/tools.err"; }

remove_project() {  # remove_project <project name> <project dir>
    if [ -f "$2/env" ]; then
        (cd "$ROOT" && docker compose --env-file "$2/env" -f containers/compose.yaml --profile google --profile tools --profile device-sync \
            down -v --remove-orphans --timeout 5 >/dev/null 2>&1) || true
    fi
    # Anything left with the project label (one-off run containers), then its volumes and networks.
    docker ps -aq --filter "label=com.docker.compose.project=$1" | xargs -r docker rm -fv >/dev/null 2>&1 || true
    docker volume ls -q --filter "label=com.docker.compose.project=$1" | xargs -r docker volume rm -f >/dev/null 2>&1 || true
    docker network ls -q --filter "label=com.docker.compose.project=$1" | xargs -r docker network rm >/dev/null 2>&1 || true
}

cleanup() {
    remove_project "$P1" "$TMP/p1"
    remove_project "$P2" "$TMP/p2"
    [ "${HEALTH_DEPLOY_KEEP_IMAGE:-0}" = 1 ] || docker image rm "$IMAGE" >/dev/null 2>&1 || true
    rm -rf "$TMP"
}
trap cleanup EXIT
trap 'echo "FAIL: command failed at line $LINENO: $BASH_COMMAND"' ERR

free_port() {
    python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])' 2>/dev/null \
        || echo $((20000 + RANDOM % 20000))
}

make_env() {  # make_env <dir> <project> <https port> <admin port>
    mkdir -p "$1/private"
    chmod 0700 "$1/private"
    sed -e "s|^COMPOSE_PROJECT_NAME=.*|COMPOSE_PROJECT_NAME=$2|" \
        -e "s|^HEALTH_PRIVATE_DIR=.*|HEALTH_PRIVATE_DIR=$1/private|" \
        -e "s|^HEALTH_UID=.*|HEALTH_UID=$(id -u)|" -e "s|^HEALTH_GID=.*|HEALTH_GID=$(id -g)|" \
        -e "s|^HEALTH_IMAGE=.*|HEALTH_IMAGE=$IMAGE|" \
        -e "s|^HEALTH_HTTPS_BIND=.*|HEALTH_HTTPS_BIND=127.0.0.1|" -e "s|^HEALTH_HTTPS_PORT=.*|HEALTH_HTTPS_PORT=$3|" \
        -e "s|^HEALTH_ADMIN_PORT=.*|HEALTH_ADMIN_PORT=$4|" \
        -e "s|^HEALTH_DEVICE_SYNC_PORT=.*|HEALTH_DEVICE_SYNC_PORT=$(free_port)|" \
        -e "s|^HEALTH_BACKUP_MIN_FREE_MB=.*|HEALTH_BACKUP_MIN_FREE_MB=1|" \
        -e "s|^HEALTH_WORKER_POLL_SECONDS=.*|HEALTH_WORKER_POLL_SECONDS=1|" \
        "$ROOT/.env.example" > "$1/env"
}

set_env() {  # set_env <dir> NAME VALUE
    local file=$1/env tmp
    tmp=$(mktemp)
    grep -v "^$2=" "$file" > "$tmp" || true
    printf '%s=%s\n' "$2" "$3" >> "$tmp"
    mv "$tmp" "$file"
}

expect() {  # expect <description> <expected> <actual>
    [ "$2" = "$3" ] || fail "$1: expected '$2', got '$3'"
    ok "$1"
}

expect_contains() {  # expect_contains <description> <needle> <haystack>
    case "$3" in *"$2"*) ok "$1" ;; *) fail "$1: '$2' not in: ${3:0:400}" ;; esac
}

json() {  # json <python expression on d> < body
    python3 -c "import json, sys; d = json.load(sys.stdin); print($1)"
}

checksum() { (cd "$1" && find . -type f | LC_ALL=C sort | xargs shasum -a 256); }

wait_for() {  # wait_for <description> <seconds> <command...>
    local description=$1 seconds=$2 i
    shift 2
    for i in $(seq 1 "$seconds"); do
        if "$@" >/dev/null 2>&1; then return 0; fi
        sleep 1
    done
    fail "timed out waiting for $description"
}

command -v python3 >/dev/null || fail "python3 is needed on the host (JSON checks)"

# ---- 1. Image -----------------------------------------------------------------------------------
step "image $IMAGE"
docker build -q -t "$IMAGE" -f "$ROOT/containers/Dockerfile" "$ROOT" >/dev/null || fail "image build"

HTTPS1=$(free_port); ADMIN1=$(free_port); HTTPS2=$(free_port); ADMIN2=$(free_port)
make_env "$TMP/p1" "$P1" "$HTTPS1" "$ADMIN1"
make_env "$TMP/p2" "$P2" "$HTTPS2" "$ADMIN2"
MAIN=https://localhost:$HTTPS1
ADMIN=https://localhost:$ADMIN1
S1=$TMP/p1/private/secrets
printf '%s\n' "$ADMIN_PASSWORD" > "$TMP/admin.pw"
chmod 0600 "$TMP/admin.pw"

# ---- 2. Web without database --------------------------------------------------------------------
step "$P1: secrets, then web and proxy with PostgreSQL down"
mkdir -p "$TMP/p1/private/secrets" "$TMP/p1/private/documents" "$TMP/p1/private/backups"
chmod 0700 "$TMP/p1/private"/*
printf '%s\n' "$ADMIN_PASSWORD" | tools1 secrets init --admin-password-stdin --hosts localhost,127.0.0.1 >/dev/null \
    || fail "secrets init"
[ -z "$(find "$S1" -type f ! -perm 0600)" ] || fail "a secret file is not 0600"
c1 up -d --wait web proxy >/dev/null 2>&1 || { c1 logs web proxy | tail -20; fail "web/proxy did not start"; }
[ -z "$(c1 ps -q postgres)" ] || fail "postgres was started as a dependency of web"
body=$("${CURL[@]}" -u "admin:$ADMIN_PASSWORD" "$ADMIN/api/status")
expect "status while the database is down" unavailable "$(echo "$body" | json 'd["database"]')"
expect "healthz while the database is down" 200 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' -u "admin:$ADMIN_PASSWORD" "$ADMIN/api/healthz")"
expect_contains "the app shell is served" '<div id="root">' "$("${CURL[@]}" -u "admin:$ADMIN_PASSWORD" "$ADMIN/")"
expect "data routes answer 503" 503 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' -u "admin:$ADMIN_PASSWORD" "$ADMIN/api/subjects")"

# ---- 3. Bootstrap ---------------------------------------------------------------------------------
step "$P1: bootstrap (existing secrets are kept)"
before=$(checksum "$S1")
bash "$ROOT/src/scripts/bootstrap.sh" --env-file "$TMP/p1/env" --no-build --grant admin@example.com:admin \
    < /dev/null > "$TMP/bootstrap1.log" 2>&1 || { tail -40 "$TMP/bootstrap1.log"; fail "bootstrap"; }
expect "secrets unchanged by bootstrap" "$before" "$(checksum "$S1")"
body=$("${CURL[@]}" -u "admin:$ADMIN_PASSWORD" "$ADMIN/api/status")
expect "status after migrate" ok "$(echo "$body" | json 'd["database"]')"
expect "schema version" "$(basename "$(ls "$ROOT"/src/db/schema/[0-9]*.sql | tail -n 1)" .sql)" \
    "$(echo "$body" | json 'd["schema_version"]')"
tools1 db status > "$TMP/db-status.txt" || fail "db status"
expect_contains "db status" "pending: none" "$(cat "$TMP/db-status.txt")"
tools1 db check > /dev/null || fail "db check"
ok "db check"
bash "$ROOT/src/scripts/bootstrap.sh" --env-file "$TMP/p1/env" --no-build < /dev/null > "$TMP/bootstrap1b.log" 2>&1 \
    || { tail -30 "$TMP/bootstrap1b.log"; fail "second bootstrap run"; }
expect "second bootstrap run changes no secret" "$before" "$(checksum "$S1")"

# ---- 4. Front door ---------------------------------------------------------------------------------
step "front door: listeners and identity headers"
code=$("${CURL[@]}" -o "$TMP/main.txt" -w '%{http_code}' "$MAIN/api/me")
expect "main listener without Google sign-in" 503 "$code"
expect_contains "main listener says why" "Google sign-in is not enabled" "$(cat "$TMP/main.txt")"
code=$("${CURL[@]}" -o /dev/null -w '%{http_code}' -H 'X-Health-Auth-Method: local' -H 'X-Health-Subject: admin' \
    -H "X-Health-Proxy-Token: $(cat "$S1/health_local_proxy_token")" "$MAIN/api/me")
expect "main listener ignores forged identity (no proxying)" 503 "$code"
expect "local admin without Basic Auth" 401 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' "$ADMIN/api/me")"
expect "local admin with a wrong password" 401 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' -u admin:wrong-password "$ADMIN/api/me")"
expect "local admin forged headers without Basic Auth" 401 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' \
    -H 'X-Health-Auth-Method: local' -H 'X-Health-Subject: admin' \
    -H "X-Health-Proxy-Token: $(cat "$S1/health_local_proxy_token")" "$ADMIN/api/me")"
body=$("${CURL[@]}" -u "admin:$ADMIN_PASSWORD" -H 'X-Health-Auth-Method: google' -H 'X-Health-Subject: evil@example.com' \
    -H 'X-Health-Subject: other@example.com' -H "X-Health-Proxy-Token: $(cat "$S1/health_proxy_token")" \
    -H 'X-Forwarded-Email: evil@example.com' -H 'X-Auth-Request-Email: evil@example.com' "$ADMIN/api/me")
expect "forged headers on the local listener are replaced" "local:admin:admin" \
    "$(echo "$body" | json 'd["auth_method"] + ":" + d["identity"] + ":" + str(d["role"])')"
c1 port web 8600 > /dev/null 2>&1 && fail "the web backend is published"
ok "web backend not published"
c1 port agent-api 8000 > /dev/null 2>&1 && fail "the agent API is published"
ok "agent API not published"
c1 port intake 8001 > /dev/null 2>&1 && fail "the intake service is published"
ok "intake service not published"
head -c 2097152 /dev/zero | { printf '%%PDF-1.4\n'; cat; } > "$TMP/upload.pdf"
expect "a 2 MiB intake upload passes the proxy" 201 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' \
    -u "admin:$ADMIN_PASSWORD" -H 'Content-Type: application/octet-stream' --data-binary "@$TMP/upload.pdf" \
    "$ADMIN/api/intake/uploads?filename=synthetic.pdf")"
expect "other paths keep the 1 MiB proxy limit" 413 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' \
    -u "admin:$ADMIN_PASSWORD" -H 'Content-Type: application/json' --data-binary "@$TMP/upload.pdf" \
    "$ADMIN/api/profile/entries")"

set_env "$TMP/p1" HEALTH_ADMIN_ALLOW_CIDRS 192.0.2.1/32
c1 up -d --wait proxy >/dev/null 2>&1 || fail "proxy with a narrow allowlist"
expect "local admin from a client outside the allowlist" 403 \
    "$("${CURL[@]}" -o /dev/null -w '%{http_code}' -u "admin:$ADMIN_PASSWORD" "$ADMIN/api/me")"
set_env "$TMP/p1" HEALTH_ADMIN_ALLOW_CIDRS 127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
c1 up -d --wait proxy >/dev/null 2>&1 || fail "proxy with the default allowlist"

# ---- 5. Google sign-in ----------------------------------------------------------------------------
step "Google sign-in: real oauth2-proxy"
tools1 subjects create alex --name 'Alex (synthetic)' --timezone Europe/Berlin > /dev/null || fail "subjects create"
tools1 access grant reader@example.com --role reader --subject alex > /dev/null || fail "access grant"
tools1 profile set-height 172.5 --subject alex > /dev/null || fail "profile set-height"
( umask 077
  printf 'synthetic-client-secret\n' > "$S1/oauth2_client_secret"
  printf 'admin@example.com\nreader@example.com\n' > "$S1/oauth2_allowed_emails" )
set_env "$TMP/p1" HEALTH_GOOGLE_SIGNIN on
set_env "$TMP/p1" COMPOSE_PROFILES google
set_env "$TMP/p1" HEALTH_GOOGLE_CLIENT_ID synthetic-client.apps.googleusercontent.com
c1 up -d --wait proxy oauth2-proxy >/dev/null 2>&1 || { c1 logs proxy oauth2-proxy | tail -20; fail "google profile"; }
body=$("${CURL[@]}" -w ' %{http_code}' "$MAIN/api/me")
expect "API without a session" '{"error":"sign_in_required","message":"Sign-in is required."} 401' "$body"
expect "page without a session redirects to sign-in" "302 $MAIN/oauth2/start?rd=/labs" \
    "$("${CURL[@]}" -o /dev/null -w '%{http_code} %{redirect_url}' "$MAIN/labs")"
location=$("${CURL[@]}" -o /dev/null -w '%{redirect_url}' "$MAIN/oauth2/start?rd=/")
expect_contains "sign-in goes to Google" "https://accounts.google.com/o/oauth2/auth?" "$location"
expect_contains "PKCE S256" "code_challenge_method=S256" "$location"
expect_contains "redirect URL" "redirect_uri=https%3A%2F%2Flocalhost%3A$HTTPS1%2Foauth2%2Fcallback" "$location"
expect "/oauth2/auth is internal" 404 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' "$MAIN/oauth2/auth")"
expect "forged identity without a session" 401 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' \
    -H 'X-Health-Auth-Method: google' -H 'X-Health-Subject: admin@example.com' \
    -H "X-Health-Proxy-Token: $(cat "$S1/health_proxy_token")" -H 'X-Auth-Request-Email: admin@example.com' "$MAIN/api/me")"

step "Google sign-in: signed-in identities (stub in place of oauth2-proxy)"
cat > "$TMP/stub.yaml" <<EOF
services:
  oauth2-proxy:
    image: $IMAGE
    entrypoint: ["python", "/stub/stub_oauth2.py"]
    volumes: ["$ROOT/tests/deploy/stub_oauth2.py:/stub/stub_oauth2.py:ro"]
EOF
c1 -f containers/compose.yaml -f "$TMP/stub.yaml" up -d --wait oauth2-proxy >/dev/null 2>&1 \
    || { c1 logs oauth2-proxy | tail; fail "stub"; }
me() { "${CURL[@]}" -b "stub_email=$1" "${@:2}" "$MAIN/api/me"; }
wait_for "stub sign-in" 20 sh -c "curl -sk -b stub_email=reader@example.com $MAIN/api/me | grep -q reader@example.com"
expect "reader signs in" "google:reader@example.com:reader:alex" \
    "$(me reader@example.com | json 'd["auth_method"] + ":" + d["identity"] + ":" + str(d["role"]) + ":" + str(d["subject"])')"
expect "admin signs in" "google:admin@example.com:admin" \
    "$(me admin@example.com | json 'd["auth_method"] + ":" + d["identity"] + ":" + str(d["role"])')"
expect "unknown account has no role" "None" "$(me stranger@example.com | json 'str(d["role"])')"
body=$(me reader@example.com -H 'X-Health-Auth-Method: local' -H 'X-Health-Subject: admin' \
    -H 'X-Health-Subject: admin@example.com' -H "X-Health-Proxy-Token: $(cat "$S1/health_local_proxy_token")" \
    -H 'X-Forwarded-Email: admin@example.com' -H 'X-Auth-Request-Email: admin@example.com' -H 'Authorization: Basic YWRtaW46eA==')
expect "forged headers on the main listener are replaced" "google:reader@example.com:reader" \
    "$(echo "$body" | json 'd["auth_method"] + ":" + d["identity"] + ":" + str(d["role"])')"
expect "reader cannot use admin routes" 403 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' -b stub_email=reader@example.com \
    "$MAIN/api/admin/system-status")"
expect "reader sees the profile" "172.5" "$("${CURL[@]}" -b stub_email=reader@example.com "$MAIN/api/profile" \
    | json 'str(d["height"]["height_cm"])' 2>/dev/null || echo unreadable)"
c1 stop oauth2-proxy >/dev/null 2>&1
code=$("${CURL[@]}" -o /dev/null -w '%{http_code}' -b stub_email=admin@example.com "$MAIN/api/me")
[ "$code" -ge 500 ] || fail "with oauth2-proxy down the main listener answered $code (must fail closed)"
ok "oauth2-proxy down: main listener fails closed ($code)"
set_env "$TMP/p1" HEALTH_GOOGLE_SIGNIN off
set_env "$TMP/p1" COMPOSE_PROFILES ""
c1 up -d --wait proxy >/dev/null 2>&1 || fail "proxy back without Google"

# ---- 5b. Device sync (PulsHealth uploads) -------------------------------------------------------------
step "device sync: pairing, listener and ingest"
SYNC1=$(free_port)
DEVICE=https://localhost:$SYNC1
set_env "$TMP/p1" HEALTH_DEVICE_SYNC on
set_env "$TMP/p1" HEALTH_DEVICE_SYNC_PORT "$SYNC1"
set_env "$TMP/p1" COMPOSE_PROFILES device-sync
c1 up -d --wait proxy device-ingest >/dev/null 2>&1 || { c1 logs proxy device-ingest | tail -20; fail "device-sync profile"; }
c1 port device-ingest 8450 > /dev/null 2>&1 && fail "the device ingest service is published"
ok "device ingest service not published"
expect "device listener healthz" '{"ok": true}' "$("${CURL[@]}" "$DEVICE/healthz")"
expect "device listener serves nothing else" 404 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' "$DEVICE/api/me")"
expect "pairing needs the settings first" 409 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' -u "admin:$ADMIN_PASSWORD" \
    -H 'Content-Type: application/json' -d '{"subject_key": "alex", "label": "Phone"}' "$ADMIN/api/admin/device-sync/connections")"
"${CURL[@]}" -o /dev/null -u "admin:$ADMIN_PASSWORD" -X PUT -H 'Content-Type: application/json' \
    -d "{\"public_url\": \"$DEVICE\", \"tier\": \"free\"}" "$ADMIN/api/admin/device-sync/settings"
"${CURL[@]}" -u "admin:$ADMIN_PASSWORD" -H 'Content-Type: application/json' -d '{"subject_key": "alex", "label": "Phone"}' \
    "$ADMIN/api/admin/device-sync/connections" > "$TMP/pairing.json"
( umask 077; json 'd["token"]' < "$TMP/pairing.json" > "$TMP/device.token" )
DEVICE_USER=$(json 'd["user_id"]' < "$TMP/pairing.json")
expect_contains "pairing code" "puls://pair?url=https%3A%2F%2Flocalhost%3A$SYNC1&token=" "$(json 'd["pairing_code"]' < "$TMP/pairing.json")"
rm -f "$TMP/pairing.json"
DAUTH=(-H "Authorization: Bearer $(cat "$TMP/device.token")" -H "X-User-ID: $DEVICE_USER" -H 'X-Puls-Protocol: 1')
expect "capabilities without a token" 401 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' "$DEVICE/v1/capabilities")"
expect "capabilities with the token" "[1]" "$("${CURL[@]}" "${DAUTH[@]}" "$DEVICE/v1/capabilities" | json 'd["protocolVersions"]')"
python3 - "$TMP/batch.gz" <<'PY'
import gzip, json, sys, uuid
head = {"schemaVersion": 1, "batchID": str(uuid.uuid4()), "deviceID": "synthetic", "type": "samples",
        "reason": "incremental", "exportedAt": 1.7e9, "sampleCount": 1}
sample = {"kind": "quantity", "uuid": str(uuid.uuid4()), "type": "HKQuantityTypeIdentifierStepCount",
          "start": 1.7e9, "end": 1.7e9 + 60, "value": 42, "unit": "count"}
open(sys.argv[1], "wb").write(gzip.compress((json.dumps(head) + "\n" + json.dumps(sample) + "\n").encode()))
PY
for attempt in first replay; do
    expect "batch upload ($attempt)" 200 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' "${DAUTH[@]}" \
        -H 'Content-Encoding: gzip' -H 'Content-Type: application/x-ndjson' --data-binary "@$TMP/batch.gz" "$DEVICE/v1/batches")"
done
expect "batch from another user id" 403 "$("${CURL[@]}" -o /dev/null -w '%{http_code}' \
    -H "Authorization: Bearer $(cat "$TMP/device.token")" -H "X-User-ID: $(python3 -c 'import uuid; print(uuid.uuid4())')" \
    -H 'Content-Encoding: gzip' --data-binary "@$TMP/batch.gz" "$DEVICE/v1/batches")"
expect "one batch stored, one sample" "1:1" "$("${CURL[@]}" -u "admin:$ADMIN_PASSWORD" "$ADMIN/api/admin/device-sync" \
    | json 'str(d["connections"][0]["batches"]) + ":" + str(d["connections"][0]["samples"])')"
rm -f "$TMP/device.token"
set_env "$TMP/p1" HEALTH_DEVICE_SYNC off
set_env "$TMP/p1" COMPOSE_PROFILES ""
c1 stop device-ingest >/dev/null 2>&1
c1 up -d --wait proxy >/dev/null 2>&1 || fail "proxy back without device sync"
"${CURL[@]}" -o /dev/null "$DEVICE/healthz" && fail "device listener still answers when off"
ok "device listener off"

# ---- 6. Agent API and worker ----------------------------------------------------------------------
step "agent API and worker"
code=$(c1 run --rm -T --no-deps --entrypoint python tools -c '
import urllib.error, urllib.request
request = urllib.request.Request("http://agent-api:8000/v1/ready", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "Host": "agent-api:8000"})
try:
    print(urllib.request.urlopen(request, timeout=10).status)
except urllib.error.HTTPError as error:
    print(error.code)' 2>/dev/null)
expect "agent API without a token" 401 "$code"
tools1 agent smoke > "$TMP/smoke.txt" || { tail -20 "$TMP/smoke.txt"; fail "agent smoke"; }
codes=$(c1 run --rm -T --no-deps --entrypoint python tools -c '
import urllib.error, urllib.request
token = open("/secrets/medical_intake_token").read().strip()
for headers in ({}, {"Authorization": "Bearer " + token}):
    request = urllib.request.Request("http://intake:8001/v1/pending", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json", "Host": "intake:8001", **headers})
    try:
        print(urllib.request.urlopen(request, timeout=10).status, end=" ")
    except urllib.error.HTTPError as error:
        print(error.code, end=" ")' 2>/dev/null)
expect "intake service: 401 without, 200 with its token" "401 200 " "$codes"
expect_contains "agent smoke" '"status": "passed"' "$(tail -n 1 "$TMP/smoke.txt")"
job=$(tools1 jobs request database_check --reason 'deployment test' | awk 'NR == 2 { print $1 }')
[ -n "$job" ] || fail "jobs request"
wait_for "the worker to run job $job" 60 sh -c "cd '$ROOT' && docker compose --env-file '$TMP/p1/env' run --rm -T --no-deps tools jobs show $job 2>/dev/null | grep -q succeeded"
ok "worker ran database_check"

# ---- 7. Backups ------------------------------------------------------------------------------------
step "backups"
mkdir -p "$TMP/p1/private/documents/lab"
printf '# Synthetic report %s\n' "$RAND" > "$TMP/p1/private/documents/lab/synthetic-report.md"
for i in 1 2 3; do
    tools1 backup create --keep 2 > "$TMP/backup-$i.txt" || { cat "$TMP/backup-$i.txt"; fail "backup $i"; }
    sleep 1
done
# Carried secrets: TLS pair, htpasswd, agent token and the three Google sign-in files.
expect_contains "backup carries the document and secrets" "1 files, 8 secrets" "$(cat "$TMP/backup-3.txt")"
expect "retention keeps 2" 2 "$(ls "$TMP/p1/private/backups" | grep -c '^health-assist-backup-.*\.bundle$')"
NEWEST=$(ls "$TMP/p1/private/backups"/health-assist-backup-*.bundle | tail -n 1)
expect_contains "newest backup is the last one written" "$(basename "$NEWEST")" "$(cat "$TMP/backup-3.txt")"
if grep -q "Synthetic report $RAND" "$NEWEST" || grep -q "reader@example.com" "$NEWEST"; then
    fail "plaintext found in the backup"
fi
ok "no plaintext in the backup"
expect "backup file mode" 600 "$(stat -f %Lp "$NEWEST" 2>/dev/null || stat -c %a "$NEWEST")"
body=$("${CURL[@]}" -u "admin:$ADMIN_PASSWORD" "$ADMIN/api/admin/system-status")
expect "Operations shows the last backup" "ok:$(basename "$NEWEST")" "$(echo "$body" | json 'd["backup"]["status"] + ":" + d["backup"]["file_name"]')"
expect "backup hash" "$(shasum -a 256 "$NEWEST" | cut -c1-64)" "$(echo "$body" | json 'd["backup"]["sha256"]')"
expect_contains "backup list" "$(basename "$NEWEST")" "$(tools1 backup list)"

# ---- 8. Restore into a fresh project ----------------------------------------------------------------
step "$P2: bootstrap from the newest backup"
bash "$ROOT/src/scripts/bootstrap.sh" --env-file "$TMP/p2/env" --no-build --bundle "$NEWEST" \
    --password-file "$S1/backup_password" < /dev/null > "$TMP/bootstrap2.log" 2>&1 \
    || { tail -40 "$TMP/bootstrap2.log"; fail "bootstrap from a bundle"; }
S2=$TMP/p2/private/secrets
ADMIN_R=https://localhost:$ADMIN2
body=$("${CURL[@]}" -u "admin:$ADMIN_PASSWORD" "$ADMIN_R/api/status")
expect "restored host status (local admin password from the bundle)" ok "$(echo "$body" | json 'd["database"]')"
for name in local_admin.htpasswd medical_api_token medical_intake_token tls.crt tls.key backup_password; do
    cmp -s "$S1/$name" "$S2/$name" || fail "$name was not carried over"
done
ok "htpasswd, agent and intake tokens, TLS pair and backup password carried over"
cmp -s "$S1/postgres_migrator_password" "$S2/postgres_migrator_password" && fail "database password reused"
ok "fresh database passwords"
[ ! -e "$S2"/from-bundle-* ] || fail "bundle secrets left staged"
cmp -s "$TMP/p1/private/documents/lab/synthetic-report.md" "$TMP/p2/private/documents/lab/synthetic-report.md" \
    || fail "document not restored"
ok "documents restored"
expect_contains "subjects restored" "alex" "$(tools2 subjects list)"
expect_contains "principals restored" "reader@example.com" "$(tools2 access list)"
expect_contains "profile restored" "172.5" "$(tools2 profile show --subject alex)"
expect "device sync connection and batch restored" "1:1" "$("${CURL[@]}" -u "admin:$ADMIN_PASSWORD" "$ADMIN_R/api/admin/device-sync" \
    | json 'str(len(d["connections"])) + ":" + str(d["connections"][0]["batches"])')"
tools2 agent smoke > "$TMP/smoke2.txt" || { tail -20 "$TMP/smoke2.txt"; fail "agent smoke after restore"; }
ok "agent smoke after restore"
grep -q "already holds data" "$TMP/bootstrap2.log" && fail "restore skipped the load"
bash "$ROOT/src/scripts/bootstrap.sh" --env-file "$TMP/p2/env" --no-build --bundle "$NEWEST" \
    --password-file "$S1/backup_password" < /dev/null > "$TMP/bootstrap2b.log" 2>&1 \
    || { tail -30 "$TMP/bootstrap2b.log"; fail "second bootstrap with a bundle"; }
expect_contains "second run does not load again" "already holds data" "$(cat "$TMP/bootstrap2b.log")"

step "tear down"
cleanup
trap - EXIT
for project in "$P1" "$P2"; do
    [ -z "$(docker ps -aq --filter "label=com.docker.compose.project=$project")" ] || fail "containers of $project left"
    [ -z "$(docker volume ls -q --filter "label=com.docker.compose.project=$project")" ] || fail "volumes of $project left"
done
echo "PASS"
