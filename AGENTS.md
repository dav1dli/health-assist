# Project Guidelines

Health Assist: a self-hosted health record for one household (clinical documents and device
wellbeing data in PostgreSQL, a web app, a read-only agent API for a Hermes chat agent). Start
with [docs/design.md](docs/design.md); deployment is
[docs/deployment-local.md](docs/deployment-local.md). Exact rules are in `docs/reference/`, one
file per component in `docs/components/`.

## Rules

- **No personal data in the repository.** Never commit or log patient data, documents,
  database contents, dumps, bundles, backups, secrets, tokens, credentials, conversation
  memory, operator identifiers (names, emails, chat or bot ids, host names, endpoints) or
  patient-specific skills. All of that lives only in the git-ignored `private/` directory and
  in password-protected bundles. Tests and fixtures use **synthetic data only**
  (`example.com` addresses, invented values).
- **Never read or modify `private/`** in development tasks; tests create their own temporary
  directories and throwaway containers, volumes and networks with their own prefixes.
- **Migrations:** add a new numbered file `src/db/schema/NNN_<name>.sql`; never edit an applied
  one (the runner refuses changed checksums). Decide for every new file whether bundles keep the
  `001_baseline` layout (`bundle/archive.py`; a unit test forces it) and add
  `tests/db/schema_NNN_checks.sql` to `tests/db/run_baseline_test.sh`.
- **Clinical vs wellbeing:** every observation is `clinical` or `wellbeing`; they are read
  through separate functions, endpoints and tools and never pooled. Device data is not
  clinically equivalent.
- **Normalization is not diagnosis.** Keep values as reported with provenance, raw units,
  qualifiers (`<`, `>`), reference ranges, quality flags, source hashes and unknown time zone
  or date precision. Estimates, source comments, patient reports and measured clinical values
  stay distinguishable. Wellbeing defaults are applied only in derived views and marked.
- **Secrets are files, never values:** settings ending in `_FILE`; `HEALTH_*_PASSWORD/TOKEN/SECRET`
  environment variables are refused. Never print a secret.
- **Generated docs:** `docs/cli.md` and `docs/configuration.md` are generated from the command
  and settings tables; regenerate them after changing a command or setting (a test compares).
- **Deployment safety:** never run `docker compose down -v` against a real project, never delete
  or overwrite volumes or staged data; restores load into an empty database of a separate project.

## Tests

All suites run in throwaway Docker containers (Docker required), synthetic data only, and print
`PASS` or `FAIL`. Run from the repository root:

| Suite | Command | Covers |
|---|---|---|
| Schema | `bash tests/db/run_baseline_test.sh` | roles, every migration and its checks (`tests/db/schema_*_checks.sql`) |
| Backend | `bash tests/backend/run_backend_tests.sh` | unit and database tests of `src/backend` (extra pytest args are passed through) |
| Bundle | `bash tests/bundle/run_bundle_test.sh` | bundle export, verify, load, round trip, tampering |
| Web | `bash tests/web/run_web_test.sh` | typecheck, unit tests, build, browser smoke per role (`HEALTH_WEB_SCREENSHOTS=1` saves screenshots) |
| Agent | `bash tests/agent/run_agent_tests.sh` | Hermes skills, policy and MCP registration helper in `agent/` |
| Deployment | `bash tests/deploy/run_deploy_test.sh` | image, Compose stack, nginx identity, bootstrap, backup and restore |
| Chart | `bash tests/chart/run_chart_test.sh` | Helm chart: lint, render, schema validation, nothing public (no cluster needed) |

GitHub runs every suite on pull requests and on `main` (`.github/workflows/tests.yml`; a new suite is
added to its matrix) and pushes the app image from `main` to the GitHub Container Registry.

`HEALTH_TEST_CONTAINER_PREFIX` changes the container prefix of every suite except Deployment. Regenerate
the generated docs (host, repository root):

```sh
docker build -t ha-docs -f containers/Dockerfile . && \
  docker run --rm ha-docs docs cli > docs/cli.md && docker run --rm ha-docs docs config > docs/configuration.md
```
