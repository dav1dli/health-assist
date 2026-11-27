# Health Assist

A self-hosted health record for one household. It keeps two kinds of evidence apart:
**clinical** documents and lab results, and **wellbeing** data from wearables, scales and
phones. Both are stored in PostgreSQL with their provenance and shown in a web app with
dashboards for activity, sleep, body measurements and lab trends. A Hermes chat agent
(Telegram) can query the same data through a bounded, read-only tool interface.

It stores evidence, not diagnoses: values stay as reported, with units, qualifiers, reference
ranges and sources.

## Run it

Docker with Compose on Linux or a Mac:

```sh
cp .env.example .env              # set HEALTH_UID/HEALTH_GID (id -u, id -g), host names, ports
bash src/scripts/bootstrap.sh     # secrets, database, services; --bundle FILE to restore
```

Then open the local admin listener, `https://localhost:9443/`. The full guide, including Google
sign-in, the agent, backups and sanity tests: [docs/deployment-local.md](docs/deployment-local.md).

## Documentation

| Document | Content |
|---|---|
| [docs/spec/overview.md](docs/spec/overview.md) | Components, networks, identity and roles, data lifecycle (entry point to the specification) |
| [docs/deployment-local.md](docs/deployment-local.md) | Install, configure, operate, back up, restore, update |
| [docs/cli.md](docs/cli.md) | The `health-assist` command line |
| [docs/configuration.md](docs/configuration.md) | Backend settings |
| [docs/spec/](docs/spec/) | Data model, clinical, wellbeing, web app, bundle format |
| [agent/README.md](agent/README.md) | Hermes agent policy, skills and registration |
| [AGENTS.md](AGENTS.md) | Rules for contributors and coding agents, test commands |

## Layout

| Path | Content |
|---|---|
| `src/backend/` | Python package `health_assist`: database access, CLI, web API, agent API |
| `src/web/` | React web app |
| `src/db/` | Database logins (`roles.sql`) and numbered schema files |
| `src/scripts/` | `bootstrap.sh` |
| `containers/` | Dockerfile, Compose file, nginx and PostgreSQL entrypoints |
| `agent/` | Hermes material |
| `tests/` | Test suites (synthetic data only) |
| `private/` | Your data, secrets and backups. Git-ignored; never commit it. |
