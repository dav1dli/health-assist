#!/usr/bin/env bash
# Helm chart test (charts/health-assist), without a cluster: lint, render with the default and the
# AKS values, validate every object against the Kubernetes schemas, and check the safety rules
# below on the rendered objects. Prints PASS or FAIL.
#
# Usage (from anywhere): bash tests/chart/run_chart_test.sh
# HEALTH_TEST_CONTAINER_PREFIX overrides the container name prefix (default ha-chart-test).
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PREFIX=${HEALTH_TEST_CONTAINER_PREFIX:-ha-chart-test}
HELM_IMAGE=alpine/helm:4.3.0@sha256:a6cf54599ccb99d90cf0712b30f03fdb3cab062e6b94e0418cc4db7e8a1464b2
KUBECONFORM_IMAGE=ghcr.io/yannh/kubeconform:v0.7.0@sha256:85dbef6b4b312b99133decc9c6fc9495e9fc5f92293d4ff3b7e1b30f5611823c
KUBERNETES_VERSION=1.34.0
SET=(--set image.repository=example.com/health-assist --set image.tag=test)
TMP=$(mktemp -d)
trap 'docker rm -f "$PREFIX-helm" "$PREFIX-schema" >/dev/null 2>&1 || true; rm -rf "$TMP"' EXIT

fail() { echo "FAIL: $*"; exit 1; }
# The repository root is mounted: the chart links to src/db/roles.sql and containers/nginx.
helm() { docker run --rm --name "$PREFIX-helm" --network none -v "$ROOT:/repo:ro" -w /repo/charts/health-assist "$HELM_IMAGE" "$@"; }

echo "== lint"
helm lint . --strict "${SET[@]}" > "$TMP/lint.txt" 2>&1 || { cat "$TMP/lint.txt"; fail "helm lint"; }

echo "== the image is required"
helm template t . > /dev/null 2>&1 && fail "rendered without an image"

echo "== render, validate, check"
helm template t . --namespace ha "${SET[@]}" > "$TMP/default.yaml" || fail "render (default)"
helm template t . --namespace ha "${SET[@]}" -f examples/aks.yaml --set tools.enabled=true > "$TMP/aks.yaml" || fail "render (AKS)"
for name in default aks; do
    docker run --rm -i --name "$PREFIX-schema" "$KUBECONFORM_IMAGE" -strict -summary -skip CiliumNetworkPolicy \
        -kubernetes-version "$KUBERNETES_VERSION" - < "$TMP/$name.yaml" || fail "schema validation ($name)"
done

has() { grep -Eq "$2" "$TMP/$1.yaml" || fail "$1: missing $2"; }
hasnt() { ! grep -Eq "$2" "$TMP/$1.yaml" || fail "$1: must not contain $2"; }
for name in default aks; do
    hasnt "$name" '^kind: (Secret|Ingress|HTTPRoute|Gateway)$'   # no secret values, nothing public
    hasnt "$name" 'type: (LoadBalancer|NodePort)'
    has "$name" 'name: HEALTH_ADMIN_ALLOW_CIDRS, value: 127\.0\.0\.0/8 '
    [ "$(grep -c '^      automountServiceAccountToken: false$' "$TMP/$name.yaml")" = \
      "$(grep -Ec '^kind: (Deployment|StatefulSet)$' "$TMP/$name.yaml")" ] || fail "$name: a pod mounts an API token"
    [ "$(grep -c 'readOnlyRootFilesystem: true' "$TMP/$name.yaml")" = "$(grep -Ec '^ +image: ' "$TMP/$name.yaml")" ] \
        || fail "$name: a container has a writable root file system"
done
hasnt default 'component: tools'
has aks 'storageClassName: managed-csi$'
has aks '^kind: CiliumNetworkPolicy$'
echo "PASS"
