# Spec: Apple Health sync through PulsHealth

Status: proof of concept done (§4, §6); the ingest service, pairing in Admin › Device sync and
batch storage (§7, [../components/device-ingest.md](../components/device-ingest.md)) and the
import into wellbeing data (§8) are implemented. Backlog items:
"Apple Health sync via PulsHealth: proof of concept", "… transport over Tailscale", "… full
sync", "Device data from several channels", "Device data storage size"
([../backlog.md](../backlog.md)).

## 1. Goal

Current wellbeing device data without manual exports. Huawei Health on the iPhone writes blood
pressure, SpO₂, heart rate, sleep with stages, weight and activity into Apple Health; other
apps (for example a scale app) write there too. The PulsHealth iOS app (Apache-2.0, App Store,
used unmodified) reads Apple Health and uploads to a server we run. Huawei exports stay the
source of history up to their export date.

```
Huawei Health ─┐
scale app ─────┼─> Apple Health ─> PulsHealth app ──HTTPS over the tailnet──> device-ingest ─> PostgreSQL
other apps ────┘                                   (*.ts.net, bearer token)
```

## 2. Tiers

A setting (Admin › Device sync) selects the tier; the app enforces its own limits, so the
setting only decides which types a new pairing code asks for and which the server expects. Switching needs no migration.

| Tier | PulsHealth | Types | History |
|---|---|---|---|
| `free` | Free | 5: heart rate, sleep, weight, steps, active energy (§4) | last 30 days |
| `full` | Pro | every type in [../reference/wellbeing.md](../reference/wellbeing.md) §2.2 plus activity | from the last Huawei export date (no backfill of exported periods) |

A type outside the tier is reported as "not synced", never as missing data.

## 3. Transport

The host has a dynamic address and no public DNS; only the web frontend is exposed, and only
inside the tailnet ([../deployment-local.md](../deployment-local.md) §7.1). The sync uses the
same tailnet.

| Rule | Detail |
|---|---|
| HTTPS | Required. The app accepts plain `http` only for LAN addresses (`localhost`, `*.local`, `10.x`, `172.16–31.x`, `192.168.x`, `169.254.x`); Tailscale's `100.x` is not one of them. The `HOST.TAILNET.ts.net` certificate covers it. |
| Listener | A dedicated proxy listener (`HEALTH_DEVICE_SYNC=on`, port 8445, same certificate, no sign-in, only `/healthz` and `/v1/` paths) forwards to `device-ingest`, which publishes no port. The app sends `Authorization: Bearer <token>`, which the service checks. |
| Proof of concept | `tailscale serve --bg --https=INGEST_TLS_PORT http://127.0.0.1:INGEST_PORT` on the host. Never `tailscale funnel` (public). |
| Access | One connection per phone, made in Admin › Device sync and bound to one subject: a random user id and token (only its SHA-256 stored; `X-User-ID` must match, else 403). Optionally the listener's CIDR allowlist or a tailnet access rule limiting the port to the household's devices. |
| Offline phone | Uploads fail and the app retries on later wakes; Apple Health keeps the data. The receiver is idempotent (batch ID and hash, sample UUID). On the free tier data older than 30 days is no longer sent. |

Host names, tailnet names and tokens stay in `private/`.

## 4. Proof of concept

Code: `poc/pulshealth/receiver.py` (stdlib only, passes PulsHealth's protocol smoke test) and
`poc/pulshealth/summarize.py`. Tests: `bash tests/poc/run_pulshealth_poc_test.sh`. The receiver
validates each upload and archives it verbatim, nothing more: the app treats any 2xx as stored
for good and does not send that data again, so the archive is what the real importer replays
later. Keep it until then.

Free-tier types: heart rate, sleep, weight, steps, active energy (Move), as raw samples. They
cover body, activity and sleep data. Steps and weight are where several sources are most
likely to overlap: the iPhone counts steps itself, and a scale app and Huawei Health may both
write the same weigh-in. Blood pressure (two separate, unlinked types, systolic and diastolic,
measured irregularly) and SpO₂ wait for the full sync.

### 4.1 Host

Placeholders: `HOST.TAILNET.ts.net` as in [../deployment-local.md](../deployment-local.md) §7,
ports `8450` (receiver, loopback only) and `8445` (tailnet HTTPS). Data and secrets go under
`private/` only.

```sh
# host, repository root: token, user id, archive directory
mkdir -p private/secrets private/device-inbox/pulshealth
openssl rand -hex 32 > private/secrets/pulshealth_poc_token
uuidgen | tr 'A-Z' 'a-z' > private/secrets/pulshealth_poc_user_id
chmod 600 private/secrets/pulshealth_poc_token private/secrets/pulshealth_poc_user_id

# receiver in a throwaway container, published on 127.0.0.1 only
docker run -d --name ha-pulshealth-poc --restart unless-stopped \
  --user "$(id -u):$(id -g)" --read-only -e PYTHONDONTWRITEBYTECODE=1 \
  -p 127.0.0.1:8450:8450 \
  -v "$PWD/poc/pulshealth:/poc:ro" \
  -v "$PWD/private/secrets/pulshealth_poc_token:/run/secrets/token:ro" \
  -v "$PWD/private/device-inbox/pulshealth:/archive" \
  python:3.13-slim python -I /poc/receiver.py --listen 0.0.0.0 --port 8450 \
    --token-file /run/secrets/token --archive-dir /archive \
    --user-id "$(cat private/secrets/pulshealth_poc_user_id)"
curl -s http://127.0.0.1:8450/healthz                      # {"ok": true}

# tailnet-only HTTPS in front of it (never `tailscale funnel`)
tailscale serve status                                      # check 8445 is free
sudo tailscale serve --bg --https=8445 http://127.0.0.1:8450
```

### 4.2 Phone

1. Tailscale VPN On Demand with the `*.ts.net` trigger
   ([../deployment-local.md](../deployment-local.md) §7.1 step 3).
2. Safari: `https://HOST.TAILNET.ts.net:8445/healthz` shows `{"ok": true}`. With Tailscale off
   beforehand, this also shows whether the trigger starts it.
3. Health app › profile › Apps › Huawei Health (and the scale app): the five types are allowed
   to write.
4. PulsHealth › Connections › Add a connection › your own server: Server URL
   `https://HOST.TAILNET.ts.net:8445` (no `/v1/batches`), the token, and the user id from
   `private/secrets/`. Move the token through a password manager or the clipboard of your own
   devices, never chat or email. Test the connection.
5. Choose types: the five above, raw samples (not aggregates). Apply & Start Sync, and keep
   the app open and the phone unlocked until the first 30-day pass finishes (Apple Health
   cannot be read while the phone is locked).

### 4.3 Watching and ending

```sh
# host
docker logs -f ha-pulshealth-poc          # one line per batch: reason, wake trigger, counts per type
docker run --rm --user "$(id -u):$(id -g)" -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD/poc/pulshealth:/poc:ro" -v "$PWD/private/device-inbox/pulshealth:/archive:ro" \
  python:3.13-slim python -I /poc/summarize.py /archive
```

The summary prints counts, sources, devices, units, metadata keys, time zones, sleep stage
codes, time covered by more than one source, blood pressure pairing and upload times, never
measured values. Stop with
`docker rm -f ha-pulshealth-poc` and `sudo tailscale serve --https=8445 off`; keep
`private/device-inbox/pulshealth/`.

## 5. What the proof of concept must answer

| Question | How |
|---|---|
| Does a background upload trigger VPN On Demand? | Leave Tailscale off for a day; summary "wake triggers" and "background uploads by UTC hour" |
| Do several sources write the same steps, energy or weight? How much do they overlap? | Summary "sources", "instants with samples from more than one source", "time covered by more than one source" |
| Do Huawei sleep stages map losslessly? | Summary "stage codes"; compare a few nights with Huawei Health |
| Which source app ID and device does Huawei Health use? | Summary "sources", "devices" |
| How finely are steps and energy chunked? | Summary "per day avg / max" |
| Are time zones present? | Summary "time zone context" |
| Samples per type and day | Summary "per day avg / max", for the storage estimate |
| Blood pressure pairing (full sync) | Not linked in the protocol; summary "blood pressure pairing by (source, start, end)" checks pairing by time once the types are synced |

## 6. Findings (first backfill, December 2026)

30 days, five types, about 1,150 samples per day (active energy about 560, heart rate about
340, steps about 200, sleep about 40 intervals per night, weight about one every few days).

| Finding | Consequence for the design |
|---|---|
| Huawei Health writes as `com.aspiegel.health` ("HUAWEI Health: Europe"), the scale app as its own bundle; every sample of both carries `HKMetadataKeySyncIdentifier` and `HKMetadataKeySyncVersion` | Apple Health replaces a sample with the same source and sync identifier and a higher version: the old UUID is deleted, a new one written. Identity of a measurement is (source bundle, sample type, sync identifier): the scale app reuses one identifier for the weight, body fat and BMI of a weigh-in; the highest version wins; the Apple Health UUID is not stable. The backfill carried many deletions of samples never received (earlier replacements) |
| Huawei samples have no device | Series and stream mapping key on the source bundle; rows without a device must be kept (backlog "Keep rows without device or source") |
| The iPhone writes steps and active energy as `com.apple.health.<device uuid>`; its source name contains the owner's name | Stream mapping needs a pattern rule for the iPhone; source names are personal data (never in fixtures or logs beyond the host) |
| Steps and active energy overlap in time between iPhone and Huawei (about 16 % and 9 % of the covered time) | Never sum across streams. Decided: the watch (Huawei Health) wins every day it has data; the iPhone only fills a day without watch data, marked as fallback; never mixed within a day |
| Weight from the scale app and from Huawei Health, no identical instants | Decided: the scale app (writing to Apple Health) is the only weight source; weight is no longer added to Huawei Health, so there are no duplicates |
| Sleep: stage codes core, deep, REM, awake only; intervals 1–107 min | Apple "core" ↔ Huawei "light" as a recorded mapping, not a rename |
| Time zone context is always the phone's zone at sync time (`device_current`) | Treat as assumed: `offset_assumed` on derived rows |
| All backfill uploads ran as `backgroundContinued` after a foreground start | Background delivery with Tailscale off still to be tested |

## 7. Ingest service

Implemented after the proof of concept; operator steps in
[../deployment-local.md](../deployment-local.md) §7.5.

| Part | Decision |
|---|---|
| Pairing | Admin › Device sync makes a connection (subject, label) with a random user id and a 256-bit token and shows the PulsHealth pairing code `puls://pair?url=…&token=…&user=…&types=…` once, as a QR code (the app's Scan Pairing Code), a link and copyable values. The types are the tier's. "New token" re-pairs; "Revoke" stops a phone |
| Storage | `device_sync.batches`: each non-empty batch verbatim (gzip) with header facts and per-type counts, unique per connection and batch id, committed before the 200. Carried in bundles and backups |
| Login | `health_device_ingest` may only call `device_sync.authenticate` and `store_batch` |
| Proof-of-concept archive | `device-sync import-archive` stores the archived files for a connection, so the phone need not resend |
| Next | Import into wellbeing data (§8) |

## 8. Import into wellbeing data

Rules: [../reference/wellbeing.md](../reference/wellbeing.md) §2.4, §4.1, §4.8, §7.3.

| Decision | Detail |
|---|---|
| Where | The job worker, when no job is queued (no job records); `device-sync import` runs it at once |
| Model | One source file per batch, one source record per sample, one wellbeing observation per mapped sample (`apple_health_sync`), so the existing derivations (sleep, weight, heart rate, SpO₂) apply unchanged |
| Identity | (source app, sample type, sync identifier); the highest sync version stays preferred; deletions and replaced versions are kept, not preferred |
| Sleep | Huawei writes stages only: sessions built from stages (gap < 60 min), flag `sessions_from_stages`; core → light, REM → dream |
| Activity | Steps, active energy, exercise time summed per hour and day per (device, source app); the iPhone's own counts rank last in the auto series, so the watch wins every day it has data |
| Reliability | Migration 016: days to rebuild are recorded with the import; bad batches are skipped, not retried forever ([../reference/wellbeing.md](../reference/wellbeing.md) §2.4) |
| Blood pressure | The separate systolic and diastolic samples are paired by source app, device, start and end when readings are derived (`bp-v3`, migration 017) |
| Workouts | Type, active time, energy and distance from the workout sample; pulse from the ordinary heart-rate samples, as Huawei Health sends none (migration 019). GPS routes are discarded at ingest. Exercise time is not requested: other apps cannot write it |
| Not yet | Lean body mass; an admin mapping of streams (backlog "Device data from several channels") |
