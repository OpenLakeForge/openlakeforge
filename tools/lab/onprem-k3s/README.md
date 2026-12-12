# On-prem lab on OVHcloud VMs (self-installed K3s or RKE2)

Three independent Public Cloud VMs running a customer-owned K3s (or RKE2)
cluster with embedded etcd and Longhorn, plus a small operator VM and an Object
Storage bucket set. It is the cloud-VM lab of #1600, the environment #804
requires. Nothing here is a managed Kubernetes: cloud-init installs the
distribution, with no provider cloud-controller or CSI driver.

[`tools/lab/onprem-k3d`](../onprem-k3d/README.md) is the one-machine
development lab. This one adds what it cannot:

| This lab adds | Still only a real deployment shows |
| --- | --- |
| Independent kernels and hosts, a real partition between them | Your own hardware, network and CA |
| Powering a VM off through the provider | Customer-specific firewalls and proxies |
| Longhorn, a real CSI driver, reattaching a volume on another node | |
| RKE2 (`-var distribution=rke2`) | |
| Resource and timing figures from 16 GB nodes | |
| A real S3 store (OVHcloud Object Storage) for data and for state (#905) | |

A Hetzner variant (#1600's primary target) is left for when an account exists.

| What | Detail |
| --- | --- |
| Cluster nodes | 3 servers, `b3-16` by default, on the private network only, no public IP. Outbound traffic goes through a gateway on the subnet. |
| Operator VM | `d2-2` by default: public IP, SSH admitted only from `ssh_allowed_cidr`. Installs kubectl, helm, terraform, uv and git. |
| Storage | Longhorn on each node's local disk, the default StorageClass. No block volumes: the instance resource has no attach, and `ovh_cloud_project_volume` is deprecated. |
| Buckets | `<profile_name>-dev-bronze`, `-dev-silver`, `-dev-gold`, `-ops` and `-state`, all versioned, in `gra`. One Object Storage user (`objectstore_operator`) with one S3 key. |
| Ingress | None bundled (Traefik disabled on K3s, `rke2-ingress-nginx` on RKE2): olf installs its own (#802). |

## Prerequisites

- Linux, or WSL2 on Windows, with Terraform 1.11 or newer and the
  [`ovhcloud` CLI](https://github.com/ovh/ovhcloud-cli). Commands run in `bash`
  from the repository root.
- An OVHcloud Public Cloud project, and an OAuth2 service account whose policy
  allows the actions on that project that create and delete instances, private
  networks, gateways, SSH keys, Object Storage containers and users. Export its
  credentials and the project id; they never go in a variable file:

  ```bash
  export OVH_CLIENT_ID=... OVH_CLIENT_SECRET=... OVH_CLOUD_PROJECT_SERVICE=...
  ```

- Your public SSH key and the address you work from, as `/32`.

State is local: Terraform writes it to `.tmp/onprem-k3s.tfstate` (git-ignored).
**It holds the S3 secret key and the K3s join token in plain text.** Keep it
private, and destroy the lab when you are done. The join token is also in the
nodes' instance metadata, so treat the private network as the trust boundary.

## Create

```bash
terraform -chdir=tools/lab/onprem-k3s init
terraform -chdir=tools/lab/onprem-k3s apply -state="$PWD/.tmp/onprem-k3s.tfstate" \
  -var service_name="$OVH_CLOUD_PROJECT_SERVICE" \
  -var ssh_public_key="$(cat ~/.ssh/id_ed25519.pub)" \
  -var ssh_allowed_cidr="203.0.113.7/32"
```

Add `-var distribution=rke2` for the RKE2 variant. The VMs are up in a few
minutes, and about 20 minutes later cloud-init has installed the distribution
and Longhorn.

Verify, from your workstation, through the operator:

```bash
OUT() { terraform -chdir=tools/lab/onprem-k3s output -state="$PWD/.tmp/onprem-k3s.tfstate" -raw "$1"; }
OPERATOR="ubuntu@$(OUT operator_public_ip)"
NODE0="ubuntu@$(terraform -chdir=tools/lab/onprem-k3s output -state="$PWD/.tmp/onprem-k3s.tfstate" -json node_private_ips | python3 -c 'import json,sys; print(json.load(sys.stdin)[0])')"
ssh -A "$OPERATOR" "ssh -o StrictHostKeyChecking=accept-new $NODE0 sudo cat /etc/rancher/k3s/k3s.yaml" \
  | sed "s/127.0.0.1/${NODE0#*@}/" > .tmp/kubeconfig-onprem-k3s.yaml
```

For RKE2, read `/etc/rancher/rke2/rke2.yaml` instead. Copy the file to the
operator, then check there:

```bash
chmod 600 .tmp/kubeconfig-onprem-k3s.yaml
scp .tmp/kubeconfig-onprem-k3s.yaml "$OPERATOR":kubeconfig.yaml
ssh "$OPERATOR" 'export KUBECONFIG=$HOME/kubeconfig.yaml; kubectl get nodes; kubectl get storageclass'
```

Expected: three nodes `Ready` with roles `control-plane,etcd` (K3s) after
cloud-init finishes, and `longhorn (default)` as the only default StorageClass.
Longhorn needs a few minutes after the nodes are ready. The bucket check, from
the operator with the S3 key exported (see below):

```bash
uv run --with boto3 python -c '
import boto3, os
s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], region_name="gra",
                  aws_access_key_id=os.environ["ONPREM_S3_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["ONPREM_S3_SECRET_ACCESS_KEY"])
print([b["Name"] for b in s3.list_buckets()["Buckets"]])
'
```

The kubeconfig is a credential: it stays under `.tmp/` and on the operator.

## Deploy OpenLakeForge from the operator VM

The operator holds the S3 key only in its shell. Export it from the workstation
into the session, never into a file in the repository:

```bash
ssh -A "$OPERATOR" \
  "S3_ENDPOINT=$(OUT s3_endpoint) \
   ONPREM_S3_ACCESS_KEY_ID=$(OUT s3_access_key_id) ONPREM_S3_SECRET_ACCESS_KEY=$(OUT s3_secret_access_key) \
   OLF_STATE_ACCESS_KEY_ID=$(OUT s3_access_key_id) OLF_STATE_SECRET_ACCESS_KEY=$(OUT s3_secret_access_key) \
   bash -l"
```

On the operator, clone the repository and write the profile. `<profile_name>`
and `<state_bucket>` are the Terraform outputs of the same names, and the
buckets already exist (`olf` never creates them):

```bash
git clone https://github.com/OpenLakeForge/openlakeforge && cd openlakeforge
export ONPREM_KUBECONFIG_PATH="$HOME/kubeconfig.yaml"
cat > openlakeforge.yaml <<EOF
apiVersion: openlakeforge.io/v1beta1
kind: DeploymentProfile
metadata:
  name: <profile_name>
spec:
  provider:
    type: onprem
    cluster:
      context: default
  preset: slim
  stages:
    dev:
      enabled: true
  storage:
    adapter: s3_compatible
    endpoint: $S3_ENDPOINT
  state:
    backend: s3
    endpoint: $S3_ENDPOINT
    bucket: <state_bucket>
    region: gra
EOF
uv run --project tools/olf olf infra state init
uv run --project tools/olf olf infra deploy
```

`context: default` is what both K3s and RKE2 name their kubeconfig context.
The data and state keys are the same here but are separate variables
(`ONPREM_S3_*`, `OLF_STATE_*`); one key serves every component, a limitation of
the slice (see [Your own S3 store](../../docs/reference/deployment-profile.md#your-own-s3-store-onprem)).
`olf infra deploy` also needs a project-code image reference a registry can
serve; the published example is used by default.

## Drills

Run them on a deployed lab. `ID` is an entry of `terraform output node_instance_ids`.

| Drill | Command | Expected |
| --- | --- | --- |
| Node loss | `ovhcloud cloud instance stop <ID of node 2>` (`start <ID>` to undo) | The node goes `NotReady` within about a minute and the pods on it are rescheduled. A Longhorn volume that was attached to it detaches and reattaches on another node: its pod runs again once Longhorn has rebuilt the replica. |
| Longhorn reattach | Delete a pod that uses a Longhorn PVC while its node is stopped | The pod starts on another node with its data. |
| Server loss, quorum kept | Stop one node | The API keeps answering and accepting writes with two of three etcd members. |
| Quorum lost | Stop two nodes | The API answers `ServiceUnavailable`; the VMs keep running. Start both to recover. |
| RKE2 smoke | Destroy, then create with `-var distribution=rke2`, copy `rke2.yaml`, run the deploy above | Three nodes `Ready`, Longhorn the default StorageClass, and the same deploy completes. |

The other drills of the [k3d lab](../onprem-k3d/README.md#drills) (Pod Security,
an existing ingress controller, customer data surviving teardown, lifecycle) apply
unchanged with `--kubeconfig` and `--context default` on the operator.

## Destroy

On the operator, remove OpenLakeForge first (`olf infra destroy --yes`; it leaves
the buckets, state and `customer-app`-style namespaces), then from the
workstation, with the same `-var` values as create:

```bash
terraform -chdir=tools/lab/onprem-k3s destroy -state="$PWD/.tmp/onprem-k3s.tfstate" \
  -var service_name="$OVH_CLOUD_PROJECT_SERVICE" \
  -var ssh_public_key="$(cat ~/.ssh/id_ed25519.pub)" \
  -var ssh_allowed_cidr="203.0.113.7/32"
rm -f .tmp/onprem-k3s.tfstate* .tmp/kubeconfig-onprem-k3s.yaml
```

Buckets that still hold objects or versions can refuse deletion; empty them
first if destroy reports that. Leftover check: list instances, private
networks (and their gateways), Object Storage buckets and users with the
`ovhcloud` CLI (`ovhcloud cloud --help` shows the exact subcommands of your
version, for example `ovhcloud cloud instance list`), and expect nothing named
`olf-lab-*`.

## Cost

Billed hourly, from creation to deletion, whether or not the VMs are used.
Check the current price list before you create; prices change:
<https://www.ovhcloud.com/en/public-cloud/prices/>. At the time of writing a
`b3-16` is about 0.12 EUR an hour (the figure given for #1600, not read from the
price list on 2026-12-12), so the three nodes alone are about 0.36 EUR an hour.
The operator VM, the gateway and Object Storage add to that: check their prices
before create.

## Limits

- Not applied or verified against a live account: the `ovh_cloud_project_instance`
  resource is in beta, and some of its arguments are only checked by
  `terraform validate`, not by a run.
- Nodes have no public IP, but the join token and the S3 keys are in the
  Terraform state and, for the token, in the instance metadata.
- Longhorn replicates on local disks. Node loss tests failover, not durability.
