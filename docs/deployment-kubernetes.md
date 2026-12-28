# Kubernetes Deployment (Development)

The Helm chart `charts/health-assist` runs the app on Kubernetes **for development with synthetic
data only**: no public address, no backups, no Google sign-in yet. Real data stays on the Compose
deployment ([deployment-local.md](deployment-local.md)). Tested on AKS (Azure CNI powered by Cilium).

## 1. What runs

| Workload | Notes |
|---|---|
| `postgres` (StatefulSet, 1 replica) | On a block-storage volume. |
| `web` | Reached only by `proxy`. |
| `worker` | Its init containers apply `roles.sql` and the migrations. The old worker stops first, so it never works on a new schema. |
| `proxy` | nginx, as in Compose. No Service: the local-admin listener accepts only loopback, which is where `kubectl port-forward` arrives, so no Gateway or other pod can reach it. |
| `tools` | The CLI as an idle pod; holds the database passwords, so off by default (`tools.enabled`). |

Not in the chart: `agent-api`, `intake`, `device-ingest`, Hermes, `oauth2-proxy`. Network policies
allow only DNS, `proxy` → `web` and database clients → `postgres`; pods have no internet access.
All pods meet the Pod Security level `restricted`.

## 2. Storage

| Volume | Kind | Why |
|---|---|---|
| `data-<release>-postgres-0` | Azure managed disk (`managed-csi`, ReadWriteOnce) | A disk attached to one node with a normal Linux file system, as PostgreSQL needs. Never a file share. |
| `<release>-documents` | Azure Files (ReadWriteMany) | Read by `web`, written by `tools`, possibly on different nodes. |

- The disk is created when the pod is first scheduled and follows the pod to another node. With a
  zone-redundant SKU (`*_ZRS`) it can also follow it to another zone; `*_LRS` stays in one zone.
- `helm uninstall` keeps both claims. Deleting a claim or the namespace deletes the disk when the
  class has `reclaimPolicy: Delete` (`managed-csi`); with `Retain` the storage stays and is
  removed by hand.
- To grow the disk, edit the claim (`kubectl edit pvc data-<release>-postgres-0`); a disk never
  shrinks. The size in the values only applies to a new installation.

## 3. Install

Needs `kubectl`, Helm 3 or 4, and Docker. Choose a directory outside the repository for the secrets:

```sh
# host, repository root
IMAGE=ghcr.io/OWNER/REPOSITORY; TAG=sha-<first 12 characters of the commit>; NS=health-assist-dev
DIR=$HOME/.health-assist-aks-dev
( umask 077; mkdir -p "$DIR/secrets"; openssl rand -hex 16 > "$DIR/admin-password" )
docker run --rm -i --network none -u "$(id -u):$(id -g)" -v "$DIR/secrets:/secrets" "$IMAGE:$TAG" \
    secrets init --dir /secrets --hosts localhost,127.0.0.1 --admin-password-stdin < "$DIR/admin-password"

kubectl create namespace "$NS"
kubectl label namespace "$NS" pod-security.kubernetes.io/enforce=restricted
kubectl -n "$NS" create secret generic health-assist-secrets --from-file="$DIR/secrets"

helm -n "$NS" install health-assist charts/health-assist -f charts/health-assist/examples/aks.yaml \
    --set image.repository="$IMAGE" --set image.tag="$TAG" --wait
```

Check the storage classes in `examples/aks.yaml` against `kubectl get storageclass`. The Secret must
exist before the installation; without it the pods wait in `ContainerCreating`. Upgrade with
`helm upgrade` and the same options.

## 4. Load synthetic data

```sh
# host, repository root; NS and DIR as above
bash tests/deploy/make_synthetic_bundle.sh "$DIR"
helm -n "$NS" upgrade health-assist charts/health-assist --reuse-values --set tools.enabled=true --wait
for f in synthetic.bundle bundle-password; do
    kubectl -n "$NS" exec -i deploy/health-assist-tools -- sh -c "umask 077; cat > /tmp/$f" < "$DIR/$f"
done
kubectl -n "$NS" exec deploy/health-assist-tools -- health-assist bundle load --bundle /tmp/synthetic.bundle \
    --password-file /tmp/bundle-password --files-out /documents
for s in default alex; do kubectl -n "$NS" exec deploy/health-assist-tools -- health-assist stats refresh --subject $s; done
kubectl -n "$NS" exec deploy/health-assist-tools -- health-assist db check
helm -n "$NS" upgrade health-assist charts/health-assist --reuse-values --set tools.enabled=false --wait
```

## 5. Open the app

```sh
# host
kubectl -n "$NS" port-forward deploy/health-assist-proxy 9443:9443
```

Open `https://localhost:9443/`, accept the self-signed certificate and sign in as `admin` with the
password in `$DIR/admin-password`. The local port must be 9443 (the backend checks the origin of
writes); if the Compose stack uses it, stop that first.

## 6. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Pods stay in `ContainerCreating`, event `secret … not found` | Create the Secret (§3); the pods continue by themselves. |
| Worker stays in `Init`, log `waiting for PostgreSQL`, while `postgres` is ready | Names do not resolve. With AKS LocalDNS (`nameserver 169.254.10.11` in the pod's `/etc/resolv.conf`) and Cilium set `networkPolicy.ciliumNodeLocalDns: true`, as `examples/aks.yaml` does. |
| `postgres` stays `Pending` | `kubectl describe pod`: no free node, or the disk is in a zone without one. |

## 7. Remove

```sh
helm -n "$NS" uninstall health-assist
kubectl delete namespace "$NS"      # deletes the claims, and with managed-csi the database disk
```
