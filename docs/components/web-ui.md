# Web UI

The React single-page app in `src/web`. It talks only to the web backend's `/api` routes
and is served by the backend itself. Screens, routes and chart rules are in
[../reference/web-app.md](../reference/web-app.md).

## 1. Responsibility

- Render the APP USAGE screens (overview, clinical, wellbeing, profile) and the ADMIN
  screens (intake, data, operations, access) for the caller's role.
- Gate start-up on `/api/status` and `/api/me`: database unavailable, no access, sign-in
  problems.
- Keep view state in the URL (path routes plus query parameters), including the admin's
  `?subject=`.
- Draw charts as SVG with one shared tick and grid implementation.

It enforces nothing. Hiding menu items and write controls is cosmetic; the backend checks
every request ([web-backend.md](web-backend.md)).

## 2. Interfaces

### 2.1 Structure

| Path (under `src/web/`) | Contents |
|---|---|
| `index.html`, `src/main.tsx` | Entry point |
| `src/app/menu.ts` | The one menu table and the route table (pure data) |
| `src/app/router.tsx` | Small history router: `useLocation`, `navigate`, `setQuery`, `Link`; carries `?subject=` |
| `src/app/App.tsx` | Start-up gate (`/api/status`, `/api/me`), "Database unavailable", "Server unreachable", "No access", "Sign-in problem" |
| `src/app/Shell.tsx` | Sidebar filtered by role, top bar with breadcrumbs and subject switcher, schema notice, lazy-loaded pages, route guard |
| `src/app/context.ts` | Session context (identity, role, subject, subjects, time zone) |
| `src/api/client.ts` | The single API client and `useApi` hook |
| `src/api/types.ts` | Response shapes |
| `src/features/overview/` | Overview |
| `src/features/clinical/{labs,documents,stats}/` | Lab results, Documents, Clinical stats placeholder |
| `src/features/wellbeing/{activity,sleep,body}/`, `shared.tsx` | Wellbeing screens; period state, controls, source picker, flag hints |
| `src/features/profile/` | Profile view, edit, history, conflict handling |
| `src/features/admin/{intake,data,operations,access,devicesync}/` | Admin screens; `operations/JobRequestForm.tsx` is shared by Data and Operations |
| `src/components/` | `Chart.tsx` (SVG charts and `Axes`), `States.tsx` (loading, empty, error, notice, badges, page header, `Async`), `Viewers.tsx` and `PdfViewer.tsx` (PDF, image, Markdown, text), `DatePicker.tsx`, `Dialog.tsx`, `ErrorBoundary.tsx` |
| `src/lib/` | Pure helpers: `ticks.ts` (axes), `plot.ts` (point series, blood-pressure bars, scales), `sleep-plot.ts`, `time.ts` (calendar windows and slots), `format.ts` (decimal strings, durations, labels) |
| `src/style.css` | Light theme, layout |
| `tests/*.test.mjs` | Node unit tests over `lib/` and `app/menu.ts` |

### 2.2 Stack

Vite, React, TypeScript; `lucide-react` icons; `react-pdf` (pdf.js worker bundled and
served from `'self'`); `react-markdown` with `remark-gfm` (raw HTML skipped; images and
links rendered as text); `@fontsource/ibm-plex-sans`. Versions are pinned in
`package.json` and locked in `package-lock.json`. There is no router, state or chart
library. Nothing is fetched from another origin, so the backend's CSP (`'self'` only)
holds; React sets `style` through the CSSOM, which `style-src 'self'` allows.

### 2.3 API client

`src/api/client.ts` is the only code that calls `fetch`:

- JSON only, `cache: "no-store"`, same-origin credentials.
- Adds the admin's `?subject=` to every call except `/api/status` and `/api/healthz`.
- Reads the error envelope `{error, message, ...extra}` (for example the conflict
  `revision`). A non-JSON error body becomes `http_<status>`; a network failure becomes
  `network_error`.
- GETs answered 429 are retried twice (after 1.5 s and 3 s).
- 503 `database_unavailable` and 401 are broadcast to the start-up gate.
- `useApi(path, params)` loads on URL change, aborts stale requests and exposes
  `{data, error, loading, reload}`.

### 2.4 Endpoints used

`/api/status`, `/api/me`, `/api/subjects`, `/api/overview`, `/api/profile*`,
`/api/clinical/*`, `/api/wellbeing/{metric}/view`, `/api/wellbeing/bp/day`,
`/api/wellbeing/activity/workout-heart-rate`, `POST /api/wellbeing/body/measurements`,
and every `/api/admin/*` route. The UI adds no endpoint of its own.

## 3. Configuration

The UI has no runtime configuration. It always calls the backend on its own origin.

| Item | Where |
|---|---|
| Built files | `npm run build` writes `src/web/dist` (`index.html`, hashed files under `assets/`) |
| Served from | The backend's `HEALTH_STATIC_DIR` (see [../configuration.md](../configuration.md)); in the image `/opt/health-assist/web` |
| Image build | `containers/Dockerfile` stage `web` (`node:24-bookworm-slim`): `npm ci`, `npm run build`; the runtime stage copies `dist` |
| Caching | `assets/*` cached for a year (immutable); `index.html` and the SPA fallback `no-store` |
| Dev server | `vite.config.ts`: `127.0.0.1:5173`, proxies `/api` to `http://127.0.0.1:8600` |

## 4. How to run and test it

```sh
# host, src/web (Node 22 or newer)
npm ci
npm run typecheck      # tsc --noEmit
npm test               # node --test over tests/*.test.mjs
npm run build          # typecheck + vite build -> dist/
```

```sh
# host, src/web: dev server against a local backend on 127.0.0.1:8600
# (start it with HEALTH_DEV_IDENTITY, see web-backend.md)
npm run dev
```

Unit tests (`src/web/tests/`): `ticks.test.mjs`, `plot.test.mjs`, `sleep-plot.test.mjs`,
`time.test.mjs`, `format.test.mjs`, `menu.test.mjs` (every menu path is a route; admin
items need admin).

### 4.1 Full web test

```sh
# host, repository root (needs Docker)
bash tests/web/run_web_test.sh
# also save full-page screenshots (desktop 1366 px and phone 390 px)
HEALTH_WEB_SCREENSHOTS=1 bash tests/web/run_web_test.sh
```

Steps of `tests/web/run_web_test.sh`:

1. Frontend: `npm ci`, typecheck, unit tests, build. Uses host Node ≥ 22, else a
   `node:24-bookworm-slim` container.
2. Builds a backend test image and starts PostgreSQL 17 in a throwaway network.
3. `tests/web/seed.py` creates a database from the backend test fixtures (clinical and
   wellbeing seeds), principals `admin@example.com` (admin), `user@example.com` (user,
   subject `default`), `reader@example.com` (reader, subject `alex`, mostly empty), about
   120 invented days of device data, two manual body-composition entries; then runs
   `stats refresh` and jobs. All data is synthetic.
4. Starts seven `health-assist web serve` processes on loopback, each with
   `HEALTH_DEV_IDENTITY` and the built app:

   | Port | Identity | Database |
   |---|---|---|
   | 8601 | `local:admin` | seeded |
   | 8602 | `google:admin@example.com` | seeded |
   | 8603 | `google:user@example.com` | seeded |
   | 8604 | `google:reader@example.com` | seeded |
   | 8605 | `google:stranger@example.com` (no principal) | seeded |
   | 8606 | `local:admin` | unreachable (port 1) |
   | 8607 | `local:admin` | empty schema |

5. `tests/web/smoke.mjs` (Playwright, Chromium, `Europe/Berlin`, `en-GB`) visits every
   route per role. Each page must have no console or page errors, no failed API call
   except intended 403s, no screen left loading, no error banner and exactly the role's
   menu items. Every chart (`[data-chart]`) needs at least two labelled ticks per axis
   (`data-tick="x"`, `data-tick="y"`) without overlapping labels. Admin (desktop and
   390 px) opens every wellbeing chart in every window. Interactions: phone menu, reader
   write and admin API → 403, a manual measurement, a forced profile conflict, workout
   heart rate from `[epoch ms, bpm]` pairs with a malformed entry, sleep coverage labels
   and a faded night, the deletion dialog with a wrong filename, the access editor. Gates:
   no access (8605), database unavailable (8606), empty schema (8607).
6. Removes the containers and network; prints `PASS` or `FAIL`.

| Variable | Effect |
|---|---|
| `HEALTH_WEB_SCREENSHOTS=1` | Replaces `tests/web/screenshots/` with new PNGs (git-ignored, synthetic data) |
| `HEALTH_WEB_NODE=docker` | Build the frontend in the Node container even when host Node exists |
| `HEALTH_WEB_SKIP_FRONTEND=1` | Skip step 1; requires an existing `src/web/dist` |
| `HEALTH_WEB_SKIP_SMOKE=1` | Keep the servers running without the smoke |
| `HEALTH_WEB_SERVE=1` | Keep the stack running after the smoke |
| `HEALTH_TEST_CONTAINER_PREFIX` | Container, network and image name prefix (default `ha-web-test`) |

## 5. Limits and known gaps

- Clinical stats is a placeholder.
- Intake is read-only; there is no decision UI.
- A home time-zone change only reminds that a wellbeing refresh is needed.
- Light theme only.
- The smoke test checks structure and errors, not pixel output; screenshots are for
  manual review.
