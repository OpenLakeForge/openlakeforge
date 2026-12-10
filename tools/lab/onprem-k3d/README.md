# On-prem K3s lab on one machine (k3d)

A customer-owned K3s cluster in Docker containers, to develop and debug the
on-prem target against: the existing-cluster adapter (#802), storage selection
and a customer S3 store (#803), profile-selected targets (#904), shared
Terraform state (#905) and Pod Security (#352). It needs only Docker and costs
nothing.

It is not where on-prem is qualified. #804 requires three independent hosts;
that is the cloud-VM lab of #1600. Results from here are development evidence,
never release evidence.

| This lab exercises | Only #1600 exercises |
| --- | --- |
| The K3s distribution: containerd, CoreDNS, `local-path` storage, kube-router network policy, ServiceLB | Independent kernels and hosts, real network partitions |
| Embedded etcd across 3 servers, and losing one or two of them | Powering off a VM through the provider |
| An explicit kubeconfig and context that is not `kind-*` | A real CSI driver (Longhorn) reattaching a volume on another node |
| Pulls from a registry instead of `kind load` | RKE2 |
| An S3 store outside the cluster's lifecycle | Resource and timing figures fit to publish |
| Small nodes: 4 GB memory cap each | |

## Prerequisites

- Linux, or WSL2 on Windows, with Docker running. Commands run in `bash` from
  the repository root.
- [k3d](https://k3d.io) 5.9 and kubectl.
- Memory: five nodes capped at 4 GB each. The caps are limits, not
  reservations; the empty cluster uses far less. On WSL2, give the VM room in
  `%USERPROFILE%\.wslconfig` (default is half the machine), then
  `wsl --shutdown`:

  ```ini
  [wsl2]
  memory=20GB
  ```

The cluster uses host ports 6550 (Kubernetes API) and 5101 (registry), and
the S3 store 9100, all on `127.0.0.1`. It does not collide with the local kind
stack, which can keep running if memory allows.

## Create

1. Create the cluster:

   ```bash
   k3d cluster create --config tools/lab/onprem-k3d/k3d-cluster.yaml
   ```

2. Write its kubeconfig to its own file, as a customer would hand it over:

   ```bash
   mkdir -p .tmp/kubeconfigs
   (umask 077 && k3d kubeconfig get olf-onprem > .tmp/kubeconfigs/onprem-k3d.yaml)
   chmod 600 .tmp/kubeconfigs/onprem-k3d.yaml
   export ONPREM="--kubeconfig .tmp/kubeconfigs/onprem-k3d.yaml --context k3d-olf-onprem"
   kubectl $ONPREM get nodes
   ```

   Five `Ready` nodes: `k3d-olf-onprem-server-0..2` (`control-plane,etcd`) and
   `k3d-olf-onprem-agent-0..1`, each reporting 4 GiB of memory. Creation
   takes about 70 seconds once the K3s image is pulled; the empty cluster
   uses about 1.5 GB.

3. Start the customer's S3 store outside the cluster. Its keys are generated
   now and live only in this shell:

   ```bash
   export S3_ACCESS_KEY="$(openssl rand -hex 12)" S3_SECRET_KEY="$(openssl rand -hex 24)"
   docker run -d --name olf-customer-s3 \
     --network k3d-olf-onprem --ip 192.168.233.200 \
     -p 127.0.0.1:9100:9000 \
     -e RUSTFS_ACCESS_KEY="$S3_ACCESS_KEY" -e RUSTFS_SECRET_KEY="$S3_SECRET_KEY" \
     -v olf-customer-s3:/data \
     rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c
   ```

   Pods reach it at `http://s3.customer.internal:9000`; the operator's
   workstation (Terraform's S3 state backend, #905) at `http://127.0.0.1:9100`.
   The deploy below names `http://192.168.233.200:9000` instead, the one
   address both the pods and the workstation's `olf` can reach (a Linux or WSL2
   Docker engine routes to the k3d network; Docker Desktop does not).

   `olf` never creates the customer's buckets, so create the ones the lab
   profile (`fixture-onprem`, DEV only) names:

   ```bash
   uv run --project tools/olf python -c '
   import boto3, os
   s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:9100", region_name="us-east-1",
                     aws_access_key_id=os.environ["S3_ACCESS_KEY"], aws_secret_access_key=os.environ["S3_SECRET_KEY"])
   for name in ("dev-bronze", "dev-silver", "dev-gold", "ops"):
       s3.create_bucket(Bucket=f"fixture-onprem-{name}")
   '
   ```

4. Mark a namespace the platform must never touch (#802, #804):

   ```bash
   kubectl $ONPREM create namespace customer-app
   kubectl $ONPREM -n customer-app create configmap keep-me --from-literal=owner=customer
   ```

## Deploy OpenLakeForge

Images built locally go through the registry, never into the nodes. Pods pull
from `olf-registry.localhost:5101`, so make that name reach the registry from
the workstation too, once:

```bash
echo "127.0.0.1 olf-registry.localhost" | sudo tee -a /etc/hosts
```

Then deploy with the on-prem fixture. `olf` reads the repository's
`openlakeforge.yaml`, so the lab replaces it and keeps a copy. A source
checkout has no published example image, so the profile names the lab
registry for the project image:

```bash
export ONPREM_KUBECONFIG_PATH="$PWD/.tmp/kubeconfigs/onprem-k3d.yaml"
[ -e .tmp/openlakeforge.yaml.before-lab ] || cp openlakeforge.yaml .tmp/openlakeforge.yaml.before-lab
cp tools/olf/tests/fixtures/profiles/valid_slim_onprem.yaml openlakeforge.yaml
printf '  project:\n    image:\n      repository: olf-registry.localhost:5101/olf-test/project-code\n' >> openlakeforge.yaml
printf '  storage:\n    adapter: s3_compatible\n    endpoint: http://192.168.233.200:9000\n' >> openlakeforge.yaml
ONPREM_S3_ACCESS_KEY_ID="$S3_ACCESS_KEY" ONPREM_S3_SECRET_ACCESS_KEY="$S3_SECRET_KEY" \
  uv run --project tools/olf olf infra deploy
```

The Slim deploy takes about 8 minutes on a fresh cluster. It deploys no
SeaweedFS: Polaris, Trino and Dagster read and write the customer S3 store, with
one key for every component (a limitation of this slice, see
[Your own S3 store](../../../docs/reference/deployment-profile.md#your-own-s3-store-onprem)).
`olf infra destroy` leaves the store's buckets and objects in place. Remove the
store after the drills, under Destroy.

## Drills

| Drill | Command | Expected |
| --- | --- | --- |
| Node loss | `docker stop k3d-olf-onprem-agent-1` | The node goes `NotReady` within about a minute and its Deployments drop to 0 available. A `local-path` volume carries node affinity to the node it was created on, so its pod cannot move: #803 must not report that healthy. `docker start` brings the node back. |
| Server loss, quorum kept | `docker stop k3d-olf-onprem-server-2` | The API keeps answering and accepting writes with two of three etcd members. |
| Quorum lost | `docker stop k3d-olf-onprem-server-1 k3d-olf-onprem-server-2` | The API answers `ServiceUnavailable`; the containers keep running. Start both servers to recover. |
| Pod Security (#352) | `kubectl $ONPREM label namespace <ns> --overwrite --dry-run=server pod-security.kubernetes.io/enforce=restricted` | No warnings for a stage namespace or `olf-system`: olf enforces `restricted` there itself (`olf-system` stays `privileged` when access is enabled, for Traefik's hostPorts). A new pod that breaks the level is rejected with the violated rule. |
| An existing ingress controller (#802) | Remove the `--disable=traefik` argument from `k3d-cluster.yaml` and re-create | K3s runs its own Traefik in `kube-system` as the default IngressClass `traefik`, with a ServiceLB address on ports 80 and 443; the preflight must notice it. |
| Customer data survives teardown | After an OLF teardown: `kubectl $ONPREM -n customer-app get configmap keep-me` | Still there. |

### Lifecycle drills (#50)

Run these on a deployed lab, with `$OLF` set to `uv run --project tools/olf olf`.
Results from the first run are on #50.

| Drill | Command | Expected |
| --- | --- | --- |
| Idempotent redeploy | `$OLF infra deploy` twice | The second run plans `No changes`. |
| Interrupted deploy | Kill the deploy during the platform apply, then deploy again | The rerun completes. Ctrl-C does not stop a deploy yet (#1803). |
| Upgrade | Deploy an older commit or release, create a table (`$OLF infra query`), then deploy the current one | The table answers the same query and no durable Secret changes. |
| Backup and restore | `$OLF infra backup --output <dir> -f openlakeforge.yaml`, `$OLF infra destroy --yes`, `$OLF infra platform apply -f openlakeforge.yaml --phase platform`, `$OLF infra restore --from <dir>` ([guide](../../../docs/guides/backup-and-restore.md)) | The table answers the same query, sign-in still redirects and the API answers 401 without a session. With `spec.identity.github`, create a placeholder `github-oauth-app` Secret in `olf-system` before the platform apply. |
| Teardown | `$OLF infra destroy --yes` | `customer-app`, the state namespace's Secret and Lease, the StorageClass, the CRDs and the state buckets are all still there. |
| Restart | `kubectl $ONPREM -n olf-system delete pod postgresql-0`; `k3d cluster stop olf-onprem && k3d cluster start olf-onprem` | Every olf pod is ready again within a few minutes, with its data. |
| No secret leaks | Grep the deploy, backup and restore logs for each Secret value in `olf-system` and the stage namespaces; print counts only | No match except non-secret keys such as the Polaris `jdbcUrl`. |

## Destroy

If you ran the deploy block, even one that failed, remove OpenLakeForge first
and restore the profile. Destroy runs only while the lab profile is active,
and the profile stays the lab's until destroy succeeds, so a failed destroy
can be rerun:

```bash
if grep -q '^  name: fixture-onprem$' openlakeforge.yaml; then
  ONPREM_KUBECONFIG_PATH="$PWD/.tmp/kubeconfigs/onprem-k3d.yaml" \
    uv run --project tools/olf olf infra destroy --yes \
    && mv .tmp/openlakeforge.yaml.before-lab openlakeforge.yaml
elif [ -e .tmp/openlakeforge.yaml.before-lab ]; then
  mv .tmp/openlakeforge.yaml.before-lab openlakeforge.yaml  # the deploy stopped before the lab profile was in place
fi
```

The S3 store goes first: while it is attached, k3d cannot remove the cluster's
network. The registry is deleted with the cluster.

```bash
docker rm -f olf-customer-s3; docker volume rm olf-customer-s3
k3d cluster delete olf-onprem
rm -f .tmp/kubeconfigs/onprem-k3d.yaml
```

Leftover check, all three empty:

```bash
docker ps -a --filter name=olf-onprem --filter name=olf-registry --filter name=olf-customer-s3 -q
docker volume ls --filter name=olf-onprem --filter name=olf-customer-s3 -q
docker network ls --filter name=k3d-olf-onprem -q
```
