# Operate OpenLakeForge on your own cluster

What to do after the first deploy on the `onprem` provider: upgrade, back up,
recover from a stopped deploy, and what to expect when a node or pod is lost.
Everything here was run on a lab of K3s with three servers and two agents
(#50). It is not a promise for other clusters.

## Upgrade

Back up first ([below](#back-up-and-restore)). Then install the new release of
`olf` and deploy with the same profile:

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
- After the whole cluster was stopped and started, every olf pod was ready
  about 80 seconds after the start, and the table still answered.
- Nothing here claims high availability. #803 tracks it.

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
