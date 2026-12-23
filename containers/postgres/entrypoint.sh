#!/bin/sh
# PostgreSQL entrypoint wrapper: stage the per-login password files for src/db/roles.sql.
#
# Compose mounts one secret file per login at /run/secrets/postgres_<name>_password (owned
# by the host user, mode 0600). roles.sql reads them with pg_read_file() as the server user,
# so they are copied (as root, before the official entrypoint drops privileges) into the
# tmpfs /run/health-postgres-secrets, owned by postgres and mode 0400. The superuser
# password is staged the same way for POSTGRES_PASSWORD_FILE. Nothing is logged.
set -eu

target=/run/health-postgres-secrets
install -d -m 0700 -o postgres -g postgres "$target"
umask 077
for name in superuser migrator agent web_read web_write stats_writer intake_agent device_ingest; do
    source_file="/run/secrets/postgres_${name}_password"
    if [ ! -r "$source_file" ]; then
        echo "postgres entrypoint: secret postgres_${name}_password is missing or unreadable" >&2
        exit 1
    fi
    value=$(tr -d ' \t\r\n' < "$source_file")
    if [ "${#value}" -lt 16 ]; then
        echo "postgres entrypoint: secret postgres_${name}_password is shorter than 16 characters" >&2
        exit 1
    fi
    printf '%s\n' "$value" > "$target/postgres_${name}_password"
    chown postgres:postgres "$target/postgres_${name}_password"
    chmod 0400 "$target/postgres_${name}_password"
done
unset value

exec /usr/local/bin/docker-entrypoint.sh "$@"
