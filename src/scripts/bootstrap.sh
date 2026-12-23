#!/usr/bin/env bash
# Bootstrap a Health Assist host with Docker Compose (docs/deployment-local.md).
#
# From a fresh checkout to running services, idempotent (safe to run again):
#   1. creates .env from .env.example if missing (with this user's uid/gid) and the private
#      directories (private/secrets, documents, backups; mode 0700);
#   2. builds the image;
#   3. generates the missing database passwords, starts PostgreSQL, re-applies
#      src/db/roles.sql and runs the migrations;
#   4. with --bundle: loads it into the (empty) database, writes its documents and secrets,
#      and rebuilds the derived wellbeing stats of every subject; a database that already
#      holds data is left alone;
#   5. creates the remaining secrets: those carried by the bundle are used when present
#      (TLS, local-admin htpasswd, agent token, Google sign-in files), the rest is generated
#      (self-signed TLS for HEALTH_PUBLIC_HOST/HEALTH_ADMIN_HOST, local admin password from
#      --admin-password-file or a prompt); the bundle password becomes the backup password
#      when none exists. Existing secret files are never overwritten;
#   6. optionally grants Google accounts (--grant), then starts web, agent-api, intake, worker,
#      proxy (and oauth2-proxy when COMPOSE_PROFILES has google) and prints next steps.
#
# Usage (from the repository root):
#   bash src/scripts/bootstrap.sh [--bundle FILE --password-file FILE] [--admin-user NAME]
#        [--admin-password-file FILE] [--grant EMAIL:ROLE[:SUBJECT]]... [--env-file FILE]
#        [--no-build] [--no-start]
# Needs Docker with Compose v2 (Linux or Docker Desktop on a Mac). Nothing here prints a
# secret value.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
ENV_FILE=$ROOT/.env
BUNDLE=
BUNDLE_PASSWORD=
ADMIN_USER=admin
ADMIN_PASSWORD_FILE=
GRANTS=()
BUILD=1
START=1

die() { echo "bootstrap: error: $*" >&2; exit 1; }
step() { echo; echo "== $*"; }
usage() { sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed -e 's/^# \{0,1\}//' -e '$d'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --bundle) BUNDLE=${2:?--bundle needs a file}; shift 2 ;;
        --password-file) BUNDLE_PASSWORD=${2:?--password-file needs a file}; shift 2 ;;
        --admin-user) ADMIN_USER=${2:?--admin-user needs a name}; shift 2 ;;
        --admin-password-file) ADMIN_PASSWORD_FILE=${2:?--admin-password-file needs a file}; shift 2 ;;
        --grant) GRANTS+=("${2:?--grant needs EMAIL:ROLE[:SUBJECT]}"); shift 2 ;;
        --env-file) ENV_FILE=${2:?--env-file needs a file}; shift 2 ;;
        --no-build) BUILD=0; shift ;;
        --no-start) START=0; shift ;;
        -h|--help) usage 0 ;;
        *) echo "bootstrap: unknown option $1" >&2; usage 2 ;;
    esac
done

absolute() { (cd "$(dirname "$1")" && printf '%s/%s\n' "$(pwd)" "$(basename "$1")"); }
if [ -n "$BUNDLE" ]; then
    [ -f "$BUNDLE" ] || die "bundle $BUNDLE not found"
    [ -n "$BUNDLE_PASSWORD" ] || die "--bundle needs --password-file"
    [ -f "$BUNDLE_PASSWORD" ] || die "password file $BUNDLE_PASSWORD not found"
    BUNDLE=$(absolute "$BUNDLE")
    BUNDLE_PASSWORD=$(absolute "$BUNDLE_PASSWORD")
fi
[ -z "$ADMIN_PASSWORD_FILE" ] || [ -f "$ADMIN_PASSWORD_FILE" ] || die "admin password file $ADMIN_PASSWORD_FILE not found"

# ---- 0. Prerequisites and settings ----------------------------------------------------------
command -v docker >/dev/null || die "docker is not installed"
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 (docker compose) is required"
docker info >/dev/null 2>&1 || die "the Docker daemon is not reachable"

step "settings ($ENV_FILE)"
if [ ! -f "$ENV_FILE" ]; then
    umask 077
    sed -e "s/^HEALTH_UID=.*/HEALTH_UID=$(id -u)/" -e "s/^HEALTH_GID=.*/HEALTH_GID=$(id -g)/" \
        "$ROOT/.env.example" > "$ENV_FILE"
    umask 022
    echo "created $ENV_FILE from .env.example (HEALTH_UID=$(id -u), HEALTH_GID=$(id -g)); review it later"
else
    echo "using the existing $ENV_FILE (not changed)"
fi

setting() {  # setting NAME DEFAULT: the last NAME=value line of the env file
    local value
    value=$(sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1)
    value=${value%\"}; value=${value#\"}
    printf '%s' "${value:-$2}"
}
for name in HEALTH_UID HEALTH_GID; do
    [ -n "$(setting "$name" "")" ] || die "$name is not set in $ENV_FILE (use: id -u / id -g)"
done
[ "$(setting HEALTH_UID "")" = "$(id -u)" ] \
    || echo "note: HEALTH_UID in $ENV_FILE differs from your uid $(id -u); private/ must be readable by that uid"

PRIVATE=$(setting HEALTH_PRIVATE_DIR ../private)
case "$PRIVATE" in /*) ;; *) PRIVATE="$ROOT/containers/$PRIVATE" ;; esac
mkdir -p "$PRIVATE"
PRIVATE=$(cd "$PRIVATE" && pwd)
PUBLIC_HOST=$(setting HEALTH_PUBLIC_HOST localhost)
ADMIN_HOST=$(setting HEALTH_ADMIN_HOST localhost)
HTTPS_PORT=$(setting HEALTH_HTTPS_PORT 8443)
ADMIN_PORT=$(setting HEALTH_ADMIN_PORT 9443)
PROFILES=$(setting COMPOSE_PROFILES "")
GOOGLE=$(setting HEALTH_GOOGLE_SIGNIN off)

# COMPOSE_FILE (and the project name and profiles) come from the env file, so overlays such
# as containers/compose.db-admin.yaml apply here too.
COMPOSE_FILES=()
[ -n "$(setting COMPOSE_FILE "")" ] || COMPOSE_FILES=(-f "$ROOT/containers/compose.yaml")
compose() { (cd "$ROOT" && docker compose --env-file "$ENV_FILE" ${COMPOSE_FILES[@]+"${COMPOSE_FILES[@]}"} "$@"); }
tools() { compose run --rm -T --no-deps tools "$@"; }
psql_super() { compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U postgres -d health "$@"; }

for dir in "$PRIVATE" "$PRIVATE/secrets" "$PRIVATE/documents" "$PRIVATE/backups"; do
    mkdir -p "$dir"
    chmod 0700 "$dir"
done
echo "private directory: $PRIVATE"

# ---- 1. Image ---------------------------------------------------------------------------------
if [ "$BUILD" = 1 ]; then
    step "build the image"
    compose build web
fi

# ---- 2. Database ------------------------------------------------------------------------------
step "database passwords"
DB_SECRETS=postgres_superuser_password,postgres_migrator_password,postgres_agent_password,postgres_web_read_password,postgres_web_write_password,postgres_stats_writer_password,postgres_intake_agent_password,postgres_device_ingest_password
tools secrets init --only "$DB_SECRETS" >/dev/null || die "could not create the database passwords"
echo "ok"

step "PostgreSQL"
compose up -d --wait postgres
psql_super -f /opt/health-assist/roles.sql >/dev/null || die "roles.sql failed"
echo "logins applied (src/db/roles.sql)"

step "migrations"
tools db migrate

# ---- 3. Bundle ----------------------------------------------------------------------------------
STAGED=
if [ -n "$BUNDLE" ]; then
    step "bundle $(basename "$BUNDLE")"
    has_data=$(psql_super -A -t -c "SELECT EXISTS (SELECT 1 FROM health.source_files) OR EXISTS (SELECT 1 FROM health.observations)
        OR EXISTS (SELECT 1 FROM ops.jobs) OR EXISTS (SELECT 1 FROM access.principals) OR EXISTS (SELECT 1 FROM profile.entries)
        OR EXISTS (SELECT 1 FROM wellbeing.activity_days) OR EXISTS (SELECT 1 FROM intake.documents)")
    if [ "$has_data" = t ]; then
        echo "the database already holds data: the bundle is not loaded again"
    else
        STAGED=from-bundle-$(date -u +%Y%m%dT%H%M%SZ)
        compose run --rm -T --no-deps -v "$BUNDLE:/input/bundle:ro" -v "$BUNDLE_PASSWORD:/input/password:ro" tools \
            bundle load --bundle /input/bundle --password-file /input/password \
            --files-out /documents --secrets-out "/secrets/$STAGED"
        step "rebuild derived wellbeing stats (every subject; can take minutes for years of data)"
        for subject in $(tools subjects list | awk 'NR > 1 { print $1 }'); do
            echo "-- subject $subject"
            tools stats refresh --subject "$subject"
        done
    fi
    if [ ! -e "$PRIVATE/secrets/backup_password" ]; then
        cp "$BUNDLE_PASSWORD" "$PRIVATE/secrets/backup_password"
        chmod 0600 "$PRIVATE/secrets/backup_password"
        echo "the bundle password is also the backup password (private/secrets/backup_password)"
    fi
fi

# ---- 4. Remaining secrets ---------------------------------------------------------------------
step "secrets"
INIT=(secrets init --admin-user "$ADMIN_USER" --hosts "$PUBLIC_HOST,$ADMIN_HOST,localhost,127.0.0.1")
[ -z "$STAGED" ] || [ ! -d "$PRIVATE/secrets/$STAGED" ] || INIT+=(--adopt-from "/secrets/$STAGED")
needs_admin_password=0
if [ ! -e "$PRIVATE/secrets/local_admin.htpasswd" ]; then
    needs_admin_password=1
    if [ -n "$STAGED" ] && { [ -f "$PRIVATE/secrets/$STAGED/local_admin.htpasswd" ] \
            || [ -f "$PRIVATE/secrets/$STAGED/reviewer-ui.htpasswd" ]; }; then
        needs_admin_password=0
    fi
fi
if [ "$needs_admin_password" = 1 ]; then
    if [ -n "$ADMIN_PASSWORD_FILE" ]; then
        head -n 1 "$ADMIN_PASSWORD_FILE" | tools "${INIT[@]}" --admin-password-stdin
    elif [ -t 0 ]; then
        echo "Choose the password of the local admin '$ADMIN_USER' (at least 12 characters, not echoed)."
        read -r -s -p "Password: " first; echo
        read -r -s -p "Again:    " second; echo
        [ "$first" = "$second" ] || die "the passwords differ"
        printf '%s\n' "$first" | tools "${INIT[@]}" --admin-password-stdin
        unset first second
    else
        die "local_admin.htpasswd is missing: pass --admin-password-file FILE (or run in a terminal to be asked)"
    fi
else
    tools "${INIT[@]}"
fi
if [ -n "$STAGED" ] && [ -d "$PRIVATE/secrets/$STAGED" ]; then
    rm -rf "${PRIVATE:?}/secrets/$STAGED"   # the needed ones were adopted; never keep loose copies
fi

# ---- 5. Access and services ---------------------------------------------------------------------
if [ "${#GRANTS[@]}" -gt 0 ]; then
    step "Google accounts"
    for grant in "${GRANTS[@]}"; do
        IFS=: read -r email role subject <<< "$grant"
        [ -n "$email" ] && [ -n "$role" ] || die "--grant needs EMAIL:ROLE[:SUBJECT], got $grant"
        if [ -n "$subject" ]; then
            tools access grant "$email" --role "$role" --subject "$subject"
        else
            tools access grant "$email" --role "$role"
        fi
    done
fi

if [ "$START" = 1 ]; then
    step "start services"
    SERVICES=(postgres web agent-api intake worker proxy)
    case ",$PROFILES," in *,google,*) SERVICES+=(oauth2-proxy) ;; esac
    compose up -d --wait "${SERVICES[@]}"
    compose ps
fi

# ---- 6. Next steps ----------------------------------------------------------------------------
cat <<EOF

Bootstrap complete.

  Local admin:  https://$ADMIN_HOST:$ADMIN_PORT/   (user '$ADMIN_USER'; Basic Auth; self-signed
                certificate unless you replaced private/secrets/tls.crt and tls.key)
  Main (Google): https://$PUBLIC_HOST:$HTTPS_PORT/   (HEALTH_GOOGLE_SIGNIN=$GOOGLE)

Next steps (docs/deployment-local.md):
  - Copy private/secrets/backup_password somewhere off this host: backups cannot be
    restored without it.
  - Check:   docker compose run --rm tools db status
             docker compose run --rm tools db check
  - Backups: docker compose run --rm tools backup create   (schedule it, e.g. with cron)
  - Google sign-in: put the client secret and allowed emails into private/secrets,
    set HEALTH_GOOGLE_SIGNIN=on, HEALTH_GOOGLE_CLIENT_ID and COMPOSE_PROFILES=google in .env,
    grant accounts with: docker compose run --rm tools access grant EMAIL --role ROLE
  - Hermes agent: see "Hermes agent" in docs/deployment-local.md.
EOF
