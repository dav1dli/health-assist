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
| `device-ingest` | health-assist | Stores PulsHealth uploads from paired phones (profile `device-sync`, `health-assist device-sync serve`) | `database`, `proxy` |
| `tools` | health-assist | The operator CLI (profile `tools`): `docker compose run --rm tools <command>` | `database` |

| Listener | Default address | Authentication |
|---|---|---|
| Main | `https://HEALTH_PUBLIC_HOST:8443`, bound to `0.0.0.0` | Google sign-in through oauth2-proxy. **Off by default:** then it answers 503 and never forwards a request. |
| Local admin | `https://HEALTH_ADMIN_HOST:9443`, bound to `127.0.0.1` | Basic Auth (`private/secrets/local_admin.htpasswd`), CIDR allowlist; always `admin` |
| Device sync | `https://HEALTH_PUBLIC_HOST:8445` (`HEALTH_DEVICE_SYNC=on`), bound to `127.0.0.1` until `HEALTH_DEVICE_SYNC_BIND` is set | Bearer token per paired phone, CIDR allowlist; only the upload paths. **Off by default** (§7.5) |

The web app and the agent API start even when PostgreSQL is down; the UI then shows
"Database unavailable" and retries. The health-assist services (`web`, `agent-api`, `intake`,
`worker`, `device-ingest`, `tools`) log lines such as `2026/12/24 18:00:52 INFO
health_assist.jobs: …`, time in UTC, level from `HEALTH_LOG_LEVEL`; long-running tools
commands also print timestamped progress to stderr (`--quiet` turns it off). Settings: [.env.example](../.env.example) (Compose) and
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
| `postgres_superuser_password`, `postgres_{migrator,agent,web_read,web_write,stats_writer,intake_agent,device_ingest}_password` | yes | postgres; each service only its own login; tools |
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

The main listener with Google sign-in, reached from your devices over a private network. The
steps below use [Tailscale](https://tailscale.com/) (the host and every device in the same
tailnet); a LAN name with your own certificate works the same way. Google never needs to reach
the host: the browser carries the redirect, so a name that resolves only inside the tailnet is
fine. Placeholders: `HOST.TAILNET.ts.net` is the host's MagicDNS name, `you@example.com` your
Google account.

### 7.1 Host name and certificate (Tailscale)

1. Install Tailscale on the host and on each device, sign them in to the same tailnet. In the
   Tailscale admin console › DNS enable **MagicDNS** and **HTTPS certificates**. The host's
   full name is shown there (`HOST.TAILNET.ts.net`); `tailscale status` lists it too.
2. Fetch a certificate (Let's Encrypt, valid 90 days) into the secrets directory and give it to
   the operator account like the other secrets:

   ```sh
   # host, repository root
   sudo tailscale cert --cert-file private/secrets/tls.crt --key-file private/secrets/tls.key HOST.TAILNET.ts.net
   sudo chown "$(id -u):$(id -g)" private/secrets/tls.crt private/secrets/tls.key
   chmod 600 private/secrets/tls.crt private/secrets/tls.key
   docker compose restart proxy
   ```

   Renew it the same way before it expires (e.g. monthly from the host crontab; `tailscale
   cert` only fetches a new one when the current one is near expiry). The local-admin listener
   uses the same pair; under its LAN name the browser then warns, which is expected (§7.3).
3. Optional, iPhone or iPad: let iOS start Tailscale when needed instead of keeping it on. In
   the Tailscale app tap your profile picture › **VPN On Demand**, set the Wi‑Fi and Cellular
   rules to **Do Nothing** (the domain trigger works only then) and turn on **Detect MagicDNS
   hostnames**. iOS then brings Tailscale up whenever an app connects to a `*.ts.net` name, for
   example the browser opening `https://HOST.TAILNET.ts.net:HEALTH_HTTPS_PORT/`. Use the
   `ts.net` name: the `100.x` address and custom domains do not trigger it. Any other rule
   (Always, Only On, Except On) turns the domain trigger off; **Never** blocks Tailscale even
   when started by hand. If the trigger does not fire, open the Tailscale app once and retry;
   Tailscale has open reports of the trigger being ignored on some versions
   ([docs](https://tailscale.com/docs/features/client/ios-vpn-on-demand)).

### 7.2 Google Cloud project

In the [Google Cloud console](https://console.cloud.google.com/) create (or pick) a project,
then open **Google Auth Platform**:

1. **Branding:** app name (e.g. "Health Assist"), user support email and developer contact
   email. No logo or app domain is needed while the app stays in testing.
2. **Audience:** user type **External**, publishing status **Testing**. Under **Test users**
   add every Google account that may sign in (at most 100). In testing only these accounts can
   pass Google's consent screen; there is no Google verification and nothing to publish.
3. **Data access:** no scopes need to be added; Health Assist asks only for `openid` and
   `email`, which need no verification.
4. **Clients › Create client:** type **Web application**, any name. **Authorized JavaScript
   origins:** none. **Authorized redirect URIs:** exactly
   `https://HOST.TAILNET.ts.net:HEALTH_HTTPS_PORT/oauth2/callback` (the name and port the
   browser uses; a port other than 443 is part of the URI). Create, then copy the **client ID**
   and the **client secret** (`GOCSPX-…`). Download the JSON if offered; keep it only outside the
   repository or under `private/`, and delete it once the secret is stored.

A changed redirect URI takes a few minutes at Google to take effect.

### 7.3 Secrets, settings, accounts

1. Store the client secret **without a trailing newline** and the allowed accounts (one per
   line). These are the outer gate: an account must be a Google test user, be in this file and
   have a role in Health Assist.

   ```sh
   # host
   ( umask 077
     printf '%s' '<client secret>' > private/secrets/oauth2_client_secret
     printf '%s\n' you@example.com partner@example.com > private/secrets/oauth2_allowed_emails )
   docker compose run --rm tools secrets status     # every file: present (0600)
   ```

2. In `.env`:

   ```sh
   HEALTH_PUBLIC_HOST=HOST.TAILNET.ts.net         # main listener, Google sign-in, also from outside
   HEALTH_ADMIN_HOST=health.home.lan              # local-admin listener: keep the LAN name you use for it
   HEALTH_HTTPS_PORT=8444                         # or the default 8443; must match the redirect URI
   HEALTH_HTTPS_ALLOW_CIDRS=100.64.0.0/10         # Tailscale addresses; add your LAN, e.g. ,192.168.1.0/24
   HEALTH_GOOGLE_SIGNIN=on
   HEALTH_GOOGLE_CLIENT_ID=<client id>.apps.googleusercontent.com
   COMPOSE_PROFILES=google                        # google,agent if Hermes runs
   ```

   `HEALTH_PUBLIC_HOST` and `HEALTH_ADMIN_HOST` are also the only host names the backend
   accepts (anything else gets `host_not_allowed`): the main listener under the tailnet name,
   the local-admin listener under its LAN name. The local-admin listener stays LAN-only
   (`HEALTH_ADMIN_ALLOW_CIDRS`, private ranges, not the tailnet). Both listeners share one
   certificate, so with the Tailscale certificate the browser warns on the LAN name, as it does
   with the self-signed one.
3. Give each account a role (the allowlist only lets them sign in; without a principal they
   get "no access"), then recreate the front door so it picks up `.env`:

   ```sh
   # host
   docker compose run --rm tools access grant you@example.com --role admin
   docker compose run --rm tools access grant partner@example.com --role user --subject default
   docker compose up -d
   ```

Sign in at `https://HOST.TAILNET.ts.net:HEALTH_HTTPS_PORT/` from a device in the tailnet, on Wi-Fi
or mobile data. A role change applies within 30 seconds; `access revoke EMAIL` disables an
account (kept for the audit). oauth2-proxy reads its secret files only at start: after
changing one, `docker compose restart oauth2-proxy`.

### 7.4 Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Google: "Error 400: redirect_uri_mismatch" | The redirect URI in the client differs from the URL used (name, port, `https`). Fix it in Clients, wait a few minutes. |
| Google: "Access blocked … has not completed the Google verification process" | The account is not a test user (Audience). |
| 500 at `/oauth2/callback` | Google refused the token exchange: the client secret file has a trailing newline, quotes or `\r`, or belongs to another client. Rewrite it with `printf '%s'`, `docker compose restart oauth2-proxy`, retry in a private window. |
| 403 from oauth2-proxy after Google | The account is not in `oauth2_allowed_emails` (exact spelling, lower case). |
| Signed in, "no access" | No role in Health Assist: `access grant`. |
| Connection refused or times out | The device is not in the tailnet, or its address is outside `HEALTH_HTTPS_ALLOW_CIDRS`. |
| Certificate warning | The name used is not `HOST.TAILNET.ts.net` (expected on the local-admin LAN name), or the certificate expired (renew, §7.1). |
| `{"error":"host_not_allowed"}` | The name used is neither `HEALTH_PUBLIC_HOST` nor `HEALTH_ADMIN_HOST`. |

oauth2-proxy logs no request or account details by design; to see the error of a failing
callback, look at `docker compose logs oauth2-proxy` right after it, and check the steps above
before changing any logging.

### 7.5 Phone device sync (PulsHealth)

Apple Health data (heart rate, sleep, weight, steps, energy, …, written there by Huawei Health,
scale apps and the phone) reaches Health Assist through the PulsHealth app and the
`device-ingest` service ([components/device-ingest.md](components/device-ingest.md)). The phone
uploads over Tailscale to a separate proxy listener; nothing new is exposed to the LAN beyond
that listener's allowlist. The job worker imports the stored batches
into wellbeing data.

1. The Tailscale certificate of §7.1 (the phone checks it). In `.env`:

   ```sh
   HEALTH_DEVICE_SYNC=on
   HEALTH_DEVICE_SYNC_BIND=100.x.y.z           # the host's Tailscale address (tailscale ip -4), or 0.0.0.0
                                               # (a Tailscale address must be up when Docker starts)
   HEALTH_DEVICE_SYNC_PORT=8445                # published by the proxy
   HEALTH_DEVICE_SYNC_ALLOW_CIDRS=all          # or 100.64.0.0/10 (tailnet only) where the proxy sees
                                               # client addresses (Linux; not Docker Desktop)
   COMPOSE_PROFILES=device-sync                # with others: google,agent,device-sync
   ```

2. Coming from the proof of concept ([spec/apple-health-sync.md](spec/apple-health-sync.md) §4)?
   Free its port first: `sudo tailscale serve --https=8445 off` and `docker rm -f
   ha-pulshealth-poc` (its archive in `private/device-inbox/` stays; import it in step 5).
3. Apply it. The first time this needs the bootstrap (new login `health_device_ingest` and its
   secret `postgres_device_ingest_password`, §10); later a plain `docker compose up -d`:

   ```sh
   # host
   bash src/scripts/bootstrap.sh
   docker compose up -d
   curl -fsS https://HOST.TAILNET.ts.net:8445/healthz    # {"ok": true}
   ```

4. In the web app, Admin › Device sync: save the public URL `https://HOST.TAILNET.ts.net:8445`
   and the tier (`free` unless PulsHealth Pro is bought), then **Add phone** with the subject
   and a label. The pairing code appears once: scan the QR code in PulsHealth (Scan Pairing
   Code), or open the link on the phone, then use the app's Test Connection. Lost the code or
   a new phone: **New token**. A phone that should stop: **Revoke**.
5. With VPN On Demand (§7.1 step 3) iOS starts Tailscale for each upload to the `ts.net` name.
   The phone column "Last seen" and the batch count in Admin › Device sync show uploads.

6. Batches the proof-of-concept receiver archived as files (`private/device-inbox/pulshealth/<user-id>/`)
   are stored for a connection without asking the phone to resend:

   ```sh
   # host: <id> is the connection's id in Admin › Device sync
   docker compose run --rm -v "$PWD/private/device-inbox/pulshealth:/archive:ro" tools \
     device-sync import-archive --dir /archive/<user-id> --connection <id>
   ```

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
docker compose exec hermes hermes cron create "every 1m" "Work through pending intake draft requests." \
    --name intake-drafting --skill intake-drafting --monitor-script intake_pending.py \
    --deliver telegram:<chat id>
docker compose exec hermes hermes cron list
```

`<chat id>` is your own Telegram user id (the private chat with the bot), not the bot's id
(the number before the colon in the bot token): `TELEGRAM_ALLOWED_USERS` in `/opt/data/.env`
lists it. Fix a job with `hermes cron edit <job id> --deliver telegram:<chat id>`.

Every minute is cheap: each tick runs only the monitor script (one request to the intake
service); the model runs only when the open requests change. A job created earlier with
`every 10m` is changed with `hermes cron edit <job id> --schedule "every 1m"` (`hermes cron list`
shows the id).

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
docker compose stop worker                    # the old version must not work on the new schema
docker compose run --rm tools db migrate      # applies new numbered schema files
docker compose up -d                          # recreates only services whose image or settings changed
docker compose run --rm tools db status
```

Instead of building, the host can pull the image that GitHub built from `main` after every suite
passed (`.github/workflows/tests.yml`). Set it once in `.env`; the checkout is still needed for the
Compose, nginx and Hermes files, so use the image of the commit that is checked out:

```sh
# host: .env   (OWNER/REPOSITORY in lower case; sha-<first 12 characters of the commit>, or main)
HEALTH_IMAGE=ghcr.io/OWNER/REPOSITORY:main
# host: update
git pull
docker compose pull web
docker compose stop worker
docker compose run --rm tools db migrate
docker compose up -d --no-build
```

Take a backup before migrating. `docker compose up -d` leaves unchanged services running; a
changed image recreates `web`, `agent-api`, `intake` and `worker` (seconds of downtime).

An update that adds a database login or a secret (for example the `intake` service with
`health_intake_agent` and `medical_intake_token`, or `device-ingest` with `health_device_ingest`) needs the bootstrap once instead of the plain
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
