#!/bin/sh
# Proxy entrypoint: render the nginx configuration into the tmpfs /tmp/nginx, then run
# nginx in the foreground as the unprivileged container user.
#
# Inputs (environment, see .env.example): HEALTH_PUBLIC_HOST, HEALTH_ADMIN_HOST,
# HEALTH_GOOGLE_SIGNIN (on|off), HEALTH_HTTPS_ALLOW_CIDRS, HEALTH_ADMIN_ALLOW_CIDRS,
# HEALTH_DEVICE_SYNC (on|off), HEALTH_DEVICE_SYNC_ALLOW_CIDRS, WEB_UPSTREAM, OAUTH2_UPSTREAM,
# DEVICE_INGEST_UPSTREAM; secrets /run/secrets/health_proxy_token,
# health_local_proxy_token, local_admin_htpasswd, tls_crt, tls_key.
#
# The proxy tokens end up in the rendered files under /tmp/nginx (tmpfs, mode 0700); they
# are never printed. HEALTH_GOOGLE_SIGNIN=off renders a main listener that answers 503 and
# never proxies: without Google sign-in only the local-admin listener reaches the app.
# HEALTH_DEVICE_SYNC=on adds the device-sync listener (8445), which forwards only the PulsHealth
# upload paths to device-ingest; off renders no listener on that port.
set -eu

die() { echo "proxy: $*" >&2; exit 1; }

SRC=/etc/health-assist
OUT=/tmp/nginx
umask 077
rm -rf "$OUT"
mkdir -p "$OUT/conf.d" "$OUT/snippets" "$OUT/client_temp" "$OUT/proxy_temp" "$OUT/fastcgi_temp" \
    "$OUT/uwsgi_temp" "$OUT/scgi_temp"

token() {  # token <secret file>: a URL-safe token of 32-256 characters
    [ -r "$1" ] || die "secret $(basename "$1") is missing or unreadable"
    value=$(tr -d '\r\n' < "$1")
    case "$value" in
        *[!A-Za-z0-9_-]*) die "secret $(basename "$1") must be URL-safe characters only" ;;
    esac
    [ "${#value}" -ge 32 ] && [ "${#value}" -le 256 ] || die "secret $(basename "$1") must be 32-256 characters"
    printf '%s' "$value"
}

host() {  # host <name> <value>: a host name or IP address for server_name
    printf '%s' "$2" | grep -Eq '^[A-Za-z0-9.:-]{1,253}$' || die "$1 is not a host name"
    printf '%s' "$2"
}

allow_list() {  # allow_list <setting> <comma-separated CIDRs or "all">
    [ -n "$2" ] || die "$1 is empty"
    for cidr in $(printf '%s' "$2" | tr ',' ' '); do
        if [ "$cidr" = all ]; then
            echo "allow all;"
        else
            printf '%s' "$cidr" | grep -Eq '^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$' || die "$1: not an address or CIDR: $cidr"
            echo "allow $cidr;"
        fi
    done
    echo "deny all;"
}

for file in local_admin_htpasswd tls_crt tls_key; do
    [ -r "/run/secrets/$file" ] || die "secret $file is missing or unreadable"
done

HEALTH_PROXY_TOKEN=$(token /run/secrets/health_proxy_token)
HEALTH_LOCAL_PROXY_TOKEN=$(token /run/secrets/health_local_proxy_token)
[ "$HEALTH_PROXY_TOKEN" != "$HEALTH_LOCAL_PROXY_TOKEN" ] || die "the two proxy tokens must differ"
HEALTH_PUBLIC_HOST=$(host HEALTH_PUBLIC_HOST "${HEALTH_PUBLIC_HOST:-localhost}")
HEALTH_ADMIN_HOST=$(host HEALTH_ADMIN_HOST "${HEALTH_ADMIN_HOST:-localhost}")
WEB_UPSTREAM=$(host WEB_UPSTREAM "${WEB_UPSTREAM:-web:8600}")
OAUTH2_UPSTREAM=$(host OAUTH2_UPSTREAM "${OAUTH2_UPSTREAM:-oauth2-proxy:4180}")
DEVICE_INGEST_UPSTREAM=$(host DEVICE_INGEST_UPSTREAM "${DEVICE_INGEST_UPSTREAM:-device-ingest:8450}")
# The first name server the container runtime configured: 127.0.0.11 (Compose) or the cluster DNS.
DNS_RESOLVER=$(awk '$1 == "nameserver" { print $2; exit }' /etc/resolv.conf)
DNS_RESOLVER=$(host "name server in /etc/resolv.conf" "$DNS_RESOLVER")
case "$DNS_RESOLVER" in *:*) DNS_RESOLVER="[$DNS_RESOLVER]" ;; esac
export HEALTH_PROXY_TOKEN HEALTH_LOCAL_PROXY_TOKEN HEALTH_PUBLIC_HOST HEALTH_ADMIN_HOST WEB_UPSTREAM OAUTH2_UPSTREAM \
    DEVICE_INGEST_UPSTREAM DNS_RESOLVER

allow_list HEALTH_HTTPS_ALLOW_CIDRS "${HEALTH_HTTPS_ALLOW_CIDRS:-all}" > "$OUT/snippets/https-allow.conf"
allow_list HEALTH_ADMIN_ALLOW_CIDRS "${HEALTH_ADMIN_ALLOW_CIDRS:-127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}" \
    > "$OUT/snippets/admin-allow.conf"
allow_list HEALTH_DEVICE_SYNC_ALLOW_CIDRS "${HEALTH_DEVICE_SYNC_ALLOW_CIDRS:-all}" > "$OUT/snippets/device-sync-allow.conf"

VARS='${HEALTH_PROXY_TOKEN} ${HEALTH_LOCAL_PROXY_TOKEN} ${HEALTH_PUBLIC_HOST} ${HEALTH_ADMIN_HOST} ${WEB_UPSTREAM} ${OAUTH2_UPSTREAM} ${DEVICE_INGEST_UPSTREAM} ${DNS_RESOLVER}'
render() { envsubst "$VARS" < "$SRC/$1" > "$2"; }

render nginx.conf.template "$OUT/nginx.conf"
cp "$SRC/tls.conf" "$SRC/proxy-common.conf" "$OUT/snippets/"
case "${HEALTH_GOOGLE_SIGNIN:-off}" in
    on) render main-google.conf.template "$OUT/conf.d/main.conf" ;;
    off) render main-disabled.conf.template "$OUT/conf.d/main.conf" ;;
    *) die "HEALTH_GOOGLE_SIGNIN must be on or off" ;;
esac
render local-admin.conf.template "$OUT/conf.d/local-admin.conf"
case "${HEALTH_DEVICE_SYNC:-off}" in
    on) render device-sync.conf.template "$OUT/conf.d/device-sync.conf" ;;
    off) ;;
    *) die "HEALTH_DEVICE_SYNC must be on or off" ;;
esac
render health.conf.template "$OUT/conf.d/health.conf"
unset HEALTH_PROXY_TOKEN HEALTH_LOCAL_PROXY_TOKEN

nginx -t -q -c "$OUT/nginx.conf" || die "configuration test failed"
exec nginx -c "$OUT/nginx.conf" -g 'daemon off;'
