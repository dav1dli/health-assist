#!/usr/bin/env bash
# Static tests of the Hermes material in agent/ (skills, policy, MCP registration helper)
# in a throwaway python:3.13-slim container with pytest and PyYAML. Synthetic data only.
# The live skill check (agent/check_skills.py) runs inside a configured hermes container.
#
# Usage (from anywhere): bash tests/agent/run_agent_tests.sh
# HEALTH_TEST_CONTAINER_PREFIX overrides the container name prefix (default ha-agent-test).
# Prints PASS or FAIL.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PREFIX=${HEALTH_TEST_CONTAINER_PREFIX:-ha-agent-test}
RUNNER=$PREFIX-runner

cleanup() { docker rm -fv "$RUNNER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup

if docker run --name "$RUNNER" -v "$ROOT:/app:ro" -w /app -e PYTHONDONTWRITEBYTECODE=1 python:3.13-slim sh -ec '
        pip install -q --disable-pip-version-check --root-user-action=ignore pytest==9.2.0 PyYAML==6.0.2
        python -m pytest -q -p no:cacheprovider tests/agent'; then
    echo "PASS"
else
    echo "FAIL: agent tests"
    exit 1
fi
