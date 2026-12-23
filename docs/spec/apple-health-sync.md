# Spec: Apple Health sync through PulsHealth

Status: planned, nothing implemented. Proof of concept first, then full sync. Backlog items:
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

A setting selects the tier; the app enforces its own limits, so the setting only tells the
server which types to expect. Switching needs no migration.

| Tier | PulsHealth | Types | History |
|---|---|---|---|
| `free` | Free | 5, chosen in the app: blood pressure, heart rate, SpO₂, sleep, weight (drop weight if systolic and diastolic count as two) | last 30 days |
| `full` | Pro | every type in [../reference/wellbeing.md](../reference/wellbeing.md) §2.2 plus activity | from the last Huawei export date (no backfill of exported periods) |

A type outside the tier is reported as "not synced", never as missing data.

## 3. Transport

The host has a dynamic address and no public DNS; only the web frontend is exposed, and only
inside the tailnet ([../deployment-local.md](../deployment-local.md) §7.1). The sync uses the
same tailnet.

| Rule | Detail |
|---|---|
| HTTPS | Required. The app accepts plain `http` only for LAN addresses (`localhost`, `*.local`, `10.x`, `172.16–31.x`, `192.168.x`, `169.254.x`); Tailscale's `100.x` is not one of them. The `HOST.TAILNET.ts.net` certificate covers it. |
| Listener | `device-ingest` publishes its port on `127.0.0.1` only. It is not behind the Google sign-in: the app sends `Authorization: Bearer <token>`, which the receiver checks. |
| Proof of concept | `tailscale serve --bg --https=INGEST_TLS_PORT http://127.0.0.1:INGEST_PORT` on the host. Never `tailscale funnel` (public). |
| Full sync | A dedicated proxy listener (same certificate, no sign-in, only `/v1/` paths) so the route is part of Compose and the deployment test; decide when implementing. |
| Access | Bearer token per person, read from a file, bound to one subject (`X-User-ID` must match, else 403). Optionally a tailnet access rule limiting the port to the household's devices. |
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
