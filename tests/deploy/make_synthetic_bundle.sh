#!/usr/bin/env bash
# Write a bundle of synthetic data for a development deployment (docs/deployment-kubernetes.md):
# seeds a throwaway PostgreSQL with tests/web/seed.py (invented people, lab values and about
# 120 days of device data ending yesterday) and exports it. Reads nothing from private/.
#
# Usage (from anywhere): bash tests/deploy/make_synthetic_bundle.sh OUTPUT_DIR
# Creates OUTPUT_DIR/synthetic.bundle and OUTPUT_DIR/bundle-password; refuses to overwrite.
# HEALTH_TEST_CONTAINER_PREFIX overrides the container, network and image prefix.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PREFIX=${HEALTH_TEST_CONTAINER_PREFIX:-ha-synthetic-bundle}
OUT=${1:?usage: make_synthetic_bundle.sh OUTPUT_DIR}
LOGINS="superuser migrator agent web_read web_write stats_writer intake_agent device_ingest"

fail() { echo "FAIL: $*" >&2; exit 1; }
cleanup() {
    docker rm -fv "$PREFIX-db" "$PREFIX-seed" >/dev/null 2>&1 || true
    docker network rm "$PREFIX-net" >/dev/null 2>&1 || true
    rm -rf "$TMP"
}
umask 077
mkdir -p "$OUT"
for file in synthetic.bundle bundle-password; do
    [ ! -e "$OUT/$file" ] || fail "$OUT/$file already exists"
done
TMP=$(mktemp -d)
trap cleanup EXIT

random_secret() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
mkdir "$TMP/secrets"
for name in $LOGINS; do random_secret > "$TMP/secrets/postgres_${name}_password"; done
random_secret > "$TMP/secrets/bundle-password"

echo "== image"
docker build -q -t "$PREFIX:latest" -f - "$ROOT/src/backend" >/dev/null <<'EOF' || fail "image build"
FROM python:3.13-slim
COPY pyproject.toml /build/pyproject.toml
COPY health_assist /build/health_assist
RUN pip install -q --root-user-action=ignore "/build[test]" && rm -rf /build
EOF

echo "== database"
docker network create "$PREFIX-net" >/dev/null
docker create --name "$PREFIX-db" --network "$PREFIX-net" \
    -e POSTGRES_PASSWORD_FILE=/run/health-postgres-secrets/postgres_superuser_password \
    --entrypoint sh postgres:17-bookworm -c \
    'chown -R postgres /run/health-postgres-secrets && exec docker-entrypoint.sh postgres' >/dev/null
docker cp "$TMP/secrets" "$PREFIX-db:/run/health-postgres-secrets" >/dev/null
docker start "$PREFIX-db" >/dev/null
for _ in $(seq 1 60); do
    docker exec "$PREFIX-db" pg_isready -q -h 127.0.0.1 -U postgres && break
    sleep 1
done

echo "== seed and export"
docker create --name "$PREFIX-seed" --network "$PREFIX-net" -v "$ROOT:/app:ro" -w /app \
    -e PYTHONPATH=/app/src/backend -e PYTHONDONTWRITEBYTECODE=1 \
    -e HEALTH_TEST_DB_HOST="$PREFIX-db" -e HEALTH_TEST_SECRETS_DIR=/secrets "$PREFIX:latest" sh -ec '
        python tests/web/seed.py /work/env /work/docs /work/seed-secrets
        set -a; . /work/env; set +a
        python -m health_assist bundle export --documents /work/docs --output /work/synthetic.bundle \
            --password-file /secrets/bundle-password' >/dev/null
docker cp "$TMP/secrets" "$PREFIX-seed:/secrets" >/dev/null
docker start -a "$PREFIX-seed" || fail "seed or export"
docker cp "$PREFIX-seed:/work/synthetic.bundle" "$OUT/synthetic.bundle" >/dev/null
cp "$TMP/secrets/bundle-password" "$OUT/bundle-password"
chmod 600 "$OUT"/synthetic.bundle "$OUT"/bundle-password
echo "written: $OUT/synthetic.bundle, $OUT/bundle-password"
