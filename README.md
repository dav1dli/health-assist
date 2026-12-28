# Health Assist

A self-hosted health record for one household. It keeps two kinds of evidence apart:
**clinical** documents and lab results, and **wellbeing** data from wearables, scales and
phones. Both are stored in PostgreSQL with their provenance and shown in a web app with
dashboards for activity, sleep, body measurements and lab trends. A Hermes chat agent
(Telegram) can query the same data through a bounded, read-only tool interface.

**It is not a diagnostic tool.** It stores and shows evidence: values stay as reported, with
units, qualifiers, reference ranges and sources. It does not interpret results, give medical
advice or treat device data as clinically equivalent.

## Quick start

Docker with Compose on Linux or a Mac:

```sh
# host, repository root
cp .env.example .env              # set HEALTH_UID/HEALTH_GID (id -u, id -g), host names, ports
bash src/scripts/bootstrap.sh     # secrets, database, services; --bundle FILE to restore
```

Then open the local-admin listener, `https://localhost:9443/`. The full guide, including
Google sign-in, the agent, backups and sanity tests: [docs/deployment-local.md](docs/deployment-local.md).

## Documentation

| Document | Content |
|---|---|
| [docs/design.md](docs/design.md) | Start here: purpose, components, communication paths, data model overview, security, operation |
| [docs/deployment-local.md](docs/deployment-local.md) | Install, configure, operate, back up, restore, update |
| [docs/deployment-kubernetes.md](docs/deployment-kubernetes.md) | Development deployment on Kubernetes with Helm (synthetic data) |
| [docs/components/](docs/components/) | One file per component: [database](docs/components/database.md), [web backend](docs/components/web-backend.md), [web UI](docs/components/web-ui.md), [agent API](docs/components/agent-api.md), [worker and jobs](docs/components/worker-and-jobs.md), [proxy and sign-in](docs/components/proxy-and-sign-in.md), [bundles and backups](docs/components/bundles-and-backups.md), [Hermes](docs/components/hermes.md) |
| [docs/reference/](docs/reference/) | Exact rules: [data model](docs/reference/data-model.md), [clinical](docs/reference/clinical.md), [wellbeing](docs/reference/wellbeing.md), [web app](docs/reference/web-app.md), [bundle format](docs/reference/bundle.md) |
| [docs/cli.md](docs/cli.md) | The `health-assist` command line (generated) |
| [docs/configuration.md](docs/configuration.md) | Backend settings (generated) |
| [docs/backlog.md](docs/backlog.md) | Open work |
| [AGENTS.md](AGENTS.md) | Rules for contributors and coding agents, test commands |

## Layout

| Path | Content |
|---|---|
| `charts/health-assist/` | Helm chart (development, synthetic data) |
| `src/backend/` | Python package `health_assist`: database access, CLI, web API, agent API, worker |
| `src/web/` | React web app |
| `src/db/` | Database logins (`roles.sql`) and numbered schema files |
| `src/scripts/` | `bootstrap.sh` |
| `containers/` | Dockerfile, Compose files, nginx and PostgreSQL entrypoints |
| `agent/` | Hermes policy, skills and registration helpers |
| `tests/` | Test suites (synthetic data only) |
| `private/` | Your data, secrets and backups. Git-ignored; never commit it. |
