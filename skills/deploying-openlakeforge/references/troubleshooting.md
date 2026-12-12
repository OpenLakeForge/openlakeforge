# Troubleshooting a local deployment

Match the error, apply the fix, then run `olf infra deploy --provider local` again.
Every command here assumes the local provider and the default cluster name.

The kubeconfig below is the one an installed `olf` writes; in a source
checkout it is `.tmp/kubeconfigs/local.yaml` under the repository root.

| Symptom | Cause | Fix |
| --- | --- | --- |
| `Docker is not reachable at ...` (local `olf infra deploy`) | Docker is stopped, or `olf` runs in another shell | Start Docker, check `docker ps`, rerun `olf` from that shell |
| `127.0.0.1:80 already in use` (or `:443`) | Another process holds the port | Find it with `lsof -nP -iTCP:80 -sTCP:LISTEN`, stop it |
| A tool is missing | Usually Docker; managed tools download on first use | `olf infra doctor --provider local --phase foundation` names it. With `OLF_TOOLCHAIN_MODE=host` the tool must be on `PATH` |
| `x509: certificate signed by unknown authority` on image pulls | A proxy intercepts HTTPS | The person configures Docker to trust their CA, then `olf infra deploy --provider local --phase prefetch` |
| Image pulls slow or time out | Large images | `olf infra deploy --provider local --phase prefetch`, then deploy again |
| `olf infra forward` fails to bind | Its ports are taken | Free 3000, 8080, 8088, 8181, 8585, 8888, 9000 and 9333 |

## The cluster is unreachable

```bash
export KUBECONFIG="${OLF_HOME:-$HOME/.openlakeforge}/state/local/kubeconfig.yaml"
KUBECTL="$(olf toolchain path kubectl)"
"$KUBECTL" --context kind-openlakeforge-local cluster-info
```

If that fails and `docker ps --filter name=openlakeforge-local` lists no
containers, Docker was reset and the cluster is gone, with every table in it.
`olf infra deploy` alone does not recreate it: the foundation's Terraform state
still records the cluster. With the person's approval, clear that state, then
deploy everything:

```bash
olf infra destroy --provider local --phase foundation
olf infra deploy --provider local
```

With the cluster gone, the foundation destroy only drops it from state; it
refuses to run while the cluster still exists with platform namespaces in it.

## A pod does not start

Find the pod and its namespace in `olf infra status --provider local --json`, then:

```bash
"$KUBECTL" --context kind-openlakeforge-local describe pod "<pod>" -n "<namespace>"
"$KUBECTL" --context kind-openlakeforge-local logs "<pod>" -n "<namespace>"
```

Shared services run in `olf-system`; each stage's Dagster and Superset run in
`olf-<stage>`.

## The deployment has drifted

When a deploy keeps failing on half-created resources, rebuild only the
platform and keep the cluster. This deletes the platform's data, so ask first:

```bash
olf infra destroy --provider local --phase platform
olf infra deploy --provider local --phase platform
olf infra deploy --provider local --phase artifacts
```

## Collect evidence for a bug report

```bash
export KUBECONFIG="${OLF_HOME:-$HOME/.openlakeforge}/state/local/kubeconfig.yaml"
olf infra diagnostics collect olf-diagnostics --namespace olf-system --kube-context kind-openlakeforge-local
```

Repeat with `--namespace olf-dev` for a stage. The files can contain hostnames
and project names: tell the person to read them before attaching them to a
public issue.
