# Local Deployment

From zero to a running Health Assist on one Linux host or a Mac with Docker. Everything runs in
Docker Compose; the host needs no Python or Node. Every command block says where it runs. "Host"
always means a shell in the repository root. How the parts fit together: [design.md](design.md).

## 1. What runs

| Service | Image | Role | Reachable from |
|---|---|---|---|
| `postgres` | postgres:17 | Database, volume `<project>_pgdata` | internal `database` network only |
| `web` | health-assist | Web backend and the built UI (`health-assist web serve`) | `proxy` only |
| `agent-api` | health-assist | Read-only REST/MCP API for Hermes (`health-assist agent serve`) | `database` and internal `agent` networks |
| `intake` | health-assist | Intake service for Hermes: drafting only (`health-assist intake serve`) | `database` and internal `agent` networks |
| `worker` | health-assist | Job worker (`health-assist jobs worker`); also extracts intake page text | — |
| `proxy` | nginx | TLS front door: main listener (Google sign-in) and local-admin listener (Basic Auth) | published ports |
| `oauth2-proxy` | oauth2-proxy | Google sign-in (profile `google`) | `proxy`; reaches Google through `ingress` |
| `hermes` | hermes-agent | Telegram chat agent (profile `agent`), volume `<project>_hermes_home` | `agent` + `model_egress` |
| `tools` | health-assist | The operator CLI (profile `tools`): `docker compose run --rm tools <command>` | `database` |

| Listener | Default address | Authentication |
|---|---|---|
| Main | `https://HEALTH_PUBLIC_HOST:8443`, bound to `0.0.0.0` | Google sign-in through oauth2-proxy. **Off by default:** then it answers 503 and never forwards a request. |
| Local admin | `https://HEALTH_ADMIN_HOST:9443`, bound to `127.0.0.1` | Basic Auth (`private/secrets/local_admin.htpasswd`), CIDR allowlist; always `admin` |

The web app and the agent API start even when PostgreSQL is down; the UI then shows
"Database unavailable" and retries. Settings: [.env.example](../.env.example) (Compose) and
[configuration.md](configuration.md) (backend). Commands: [cli.md](cli.md).

## 2. Prerequisites

| Host | Needs |
|---|---|
| Linux | Docker Engine 24+ with the Compose plugin v2.20+ (`docker compose version`), run as a user in the `docker` group (rootful Docker; rootless Docker is untested), bash, git |
| Mac | Docker Desktop 4.30+ (Compose v2 included), the checkout under a shared folder (the default `/Users` is), git |

Plan 4 GB RAM for Docker, about 3 GB of disk for images, plus the database and backups (keep
free space for at least three backups). The first build downloads the base images and npm packages.

## 3. Clone and configure

```sh
# host
git clone <repository-url> health-assist
cd health-assist
cp .env.example .env            # or let bootstrap create it (it also sets HEALTH_UID/HEALTH_GID)
sed -i.bak "s/^HEALTH_UID=.*/HEALTH_UID=$(id -u)/; s/^HEALTH_GID=.*/HEALTH_GID=$(id -g)/" .env && rm .env.bak
```

Edit `.env` (it is git-ignored and holds no secrets). The ones to look at first:

| Variable | Set to |
|---|---|
| `HEALTH_PUBLIC_HOST` | Name or IP browsers use for the main listener, e.g. `health.home.lan` or `192.168.1.20` |
| `HEALTH_ADMIN_HOST`, `HEALTH_ADMIN_BIND` | Name/IP of the local-admin listener and the address it is published on: `127.0.0.1` (this machine only) or the host's LAN address. Never a public address. |
| `HEALTH_HTTPS_PORT`, `HEALTH_ADMIN_PORT` | Host ports (defaults 8443, 9443) |
| `HEALTH_ADMIN_ALLOW_CIDRS` | Clients allowed on the local-admin listener. Docker Desktop and Docker's userland proxy show clients as a Docker gateway address (private ranges), so the default allows the private ranges; the bind address is the real limit. |
| `COMPOSE_PROJECT_NAME` | Leave `health-assist`. Changing it later points Compose at new, empty volumes. |

The host names go into the self-signed certificate and the backend's Host/Origin allowlists, so
set them before bootstrapping. Changed later: delete `private/secrets/tls.crt` and `tls.key`, run
bootstrap again (it creates a new pair) and `docker compose up -d --force-recreate web proxy`.

## 4. Secrets

Every secret is one file in `private/secrets/` (mode 0600, directory 0700, git-ignored), mounted
only into the services that need it. Bootstrap creates the missing ones and never overwrites a
file. Show their state at any time (never their values):

```sh
# host
docker compose run --rm tools secrets status
```

| File | Generated | Used by |
|---|---|---|
| `postgres_superuser_password`, `postgres_{migrator,agent,web_read,web_write,stats_writer,intake_agent}_password` | yes | postgres; each service only its own login; tools |
| `health_proxy_token`, `health_local_proxy_token` | yes | proxy, web (one per listener) |
| `medical_api_token` | yes, or from a bundle | agent-api, hermes, tools (`agent smoke`) |
| `medical_intake_token` | yes, or from a bundle | intake, hermes |
| `local_admin.htpasswd` | from your password, or from a bundle | proxy |
| `tls.crt`, `tls.key` | self-signed, or from a bundle | proxy. To use your own certificate, put the PEM files here before bootstrapping (or replace them and `docker compose restart proxy`). |
| `backup_password` | yes, or the bundle password | tools (`backup create`). **Keep a copy off the host.** |
| `oauth2_cookie_secret` | yes | oauth2-proxy |
| `oauth2_client_secret`, `oauth2_allowed_emails` | no: you create them | oauth2-proxy (Google sign-in only) |

## 5. Bootstrap

Bootstrap builds the image, creates secrets, starts PostgreSQL, applies the database logins
(`src/db/roles.sql`) and migrations, optionally loads a bundle, and starts `web`, `agent-api`,
`worker` and `proxy` (plus `oauth2-proxy` when `COMPOSE_PROFILES` has `google`). It is safe to run
again: existing secrets stay, a database that holds data is not loaded again.

**Without a bundle** (empty system):

```sh
# host
bash src/scripts/bootstrap.sh
#   asks for the local admin password (12+ characters), or: --admin-password-file FILE
#   optional first Google accounts: --grant you@example.com:admin [--grant someone@example.com:reader:default]
```

**With a bundle** (restore, or move from another host):

```sh
# host
bash src/scripts/bootstrap.sh --bundle private/bundles/<file>.bundle --password-file private/secrets/bundle-password
```

The bundle is verified and loaded into the empty database, its documents are written to
`private/documents`, the derived wellbeing stats are rebuilt for every subject (minutes for
years of data), and the secrets it carries are used: local-admin htpasswd (so the old admin
password stays), agent token, TLS pair and Google sign-in files. Database passwords and proxy
tokens are always new. The bundle password becomes `backup_password` when there is none yet.
If the new host has another name than the old one, the carried certificate will not match:
delete `private/secrets/tls.crt` and `tls.key`, create a new self-signed pair with
`docker compose run --rm tools secrets init --hosts <public host>,<admin host>,localhost,127.0.0.1`
(or put your own certificate there), then `docker compose restart proxy`.

Expected end of the output: `Bootstrap complete.` with the two URLs and the next steps.

## 6. First login

Open `https://localhost:9443/` (or `https://HEALTH_ADMIN_HOST:HEALTH_ADMIN_PORT/` from the LAN
when `HEALTH_ADMIN_BIND` is the LAN address), accept the self-signed certificate, and sign in as
`admin` with the password from bootstrap. You are the local administrator: everything, every
subject, including the Admin menu. Check Admin › Operations (§11.3).

Without Google sign-in the main listener (`https://HEALTH_PUBLIC_HOST:8443/`) only shows
"Google sign-in is not enabled on this host". This is deliberate: there is no unauthenticated
way in. For UI development without any proxy, run the backend with `HEALTH_DEV_IDENTITY` on
loopback ([configuration.md](configuration.md)).

Change the local admin password at any time (asks twice; the previous file is kept as
`local_admin.htpasswd.previous-<time>`):

```sh
# host
docker compose run --rm tools secrets set-admin-password
docker compose restart proxy
```

## 7. Google sign-in

1. In the Google Cloud console create an OAuth client of type "Web application" with the
   authorized redirect URI `https://HEALTH_PUBLIC_HOST:HEALTH_HTTPS_PORT/oauth2/callback`
   (exactly as browsers reach the main listener; Google requires a real domain name for
   non-localhost redirect URIs).
2. Store the secret and the allowed accounts:

   ```sh
   # host
   ( umask 077
     printf '%s\n' '<client secret>' > private/secrets/oauth2_client_secret
     printf '%s\n' you@example.com partner@example.com > private/secrets/oauth2_allowed_emails )
   ```

3. In `.env`: `HEALTH_GOOGLE_SIGNIN=on`, `HEALTH_GOOGLE_CLIENT_ID=<client id>`,
   `COMPOSE_PROFILES=google` (add `,agent` if Hermes runs).
4. Give each account a role (the allowlist only lets them sign in; without a principal they
   get "no access"):

   ```sh
   # host
   docker compose run --rm tools access grant you@example.com --role admin
   docker compose run --rm tools access grant partner@example.com --role user --subject default
   docker compose up -d proxy oauth2-proxy
   ```

Sign in at `https://HEALTH_PUBLIC_HOST:HEALTH_HTTPS_PORT/`. A role change applies within 30
seconds; `access revoke EMAIL` disables an account (kept for the audit).

## 8. Hermes agent

Hermes (pinned `nousresearch/hermes-agent:v0.22.2` by digest) runs on the internal `agent`
network with the agent API and on `model_egress` for the LLM provider and Telegram; it gets no
database credentials. Material, policy and tests: [components/hermes.md](components/hermes.md).

```sh
# host: one-time setup (interactive; provider keys and Telegram bot token are entered here
# and stored only in the hermes_home volume, never in .env or Git)
docker compose run --rm --no-deps hermes setup
docker compose run --rm hermes-register          # registers the medical (agent-api) and intake MCP servers
# host: in .env set COMPOSE_PROFILES=agent (or google,agent), then
docker compose up -d hermes
docker compose exec hermes hermes mcp test medical
docker compose exec hermes hermes mcp test intake
docker compose exec -u 10000 hermes python3 /opt/health-assist/check_skills.py
```

Intake drafting (Clinical › Intake › "Ask the agent to draft"): the `intake-drafting` skill reads
the page images, writes a transcription and drafts the facts. It runs on demand with
`/intake_drafting` in the Telegram chat, and on a schedule that you create once with your own
chat id (Hermes keeps it in its home; the agent runs only when the open requests change and
stays silent otherwise):

```sh
# host: <chat id> is your Telegram chat with the bot (never commit it)
docker compose exec hermes hermes cron create "every 10m" "Work through pending intake draft requests." \
    --name intake-drafting --skill intake-drafting --monitor-script intake_pending.py \
    --deliver telegram:<chat id>
docker compose exec hermes hermes cron list
```

`<chat id>` is your own Telegram user id (the private chat with the bot), not the bot's id
(the number before the colon in the bot token): `TELEGRAM_ALLOWED_USERS` in `/opt/data/.env`
lists it. Fix a job with `hermes cron edit <job id> --deliver telegram:<chat id>`.

Telegram intake (upload with the caption `intake draft`, `/intake_review`): link your Telegram
user to a subject once, then see [intake-guide.md](intake-guide.md) §3:

```sh
docker compose run --rm tools access link-telegram <your user id> --subject default --as local:admin
```

Reading page images needs a vision-capable main model (Hermes passes the image to it), or an
auxiliary vision model configured in Hermes (`auxiliary.vision`); otherwise the agent only sees
the OCR text.

Use a Telegram private chat with an allowlist of your user ids. The dashboard is published on
`HERMES_DASHBOARD_BIND:HERMES_DASHBOARD_PORT` (default `127.0.0.1:19119`) and needs its own
login configured in the Hermes home (`HERMES_DASHBOARD_BASIC_AUTH_*` in `/opt/data/.env`).
Stop Hermes before changing its configuration (`docker compose stop hermes`). The Hermes home is
not part of the data bundle: back it up separately while Hermes is stopped.

## 9. Backup and restore

A backup is an encrypted bundle (AES-256; documents, database, carried secrets) in
`private/backups/health-assist-backup-<UTC time>.bundle`. It refuses to start unless the
directory has 3× the last backup's size and `HEALTH_BACKUP_MIN_FREE_MB` free, deletes the oldest
backups beyond `HEALTH_BACKUP_KEEP` only after a successful new one, never writes plaintext,
and records each attempt (shown in Admin › Operations).

```sh
# host
docker compose run --rm tools backup create              # --keep N, --min-free-mb N
docker compose run --rm tools backup list
docker compose run --rm tools bundle verify --bundle /backups/<file> --password-file /secrets/backup_password
```

Schedule it, e.g. nightly with cron (`crontab -e` on the host; adjust the path):

```cron
# host crontab
30 2 * * * cd /path/to/health-assist && docker compose run --rm -T tools backup create >> private/backups/backup.log 2>&1
```

Copy backups and `private/secrets/backup_password` off the host (separately). The Hermes home
is not included (§8).

**Restore** is `bundle load` into an empty database, never an overwrite:

- *New host or fresh checkout:* follow §3, copy the backup file and its password file into
  `private/`, then `bash src/scripts/bootstrap.sh --bundle <backup> --password-file <password file>`.
- *Same host, keeping the current data until the restore is checked:* use a second checkout (or
  a copy of `.env` with another `COMPOSE_PROJECT_NAME`, `HEALTH_PRIVATE_DIR` and ports) and
  bootstrap it from the backup with `--env-file`; check it (§11), then stop the old project
  (`docker compose stop`) and use the new one. Remove the old project's volumes only after an
  agreed period, deliberately.

## 10. Update, stop

```sh
# host: update
git pull
docker compose build
docker compose run --rm tools db migrate      # applies new numbered schema files
docker compose up -d                          # recreates only services whose image or settings changed
docker compose run --rm tools db status
```

Take a backup before migrating. `docker compose up -d` leaves unchanged services running; a
changed image recreates `web`, `agent-api`, `intake` and `worker` (seconds of downtime).

An update that adds a database login or a secret (for example the `intake` service with
`health_intake_agent` and `medical_intake_token`) needs the bootstrap once instead of the plain
`db migrate`: it creates the missing secrets, recreates PostgreSQL with the new password file,
applies `roles.sql` and migrates; existing data, secrets and volumes are kept.

```sh
# host: after git pull and a backup
bash src/scripts/bootstrap.sh
# with Hermes: register the new MCP server (gateway stopped)
docker compose stop hermes && docker compose run --rm hermes-register && docker compose up -d hermes
```

```sh
# host: stop and start, data kept
docker compose stop            # or: docker compose down   (removes containers and networks only)
docker compose up -d
```

> **Warning:** `docker compose down -v` deletes the volumes: the whole database
> (`<project>_pgdata`) and the Hermes home (`<project>_hermes_home`). Never use `-v` unless you
> mean to destroy the data and have a verified backup.

## 11. Sanity tests

Run after bootstrap, an update or a restore. Replace the host and port if you changed them.

### 11.1 Services and database

```sh
# host
docker compose ps
```
Expected: `postgres`, `web`, `agent-api`, `proxy` are `running (healthy)`, `worker` is `running`.

```sh
# host
docker compose run --rm tools db status
```
Expected: `database: ok`, `schema version:` the newest file in `src/db/schema/`, `pending: none`.

```sh
# host
docker compose run --rm tools db check
```
Expected: `clinical validation of all subjects: PASSED` and every check `passed`.

```sh
# host
docker compose run --rm tools stats status
```
Expected: one line per metric table; after a bundle load the rows and last-refresh times are
filled (empty on a new system).

```sh
# host
docker compose run --rm tools secrets status
```
Expected: every file `present (0600)`; only `oauth2_client_secret`/`oauth2_allowed_emails` may be
`missing` without Google sign-in. Exit status 0.

### 11.2 Front door, agent, worker

```sh
# host (asks for the local admin password)
curl -sk -u admin https://localhost:9443/api/status
```
Expected: `{"app_version":"…","database":"ok","schema_version":"<newest schema file>"}`.

```sh
# host
curl -sk -o /dev/null -w '%{http_code}\n' https://localhost:9443/api/status
curl -sk https://localhost:8443/
```
Expected: `401` (no Basic Auth). Without Google sign-in the second prints `Google sign-in is not
enabled on this host …` (503); with it, `curl -sk https://HOST:8443/api/me` prints
`{"error":"sign_in_required",…}` (401).

```sh
# host
docker compose run --rm tools agent smoke
```
Expected: one `ok` line per check and finally `{"status": "passed", "checks": N, "failed": []}`.

```sh
# host
docker compose run --rm tools jobs request database_check --reason 'sanity test'
docker compose run --rm tools jobs list
```
Expected: within a few seconds the job's state is `succeeded` (the worker is running).

```sh
# host
docker compose run --rm tools backup create && docker compose run --rm tools backup list
```
Expected: `backup written: health-assist-backup-….bundle (… bytes, sha256 …)` and the backup
listed as `succeeded`, `ON DISK yes`.

### 11.3 UI per role

| Who | Sign in at | Expected |
|---|---|---|
| Local admin | `https://localhost:9443/` (Basic Auth) | Menu has App usage and Admin (Intake, Data, Operations, Access); subject switcher. Admin › Operations: Database `ok`, Schema = newest schema file, Migrations `0 pending`, Job worker `running`, Backups `ok` with the last backup's time, size and file (after §9). |
| Google `admin` | main listener | Same as the local admin. |
| Google `user` | main listener | App usage only (Overview, Lab results, Documents, Activity, Sleep, Body, Profile) for their subject; Profile editable; no Admin menu, and an Admin URL opened directly shows "Your role does not allow this." |
| Google `reader` | main listener | Like `user`, but Profile is view-only. |
| Google account without a principal | main listener | The "No access" page naming the account; no data. |
| Anyone, database stopped (`docker compose stop postgres`) | either | Only "Database unavailable", retrying; recovers after `docker compose start postgres`. |

The automated version of these checks is `bash tests/deploy/run_deploy_test.sh` (synthetic data,
throwaway projects).
