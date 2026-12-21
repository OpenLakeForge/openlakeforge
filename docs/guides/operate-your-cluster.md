# Operate OpenLakeForge on your own cluster

What to do after the first deploy on the `onprem` provider: upgrade, back up,
recover from a stopped deploy, and what to expect when a node or pod is lost.
Everything here was run on the k3d lab of K3s with three servers and two agents
(#50), and the node-loss and teardown drills on three real K3s VMs with
Longhorn (#804). It is not a promise for other clusters.

## Upgrade

Back up first ([below](#back-up-and-restore)). Then install the new release of
`olf`. If the profile sets `spec.platform.version`, change it to the new release
line: `deploy`, `plan` and `destroy` refuse a different `olf` until you do. Then
deploy with the same profile:

```bash
olf infra deploy
```

A second deploy with nothing changed plans "No changes. Your infrastructure
matches the configuration." The lab upgrade went from one commit to the next,
because no release ships `onprem` yet. After it the Iceberg table answered the
same query and no durable Secret had changed.

## Back up and restore

See [Back up and restore a local deployment](backup-and-restore.md). On a
rebuilt platform, the order is backup, destroy, `olf infra platform apply
--phase platform`, then `olf infra restore`.

## A deploy that stops

Run `olf infra deploy` again. A deploy killed during the platform plan, and
the rerun after it, finished without a lock error.

If another operator holds the Terraform state lock, the deploy fails with:

```text
another operator holds the Terraform state lock; `olf infra state status` shows who.
```

Ctrl-C stops a deploy cleanly: `olf` passes it to Terraform, which finishes
what it is doing, saves the state and releases the lock. Run the same command
again to continue. A second Ctrl-C kills Terraform at once and can lose state.

## Node and pod loss

- A `local-path` volume is pinned to the node it was created on. If that node
  stops, its pod waits for the node to come back. Kubernetes cannot move it.
- A deleted `postgresql-0` pod came back ready in about 20 seconds with its
  data.
- OpenSearch has no volume, so a restart of the node or pod that runs it
  empties OpenMetadata search and the asset lists of the data products. The
  entities are safe in PostgreSQL. Run `olf infra deploy` to rebuild the
  search index; see [Search](backup-and-restore.md#search).
- After the whole cluster was stopped and started, every olf pod was ready
  about 80 seconds after the start, and the table still answered.

On three real K3s VMs with Longhorn, the node that ran `postgresql-0` and the
Trino coordinator was powered off:

| Time | What happened |
| --- | --- |
| +65 s | The node is NotReady. The API stays up, with 2 of 3 etcd members. |
| After the 300 s toleration | Trino moves to another node. `postgresql-0` stays Terminating. |
| +468 s | Queries fail: Polaris cannot mint tokens without PostgreSQL. |
| +525 s | With the node powered back on, it is Ready. |
| +542 s | All pods are Running, the Longhorn volume is reattached and queries return. |

Queries stay down until that node returns or you step in. If it will not
come back, delete the stuck pod so the StatefulSet recreates it on another
node. Name the profile's cluster explicitly: without `--context`, `kubectl`
acts on the kubeconfig's current context, which may be another cluster.

```bash
KUBECONFIG_PATH=~/.kube/config   # the kubeconfig olf reads
CONTEXT=my-k3s                   # spec.provider.cluster.context in your profile
kubectl --kubeconfig "$KUBECONFIG_PATH" --context "$CONTEXT" \
  -n olf-system delete pod postgresql-0 --force --grace-period=0
```

Set both variables as in
[Deploy to your own Kubernetes cluster](deploy-to-your-cluster.md#1-point-the-profile-at-your-cluster).

Longhorn then attaches the volume on the new node. That needs a healthy
replica of the volume on another node. This manual step was not run in the
drill.

Nothing here claims high availability. #1852 tracks it.

## Terraform state

`spec.state.backend` picks where the platform's Terraform state lives. See
[`spec.provider`](../reference/deployment-profile.md#specprovider) for the
fields and [Exporting, restoring and moving
state](../reference/deployment-profile.md#exporting-restoring-and-moving-state-onprem)
for moving it.

| Backend | Where the state is |
| --- | --- |
| `local` | `.tmp/onprem/platform.tfstate`, on the machine that runs `olf`. |
| `kubernetes` | A Secret and a Lease in a namespace of your cluster that you create. |
| `s3` | `openlakeforge/<metadata.name>/platform.tfstate` in a versioned bucket of your own S3 store. |

`olf infra destroy` kept the state Secret and Lease (`kubernetes`) and the
state buckets (`s3`). Not exercised for `local`.

Do not keep the state in olf's own SeaweedFS. Destroy removes SeaweedFS, so
the state would sit in a component whose lifecycle it controls (#905). State
is lost when its store is, so take `olf infra state export` after each deploy
you cannot redo, and keep the file off the cluster. It holds secrets in plain
text.
