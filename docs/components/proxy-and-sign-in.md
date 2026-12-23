# Proxy and Sign-in

The TLS front door (nginx), Google sign-in (oauth2-proxy) and the identity contract between
nginx and the web backend. Code: `containers/nginx/`, the `proxy` and `oauth2-proxy` services in
`containers/compose.yaml`, and `src/backend/health_assist/web/identity.py`.

## 1. Responsibility

- Terminate TLS for two listeners and authenticate every request before it reaches the web
  backend. The backend is never published; only nginx publishes ports.
- Assert who the caller is with three headers that nginx always sets itself.
- Refuse every request when no authentication path is configured: there is no unauthenticated
  way in.

Authentication happens here; authorization (role and subject) happens in the backend
([web-backend.md](web-backend.md)).

## 2. Interfaces

### 2.1 Listeners

| Listener | Container port | Host address (`.env`) | Authentication | Client allowlist |
|---|---|---|---|---|
| Main | 8443 (TLS, HTTP/2 with sign-in) | `HEALTH_HTTPS_BIND:HEALTH_HTTPS_PORT` (`0.0.0.0:8443`) | Google via oauth2-proxy, or none: answers 503 | `HEALTH_HTTPS_ALLOW_CIDRS` (`all`) |
| Local admin | 9443 (TLS, HTTP/2) | `HEALTH_ADMIN_BIND:HEALTH_ADMIN_PORT` (`127.0.0.1:9443`) | Basic Auth, `private/secrets/local_admin.htpasswd` | `HEALTH_ADMIN_ALLOW_CIDRS` (private ranges) |
| Device sync | 8445 (TLS), only with `HEALTH_DEVICE_SYNC=on` | `HEALTH_DEVICE_SYNC_BIND:HEALTH_DEVICE_SYNC_PORT` (`127.0.0.1:8445`) | none in nginx: the phone's bearer token is passed to `device-ingest`; only `/healthz`, `/v1/capabilities`, `/v1/batches`, body ≤ 64 MiB ([device-ingest.md](device-ingest.md)) | `HEALTH_DEVICE_SYNC_ALLOW_CIDRS` (`all`) |
| Health check | `127.0.0.1:8081`, plain HTTP | not published | none; `GET /healthz` returns 204 | loopback only |

Bind the local-admin listener to loopback or a LAN address, never a public one. The bind
address is the main control; the CIDR list is a second gate (Docker Desktop shows clients as a
gateway address, so keep the private ranges unless you know the address nginx sees).

### 2.2 Main listener with Google (`main-google.conf.template`)

Rendered when `HEALTH_GOOGLE_SIGNIN=on`.

| Path | Behaviour |
|---|---|
| `/oauth2/auth` | Internal only (`auth_request` subrequest to oauth2-proxy); a client gets 404 |
| `/oauth2/` | Sign-in, callback and sign-out pages of oauth2-proxy |
| everything else | `auth_request /oauth2/auth`; on success proxies to `web:8600` with the verified email; a refreshed session cookie is passed on |

Without a valid session: `/api/*` answers 401 `{"error":"sign_in_required"}`; other paths
redirect (302) to `/oauth2/start?rd=<path>`. When oauth2-proxy is down the listener fails closed
(5xx).

### 2.3 Main listener without Google (`main-disabled.conf.template`)

Rendered when `HEALTH_GOOGLE_SIGNIN=off` (the default). Every request gets 503 with a plain-text
message pointing to the local-admin listener. It never proxies, so forged headers sent here
reach nothing.

### 2.4 Local-admin listener (`local-admin.conf.template`)

Basic Auth against the Compose secret `local_admin_htpasswd`. The user name becomes the
identity. The backend maps every `local` identity to the local administrator (role `admin`,
every subject) without a database lookup.

### 2.5 Identity headers

Each proxying location sets these headers with `proxy_set_header`, which replaces any value
the client sent:

| Header | Main listener | Local-admin listener |
|---|---|---|
| `X-Health-Auth-Method` | `google` | `local` |
| `X-Health-Subject` | email from oauth2-proxy's `X-Auth-Request-Email` | Basic Auth user name |
| `X-Health-Proxy-Token` | contents of `health_proxy_token` | contents of `health_local_proxy_token` |

`proxy-common.conf` (included in both) also clears, towards the backend: `Authorization`,
`Cookie`, `Forwarded`, `X-Real-IP`, every `X-Forwarded-*` header (`For`, `Proto`, `Host`,
`Port`, `Uri`, `User`, `Email`, `Groups`, `Preferred-Username`, `Access-Token`) and every
`X-Auth-Request-*` header (`User`, `Email`, `Groups`, `Preferred-Username`, `Access-Token`,
`Redirect`). It keeps `Host`, uses HTTP/1.1, and sets timeouts of 5 s (connect) and 120 s
(read, send).

### 2.6 Backend checks (`web/identity.py`, `web/middleware.py`)

| Rule | Refusal |
|---|---|
| `Host` in `HEALTH_ALLOWED_HOSTS` | 421 `host_not_allowed` |
| `Origin`, when present, in `HEALTH_ALLOWED_ORIGINS` | 403 `origin_not_allowed` |
| On `/api/*` except `/api/healthz`: each identity header exactly once | 401 `identity_missing` / `identity_duplicated` |
| Method `google` or `local`; subject at most 254 bytes ASCII; token at most 512 bytes | 401 `identity_malformed` |
| Token matches the listener named by the method (constant-time) | 401 `proxy_token_invalid` |
| `google`: subject lower-cased and shaped like an email; `local`: `[A-Za-z0-9._-]{1,64}` | 401 `identity_malformed` |

The token marks the listener: `local` is accepted only with the local-admin token, `google`
only with the main token. No other header is read for identity. A `google` identity gets its
role from `access.principals` (no entry, no access), cached for
`HEALTH_PRINCIPAL_CACHE_SECONDS`. `web serve` runs uvicorn without proxy headers.

## 3. Configuration

### 3.1 Compose services

| Service | Profile | Networks | Notes |
|---|---|---|---|
| `proxy` | always | `proxy` (internal), `ingress` | `NGINX_IMAGE` (`nginx:1.28-alpine`); entrypoint `render.sh`; read-only, `cap_drop: ALL`, runs as `HEALTH_UID:HEALTH_GID`; 128 MB |
| `oauth2-proxy` | `google` | `proxy`, `ingress` | `OAUTH2_PROXY_IMAGE` (v7.15.0, pinned by digest); listens on 4180; `ingress` gives it the way to Google |

### 3.2 Rendering (`render.sh`)

At start the entrypoint renders the templates into the tmpfs `/tmp/nginx` (mode 0700), tests
the configuration and runs nginx in the foreground. It stops with a message when:

- a secret (`health_proxy_token`, `health_local_proxy_token`, `local_admin_htpasswd`, `tls_crt`,
  `tls_key`) is missing or unreadable;
- a proxy token is not 32-256 URL-safe characters, or both tokens are equal;
- `HEALTH_PUBLIC_HOST`, `HEALTH_ADMIN_HOST`, `WEB_UPSTREAM` or `OAUTH2_UPSTREAM` is not a host
  name or address;
- an allowlist entry is neither `all` nor an address or CIDR;
- `HEALTH_GOOGLE_SIGNIN` is not `on` or `off`.

nginx keeps no access log (URLs and user names are private); 5xx responses are logged by status
only. Upstreams are resolved per request through Docker DNS, so the proxy starts while `web` or
`oauth2-proxy` are down. Request bodies are capped at 1 MB.

### 3.3 TLS (`tls.conf`)

Both listeners use `private/secrets/tls.crt` and `tls.key` (Compose secrets `tls_crt`,
`tls_key`), TLS 1.2 and 1.3, no session tickets. Plain HTTP on a TLS port is redirected (301)
to HTTPS. `secrets init --hosts` creates a self-signed ECDSA P-256 certificate valid 825 days
with every given host as a subject alternative name; bootstrap passes `HEALTH_PUBLIC_HOST`,
`HEALTH_ADMIN_HOST`, `localhost` and `127.0.0.1`. To use your own certificate, put the PEM files
there and run `docker compose restart proxy`.

### 3.4 oauth2-proxy

Provider `google`, scope `openid email`, PKCE S256, `--reverse-proxy`, `--set-xauthrequest`,
upstream `static://202`. Allowed accounts: `--authenticated-emails-file` (the outer gate). Cookie
`__Host-health_session`: Secure, HttpOnly, SameSite=Lax, expires after 8 h, refreshed hourly. No
basic-auth or user headers passed; request and auth logging off. Redirect URL:
`HEALTH_GOOGLE_REDIRECT_URL`, default `https://HEALTH_PUBLIC_HOST:HEALTH_HTTPS_PORT/oauth2/callback`.

### 3.5 Settings and secrets

| Name | Where | Meaning |
|---|---|---|
| `HEALTH_PUBLIC_HOST`, `HEALTH_ADMIN_HOST` | `.env` | `server_name` of each listener; also in the backend host and origin allowlists |
| `HEALTH_HTTPS_BIND`, `HEALTH_HTTPS_PORT`, `HEALTH_ADMIN_BIND`, `HEALTH_ADMIN_PORT` | `.env` | Published addresses (section 2.1) |
| `HEALTH_HTTPS_ALLOW_CIDRS`, `HEALTH_ADMIN_ALLOW_CIDRS` | `.env` | Client allowlists |
| `HEALTH_GOOGLE_SIGNIN`, `HEALTH_GOOGLE_CLIENT_ID`, `HEALTH_GOOGLE_REDIRECT_URL` | `.env` | Google sign-in; `on` also needs `COMPOSE_PROFILES` to include `google` |
| `HEALTH_PROXY_TOKEN_FILE` | backend ([../configuration.md](../configuration.md)) | Main-listener token; required unless `HEALTH_DEV_IDENTITY` is set |
| `HEALTH_LOCAL_PROXY_TOKEN_FILE` | backend | Local-admin token; missing file disables local sign-in; must differ from the main token |
| `HEALTH_DEV_IDENTITY` | backend | Development only: a fixed `local:<name>` or `google:<email>`, refused unless `web serve` binds to loopback |
| `health_proxy_token`, `health_local_proxy_token`, `oauth2_cookie_secret`, `tls.*`, `local_admin.htpasswd` | `private/secrets` | Generated by `secrets init` (htpasswd from the admin password, SHA-512 crypt) |
| `oauth2_client_secret`, `oauth2_allowed_emails` | `private/secrets` | Written by the operator (Google sign-in only) |

Backups carry the TLS pair, the htpasswd and the three `oauth2_*` files; proxy tokens are
generated per host ([bundles-and-backups.md](bundles-and-backups.md)). Setup steps for Google (Google Auth Platform, Tailscale certificate, troubleshooting):
[../deployment-local.md](../deployment-local.md) §7.

## 4. How to run and test it

```sh
# host, repository root: apply a changed template, certificate or allowlist
docker compose restart proxy
# host, repository root: with HEALTH_GOOGLE_SIGNIN=on and COMPOSE_PROFILES=google in .env
docker compose up -d proxy oauth2-proxy
```

```sh
# host, repository root: identity parsing and the backend boundary (throwaway containers)
bash tests/backend/run_backend_tests.sh -k "identity or boundary"
# host, repository root: real image, nginx and oauth2-proxy with throwaway secrets
bash tests/deploy/run_deploy_test.sh
```

`tests/backend/test_identity.py` covers valid identities, missing, duplicated and malformed
headers, wrong tokens, the disabled local sign-in, equal tokens refused, forged upstream headers
ignored, and `HEALTH_DEV_IDENTITY` limited to loopback. The deployment test checks: the main
listener answers 503 without Google and ignores forged headers; the local-admin listener needs
Basic Auth, replaces forged `X-Health-*`, `X-Forwarded-*` and `X-Auth-Request-*` headers, and
enforces its CIDR list; `web` and `agent-api` are not published; with the real oauth2-proxy, the
API answers 401, pages redirect to Google with PKCE and `/oauth2/auth` is 404; then
`tests/deploy/stub_oauth2.py` replaces oauth2-proxy (cookie `stub_email=<email>` signs in as that
email) to check roles from `access.principals`; with oauth2-proxy stopped the main listener
fails closed.

## 5. Limits and known gaps

- Only Google is supported as an external identity provider.
- The local-admin identity is always the administrator; there are no local non-admin users.
- The sign-in redirect keeps the path but drops the query string (`rd=$uri`).
- A role change reaches a signed-in user only after the principal cache expires (at most
  `HEALTH_PRINCIPAL_CACHE_SECONDS`).
- Proxy tokens are read at start; changing one needs a restart of `proxy` and `web`.
