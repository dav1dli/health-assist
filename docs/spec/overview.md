# System Overview

Health Assist is a self-hosted health record for one household: one or more
subjects (people), with the deploying person as the default subject. It keeps two
kinds of evidence apart, clinical documents and device wellbeing data, stores both
in PostgreSQL, and presents them in a web app with dashboards. A Hermes agent is a
plugged-in component that queries the same data through a bounded, read-only tool
interface and offers chat over Telegram.

This file is the entry point to the specification. Details live in:

| File | Scope |
|---|---|
| [data-model.md](data-model.md) | Schemas, tables, database roles, invariants, baseline changes |
| [legacy-mapping.md](legacy-mapping.md) | Table and column mapping from the legacy schema to the baseline, for the bundle exporter |
| [bundle.md](bundle.md) | Encrypted data bundle: format, export/verify/load commands, security properties, carried vs rebuilt data |
| [clinical.md](clinical.md) | Clinical documents: bundle format, import, normalization, assays, deletion, read tools, current intake |
| [wellbeing.md](wellbeing.md) | Device data: import pipelines, per-metric derivation rules, profile, stats refresh |
| [web-app.md](web-app.md) | Web backend and UI: endpoints, screens, menu, roles, identity, startup behaviour |

Sections marked **Target** describe decided changes that the refactor implements.
Sections marked **Proposed** are recommendations still open for decision.

## Principles

- **Subjects.** Every record belongs to a subject. A default subject is created at
  bootstrap and used whenever none is chosen. Users and readers see their own subject;
  admins can see and administer every subject.
- **Evidence, not diagnosis.** Values are stored as reported, with provenance,
  units, qualifiers and reference ranges. Normalization never turns an estimate,
  comment or patient report into a measured clinical value.
- **Two domains.** Every observation is `clinical` or `wellbeing`. They are queried
  through separate functions and endpoints and never pooled; device data is not
  treated as clinically equivalent.
- **Strict clinical, pragmatic wellbeing.** Clinical evidence is never guessed:
  missing timezones, date-only precision and unverified units stay as recorded.
  Wellbeing data favours usability: derived views apply documented defaults (metric
  units, the subject's home timezone, deterministic tie-breaks) instead of discarding
  data. Raw values, raw units and flags are always kept, and every applied default is
  marked so it can be told apart from a source-confirmed value.
- **Data is private.** Code, schema, synthetic fixtures and docs are public. Real
  documents, database contents, secrets, backups and agent state live only in the
  ignored `private/` directory and in password-protected bundles.

## Components

| Component | Target location | Role |
|---|---|---|
| PostgreSQL | `containers/` | Single database; schema in `src/db/` |
| Backend | `src/backend/` | Python package: DB access, clinical and wellbeing logic, CLI, REST and MCP services, web API |
| Web app | `src/web/` | React dashboards (formerly the "reviewer UI") |
| Proxy | `containers/` | Nginx: TLS, authentication, trusted identity headers |
| Google sign-in | `containers/` | oauth2-proxy in front of the web app for Google accounts |
| Medical API | `src/backend/` | Token-authenticated read-only REST and MCP service for the agent |
| Hermes agent | `agent/` | Chat agent (Telegram channel), part of the standard deployment; uses the medical API/MCP tools, bound to a subject |
| Scripts | `src/scripts/`, CLI | `bootstrap.sh` (host); `secrets`, `backup` and `bundle` CLI groups (tools container) |

## Communication Paths

```text
 Browser ──HTTPS──► Nginx proxy ──► web backend ──► PostgreSQL
                     │  ▲                (role per request:
                     │  └─ oauth2-proxy   read-only or writer)
                     │     (Google accounts)
                     └─ local admin: Basic Auth on a separate LAN-only listener

 Telegram ──► Hermes agent ──bearer token (bound to a subject)──► medical API (REST/MCP) ──► PostgreSQL
                    │                                                 (read-only role)
                    └──► configured LLM provider (only egress path)

 Operator shell ──► CLI / scripts (tools container) ──► PostgreSQL (migrator / importer)
```

Network separation (Docker networks):

| Network | Members | Internet |
|---|---|---|
| database | PostgreSQL, backend services, tools | none (internal) |
| proxy (internal) | Nginx, web backend, oauth2-proxy | none |
| ingress | Nginx (published port) | inbound only |
| agent (internal) | Hermes, medical API | none |
| model egress | Hermes | outbound to the LLM provider |

PostgreSQL is published only on the host loopback interface for administration. The
web backend and medical API are never published directly.

## Evidence Domains

| | Clinical | Wellbeing |
|---|---|---|
| Source | Reviewed laboratory reports, body scans, other medical documents | Wearable/scale/phone exports (currently Huawei Health) |
| Volume | Hundreds of observations | Millions of samples |
| Stored as | Observations with provenance to source records and documents | Observations plus derived daily stats tables |
| Read through | Clinical tools, Lab results, Documents | Wellbeing tools, Activity, Sleep, Body dashboards |
| Strictness | Exact as recorded; nothing assumed | Documented defaults applied and marked (see wellbeing.md) |
| Profile input | Shared per-subject profile: birth date, height | Same profile plus activity goals, home timezone |

## Identity and Roles (Target)

Nginx authenticates; the backend authorizes.

- Google accounts sign in through oauth2-proxy. The local administrator signs in with
  Basic Auth on a separate listener reachable only from the LAN.
- Nginx always overwrites two headers, the identity and the authentication method, so
  clients cannot supply them. The backend is reachable only through Nginx.
- Without Google sign-in configured, the main listener answers 503 and never proxies: there is
  no unauthenticated way in, and the local administrator uses the LAN-only listener.
- The backend maps the identity to a role and a subject using the `access.principals`
  table. An identity with no entry gets no access. The local administrator is always
  `admin`. A Google account becomes `admin` only by an explicit entry.
- `user` and `reader` principals are bound to one subject and only ever see that
  subject. Admins see all subjects and pick one with a subject switcher; the default
  subject is preselected.
- Every API route declares the role it requires and the backend checks it on every
  request. Hiding menu items in the UI is cosmetic only. Read-only roles use a
  read-only database login, as a second layer of protection.

| Role | Can use |
|---|---|
| admin | Everything, for every subject, including the Admin menu |
| user | App Usage for their own subject; can edit its profile and goals |
| reader | App Usage for their own subject, view only |

## Menu (Target)

```text
APP USAGE                       (reader, user, admin)
  Overview                      latest key values and recent activity
  Clinical
    Lab results                 metric history and trend with reference ranges
    Documents                   filed documents and their originals
    Clinical stats              planned; design pending
  Wellbeing
    Activity                    Move, Exercise, Steps, workouts
    Sleep                       nightly sessions, stages, timing
    Body                        Weight and body composition, Blood pressure, Heart rate, SpO₂
  Profile                       per subject: birth date, height, goals,
                                home timezone (reader: view only)

ADMIN                           (admin)
  Intake                        approval queue (to be reworked web-first)
  Data                          document deletion, refresh and import jobs
  Operations                    job history and audit, system status
  Access                        subjects, Google accounts, their roles and subjects
```

## Startup Behaviour (Target)

| Database state | Web app behaviour |
|---|---|
| Unreachable | App starts. It shows only a "database unavailable" message and retries. |
| Reachable, schema present, no data | Normal UI with empty states. |
| Reachable with data | Normal operation |

## Data Lifecycle (Target)

1. **Bootstrap.** Starting from an empty host, apply roles and the baseline schema, then
   load a private, password-protected **bundle**. The bundle contains documents,
   database contents mapped to the current schema, and deployment secrets. The same
   bundle format serves a local host, recovery and future cloud deployments.
2. **Operate.** The web app and the agent read the data. Admin jobs refresh derived
   stats and re-run validation.
3. **Back up.** Backups are password-protected and use the bundle format. Old
   backups are pruned by a retention policy, and a backup checks free disk space
   before it starts.

Secrets are never committed. They are generated at bootstrap or restored from a
bundle, then materialized as one file per service under `private/`.

## Deferred

| Item | Notes |
|---|---|
| Intake rework | Web-first upload, extraction and review for new documents; replaces the split chat/web flow |
| New Huawei exports | Re-implement import of new exports; until then wellbeing data comes from the bundle |
| Clinical stats | Aggregate clinical views; design to be added to this spec |
| LLM analysis in dashboards | Analysis panels that call the model with bounded read tools |
| Web chat | Chat panel in the web app; Hermes over Telegram stays for now |
| Cloud deployment | Azure host using the same bundle bootstrap and an OIDC sign-in in front of the app |
