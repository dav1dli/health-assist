# Migration from the Legacy App (temporary)

This runbook moves the data from the legacy deployment to Health Assist. Delete this file
once the cutover is complete and the legacy app is shut down.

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
| Bundle | Password-protected (AES-256) ZIP with the database contents, evidence files and secrets; see [spec/bundle.md](spec/bundle.md) |

## Steps

| # | Step | Where | Status |
|---|---|---|---|
| 0 | Remove leftover rehearsal databases, volumes and old dumps; take a fresh dump | Legacy host | done |
| 1 | Create the bundle password file (same passphrase on both hosts) | Both | done |
| 2 | Export the bundle (read-only) | Legacy host | |
| 3 | Copy the bundle to the workstation, then delete it on the legacy host | Both | |
| 4 | Verify the bundle | Workstation | |
| 5 | Create a local baseline database and load the bundle | Workstation | |
| 6 | Rebuild the derived wellbeing stats | Workstation | after the port |
| 7 | Run and check the new app locally | Workstation | after the port |
| 8 | Set up the target host from a fresh bundle | Target host | |
| 9 | Cut over: stop the legacy app; keep its volume and last dump until the new setup is accepted | Legacy host | |
| 10 | Delete this file | Repo | |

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

### 2–5. Export, copy, verify, load

The exact commands are added here once the bundle tooling is merged. In outline:

1. On the legacy host, run `health_assist.bundle export-legacy` inside the legacy tools
   container. It reads the database as its schema owner in one `REPEATABLE READ READ ONLY`
   transaction and writes `private/bundles/legacy-<timestamp>.zip`.
2. `scp` the bundle to `health-assist/private/bundles/` on the workstation and delete it
   on the legacy host.
3. Run `health_assist.bundle verify` on the workstation.
4. Start a local PostgreSQL with `src/db/roles.sql` and `src/db/schema/001_baseline.sql`,
   then run `health_assist.bundle load`. Row counts must match the manifest.

### 9. Cutover

Only after step 7 (and step 8 if a different host is used) is accepted:

1. Take a final export (step 2) so no late changes are lost, and load it into the new setup.
2. Stop the legacy services with `docker compose stop` in the legacy checkout. Do not
   delete its volumes.
3. Keep the legacy volume and the last legacy dump until the new setup has run without
   problems for an agreed period. Then remove them deliberately.
