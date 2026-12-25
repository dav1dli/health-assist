# Device Ingest

Receives Apple Health data that the PulsHealth app on a phone uploads, and keeps every batch as
it arrived, except for GPS routes. Design: [../spec/apple-health-sync.md](../spec/apple-health-sync.md).
The job worker imports the stored batches into wellbeing data
([../reference/wellbeing.md](../reference/wellbeing.md) §2.4).

## 1. Responsibility

- Accept the Puls Sync Protocol v1 (`POST /v1/batches`, `GET /v1/capabilities`) from phones
  paired in Admin › Device sync, authenticated by the bearer token and `X-User-ID` of their
  connection.
- Validate the framing of each batch, store it verbatim (gzip body, header facts, per-type
  sample counts) and commit it before answering 200, as the app treats any 2xx as stored for
  good and never resends.
- Discard the GPS routes of workouts before storing: the `route` lines are removed and the
  header's `routeCount` becomes 0, every other line stays as sent. Nothing uses them, and they show
  where a person lives. A batch that held nothing else is answered 200 and not stored; the app
  does not send it again, so a discarded route cannot be recovered here.
- Nothing else: it cannot read connections, tokens, batches or any other schema; it never logs
  values, tokens or user ids.

## 2. Pairing (Admin › Device sync)

| Step | Where | Result |
|---|---|---|
| Public URL and tier | Settings card | `device_sync.settings`: the base URL phones upload to (https, or http only for a local-network host) and the tier `free` (5 types) or `full` |
| Add phone | Subject and label | `device_sync.connections` row with a new random user id (UUID) and a token of 43 URL-safe characters; only the token's SHA-256 and its last four characters are stored |
| Pairing code | Dialog, shown once | `puls://pair?url=…&token=…&user=…&types=…` (every value percent-encoded) as a QR code, an "Open in PulsHealth" link and copyable values. In the app: Scan Pairing Code |
| New token | Phones table | Same user id, new token; the old token stops at once. Use it when the code was lost or to re-pair a phone |
| Revoke | Phones table | The phone is refused (401) from then on; its batches stay |

The tier only changes the types a new pairing code asks for: PulsHealth decides what it sends, and
every valid batch is accepted whatever the tier. On the free tier the app sends
the last 30 days and at most five types; the full tier needs PulsHealth Pro.

## 3. Interfaces

| Method + path | Auth | Answer |
|---|---|---|
| `GET /healthz` | none | `{"ok": true}` |
| `GET /v1/capabilities` | bearer + `X-User-ID` | `{"protocolVersions": [1], "features": ["batches"], …}`: the app's Test Connection |
| `POST /v1/batches` | bearer + `X-User-ID` | 200 stored (or already stored: same batch id); 400 malformed or unsupported version (fixed body `{"error": "unsupported protocol version", "supportedVersions": [1]}`); 401 unknown or revoked token; 403 user id of another connection; 413 too large; 503 database unavailable (the app retries) |

Order of checks for a batch: protocol version header, token and user id (in the database), then
the body. A header-only batch (the app's connection probe) is answered 200 and not stored.
Limits: 64 MiB compressed (nginx and the service), 128 MiB decoded, 100 000 lines per kind and
200 000 in total.

## 4. Deployment

| Part | Setting |
|---|---|
| Service | `device-ingest` (profile `device-sync`), `health-assist device-sync serve` on port 8450, networks `database` and `proxy` |
| Proxy listener | `HEALTH_DEVICE_SYNC=on` renders `containers/nginx/device-sync.conf.template`: TLS on 8445 (`HEALTH_DEVICE_SYNC_BIND`, `HEALTH_DEVICE_SYNC_PORT`), client allowlist `HEALTH_DEVICE_SYNC_ALLOW_CIDRS`, only `/healthz`, `/v1/capabilities` and `/v1/batches` are forwarded; cookies and forwarding headers are dropped |
| Database login | `health_device_ingest` (`postgres_device_ingest_password`), 30 s statement timeout; EXECUTE on `device_sync.authenticate` and `store_batch` only |
| Transport | Tailscale: the phone reaches `https://HOST.TAILNET.ts.net:8445` (the certificate of the main listener) |

Steps: [../deployment-local.md](../deployment-local.md) §7.5.

## 5. Data

`device_sync` schema (014), see [../reference/data-model.md](../reference/data-model.md):
`settings`, `connections`, `connection_events` (created, token regenerated, revoked) and
`batches` (unique per connection and batch id). Bundles and backups carry all four tables; the
web login reads connections without token hashes and batches without bodies.

## 6. A phone that stops sending

A paired phone without an upload for two days (`QUIET_DAYS` in `device_sync/admin.py`) is named in a
warning on its subject's Overview and in Admin › Operations. Before the first upload the time counts
from the pairing; a connection test is not an upload; a revoked phone is not reported. Usual causes:
Tailscale is off, PulsHealth was not opened for long, or the app may not run in the background.

## 7. Limits

- The import runs in the job worker, not here; Admin › Device sync shows imported, waiting
  and not importable batches per phone.
- No per-connection rate limit beyond the request size and the app's own pacing.
- PulsHealth's identity of a sample is the HealthKit UUID; deduplication across sources will use
  `HKMetadataKeySyncIdentifier` (see the spec, §6).
