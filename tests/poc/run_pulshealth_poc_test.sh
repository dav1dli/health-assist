#!/usr/bin/env bash
# Tests of the PulsHealth proof-of-concept receiver and summary (poc/pulshealth) in a throwaway
# python:3.13-slim container. Synthetic data only.
#
# Usage (from anywhere): bash tests/poc/run_pulshealth_poc_test.sh
# HEALTH_TEST_CONTAINER_PREFIX overrides the container name prefix (default ha-poc-test).
# Prints PASS or FAIL.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PREFIX=${HEALTH_TEST_CONTAINER_PREFIX:-ha-poc-test}
RUNNER=$PREFIX-runner

cleanup() { docker rm -fv "$RUNNER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup

if docker run --name "$RUNNER" -v "$ROOT:/app:ro" -w /app -e PYTHONDONTWRITEBYTECODE=1 python:3.13-slim \
        python -I tests/poc/check_pulshealth_poc.py; then
    echo "PASS"
else
    echo "FAIL: PulsHealth proof-of-concept tests"
    exit 1
fi
