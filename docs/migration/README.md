# Migration from the Legacy App (temporary)

**Temporary.** This runbook moves the data from the legacy deployment to Health Assist. Delete
this directory (with [legacy-mapping.md](legacy-mapping.md)) once the cutover is complete and
the legacy app is shut down.

## Principles

- **The legacy database is only read.** The export uses one read-only transaction (a
  consistent snapshot). The legacy app keeps running unchanged until the final cutover.
- **New work happens locally first.** The new app is built and checked against a separate
  local database. A target host is set up only after it works locally.
- **The legacy app is shut down last,** and only after the new setup has been checked.
- Data leaves the legacy host only inside the encrypted bundle. Plaintext never touches disk.

| Term | Meaning |
|---|---|
| Legacy host | The machine running the legacy app (Docker Compose checkout `~/health-assistant`) |
| Workstation | The development machine with the `health-assist` checkout |
| Bundle | Password-protected (AES-256) ZIP with the database contents, evidence files and secrets; see [reference/bundle.md](../reference/bundle.md) |

## Steps

| # | Step | Where | Status |
|---|---|---|---|
| 0 | Remove leftover rehearsal databases, volumes and old dumps; take a fresh dump | Legacy host | done |
| 1 | Create the bundle password file (same passphrase on both hosts) | Both | done |
| 2 | Export the bundle (read-only) | Legacy host | done |
| 3 | Copy the bundle to the workstation, then delete it on the legacy host | Both | done |
| 4 | Verify the bundle | Workstation | done |
| 5 | Create a local baseline database and load the bundle | Workstation | done |
| 6 | Rebuild the derived wellbeing stats (`health-assist stats refresh`, about 15 min for full history) | Workstation | done |
| 7 | Run and check the new app locally | Workstation | done |
| 8 | Set up the target host from a fresh bundle: `bash src/scripts/bootstrap.sh --bundle … --password-file …` ([deployment-local.md](../deployment-local.md) §5); move Hermes (below); replace a slow carried htpasswd (below) | Target host | done |
| 9 | Cut over: stop the legacy app (`docker compose --profile '*' stop`); keep its volumes and last dump until the new setup is accepted | Legacy host | done (volumes kept) |
| 10 | After the acceptance period: remove the legacy containers, volumes and checkout; delete this file, `legacy-mapping.md` and the legacy exporter | Both | |

### 1. Password file

```sh
# Workstation
mkdir -p ~/Documents/projects/health-assist/private/secrets
( umask 077; read -rs "p?Bundle password: " && printf '%s' "$p" > ~/Documents/projects/health-assist/private/secrets/bundle-password ); echo

# Legacy host (prompts there over ssh)
ssh -t <legacy-host> 'mkdir -p ~/health-assistant/private/secrets && ( umask 077; read -rsp "Bundle password: " p && printf "%s" "$p" > ~/health-assistant/private/secrets/bundle-password ); echo'
```

Use a passphrase of 16 or more characters. Anyone holding a copy of the bundle can attack
the password offline.

### 2. Export (legacy host, read-only)

Runs inside the legacy `tools` image, which already has `psycopg` and `pyzipper`. The
bundle code is copied next to the legacy checkout; the migrator password is unwrapped from
the legacy JSON secret into the container's in-memory `/tmp` only.

```sh
# Workstation: ship the (public) bundle code
ssh <legacy-host> 'mkdir -p ~/health-assist-export'
rsync -a --delete --exclude __pycache__ src/backend/ <legacy-host>:health-assist-export/backend/

# Legacy host
cd ~/health-assistant && install -d -m 700 private/bundles
ts=$(date -u +%Y%m%dT%H%M%SZ)
docker compose run --rm --no-deps -T -u "$(id -u):$(id -g)" \
  -v "$HOME/health-assist-export/backend:/opt/ha:ro" -v "$HOME/health-assistant/private/bundles:/out" \
  -v "$HOME/health-assistant/private/secrets:/legacy-secrets:ro" -e PYTHONPATH=/opt/ha:/app \
  --entrypoint sh tools -c "umask 077
    python -c 'from app.secret_json import read_secret; print(read_secret(\"/run/secrets/postgres_migrator_password\", \"postgres_migrator_password\"))' > /tmp/pw &&
    python -m health_assist.bundle export-legacy --pg-host postgres --pg-dbname health_assistant \
      --pg-user health_migrator --pg-password-file /tmp/pw --documents /data --secrets /legacy-secrets \
      --secret medical_api_token.json medical_intake_token.json reviewer-ui.crt reviewer-ui.key reviewer-ui.htpasswd \
      --password-file /legacy-secrets/bundle-password --output /out/legacy-$ts.zip; rc=\$?; rm -f /tmp/pw; exit \$rc"
```

A preflight checks every row against the baseline rules before anything is written. Takes
about 3–4 minutes; the bundle is about 380 MB.

### 3. Copy, compare, delete

```sh
B=legacy-<timestamp>.zip; D=private/bundles; install -d -m 700 $D
scp <legacy-host>:health-assistant/private/bundles/$B $D/ && chmod 600 $D/$B
shasum -a 256 $D/$B; ssh <legacy-host> "sha256sum ~/health-assistant/private/bundles/$B"   # must match
ssh <legacy-host> "rm ~/health-assistant/private/bundles/$B"
```

### 4. Verify (workstation)

```sh
docker run --rm -v "$PWD/src/backend:/opt/ha:ro" -v "$PWD/private/bundles:/b:ro" \
  -v "$PWD/private/secrets/bundle-password:/pw:ro" -e PYTHONPATH=/opt/ha python:3.13-slim sh -c \
  "pip install -q psycopg[binary] pyzipper && python -m health_assist.bundle verify --bundle /b/$B --password-file /pw"
```

### 5. Local database and load (workstation)

Generates fresh passwords for the new logins, starts PostgreSQL in the named volume
`ha-dev-pgdata` on `127.0.0.1:55433`, applies roles and the baseline, then loads.

```sh
S=private/secrets/db; install -d -m 700 $S
for r in admin migrator agent web_read web_write stats_writer; do f=$S/postgres_${r}_password
  [ -e $f ] || ( umask 077; openssl rand -base64 33 | tr -d '/+=\n' > $f ); done
docker network create ha-dev
docker run -d --name ha-dev-db --network ha-dev --restart unless-stopped -p 127.0.0.1:55433:5432 \
  -e POSTGRES_DB=health_assist -e POSTGRES_PASSWORD_FILE=/run/health-postgres-secrets/postgres_admin_password \
  -v ha-dev-pgdata:/var/lib/postgresql/data -v "$PWD/$S:/run/health-postgres-secrets:ro" -v "$PWD/src/db:/db:ro" \
  postgres:17-bookworm
docker exec ha-dev-db psql -U postgres -d health_assist -v ON_ERROR_STOP=1 -f /db/roles.sql
# baseline as health_migrator, recorded in health.schema_migrations (the migration runner will do this later)
sha=$(shasum -a 256 src/db/schema/001_baseline.sql | cut -c1-64)
printf "BEGIN;\nSET ROLE health_migrator;\n\\\\i /db/schema/001_baseline.sql\nINSERT INTO health.schema_migrations(version,sha256) VALUES ('001_baseline','%s');\nCOMMIT;\n" "$sha" \
  | docker exec -i ha-dev-db psql -U postgres -d health_assist -v ON_ERROR_STOP=1 -q
# load the bundle
docker run --rm --network ha-dev -v "$PWD/src/backend:/opt/ha:ro" -v "$PWD/private/bundles:/b:ro" \
  -v "$PWD/private/secrets/bundle-password:/pw:ro" -v "$PWD/$S/postgres_migrator_password:/dbpw:ro" \
  -v "$PWD/private:/out" -e PYTHONPATH=/opt/ha python:3.13-slim sh -c \
  "pip install -q psycopg[binary] pyzipper && python -m health_assist.bundle load --bundle /b/$B --password-file /pw \
   --pg-host ha-dev-db --pg-dbname health_assist --pg-user health_migrator --pg-password-file /dbpw \
   --files-out /out/documents --secrets-out /out/secrets/legacy"
```

Load takes about 5–6 minutes. Check: row counts of `health.observations`,
`source_records`, `observation_sources`, `source_files`, `documents` and
`intake.documents` equal the legacy database. `health.exact_observations` is expected to
be smaller, because clinical `estimated` values are no longer pooled.

### 9. Cutover

Only after step 7 (and step 8 if a different host is used) is accepted:

1. Take a final export (step 2) so no late changes are lost, and load it into the new setup.
2. Stop the legacy services with `docker compose stop` in the legacy checkout. Do not
   delete its volumes.
3. Keep the legacy volume and the last legacy dump until the new setup has run without
   problems for an agreed period. Then remove them deliberately.

## Moving Hermes from the legacy app

Done on the target host while both stacks run side by side:

```sh
# legacy checkout: stop the old Hermes (its volume is kept)
docker compose stop hermes
# new checkout: create the new Hermes volume, then copy the old home into it
docker compose --profile agent create hermes
docker run --rm --log-driver none --network none \
  -v <legacy-project>_hermes_home:/from:ro -v health-assist_hermes_home:/to \
  alpine sh -c 'cp -a /from/. /to/'
```

Then, in the copy only:

1. Nothing to remove for the intake plugin: the new stack mounts its own `medical-intake` plugin
   (rewritten for the intake service) and `hermes-register` keeps it in `plugins.enabled`.
2. Remove the empty mount-point folders the legacy bind mounts left behind
   (`plugins/medical-intake`, `skills/document-intake`, and the two reviewed skill folders,
   which the new stack mounts again).
3. `COMPOSE_PROFILES=agent` in `.env`, then
   `docker compose --profile agent-setup run --rm hermes-register` (points `medical` at
   `agent-api:8000`; the agent token was carried in the bundle) and `docker compose up -d hermes`.
4. Remove the legacy intake MCP server:
   `docker compose exec -u 10000 hermes hermes mcp remove medical_intake`, then
   `docker compose restart hermes`.
5. Check: `docker compose exec hermes hermes mcp test medical` (9 tools),
   `docker compose exec -u 10000 hermes python3 /opt/health-assist/check_skills.py`, the log
   shows "Connected to Telegram", and a Telegram question is answered from the record.

## Slow carried htpasswd

A legacy local-admin htpasswd may use bcrypt with a high cost. nginx checks the password on
every request, so each page load waits seconds. `secrets status` reports it as
"slow bcrypt". Replace it (asks twice; the old file is kept as `.previous-<time>`):

```sh
# target host, new checkout
docker compose run --rm tools secrets set-admin-password
docker compose restart proxy
```
