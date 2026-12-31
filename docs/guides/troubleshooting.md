# Troubleshooting

How to see what a local deployment is running, fix the problems that most
often stop `olf infra deploy --provider local`, and collect evidence for a bug
report. Cloud-specific problems are at the end of
[Deploy to AWS](cloud/deploy-to-aws.md#troubleshooting),
[Deploy to Azure](cloud/deploy-to-azure.md#troubleshooting),
[Deploy to Scaleway](cloud/deploy-to-scaleway.md#troubleshooting) and
[Deploy to OVHcloud](cloud/deploy-to-ovhcloud.md#troubleshooting).

Most fixes end the same way: `olf infra deploy` reconciles what exists, so running it
again is safe.

```bash
olf infra deploy --provider local
```

## Check the deployment

```bash
olf infra status --provider local
```

| Part | Shows |
| --- | --- |
| A note, when sign-in is off | `Authentication is off.`, plus the OpenMetadata login on Full |
| `URLs` | One line per service route |
| `Pods`, `Services`, `PVCs` | One block for `olf-system`, then one per stage namespace (`olf-dev`, ...) |
| `Certificates not Ready` | With HTTPS, every route certificate that is not issued; `none` when all are |

Start from a pod that is not `Running` or `Completed`, or a PVC that is not
`Bound`. `--stage prod` selects another stage and `--json` prints the same
report as JSON.

Before a first deploy, `olf infra doctor` checks the host without changing anything.
Each line reads `PASS` or `FAIL`:

```bash
olf infra doctor --provider local --phase foundation
```

## Use kubectl

`olf` keeps the cluster's credentials in its own kubeconfig, so your
`~/.kube/config` is untouched. Set it, with the kubectl `olf` manages, in each
shell:

```bash
export KUBECONFIG="$HOME/.openlakeforge/state/local/kubeconfig.yaml"
KUBECTL="$(olf toolchain path kubectl)"
```

Use `$OLF_HOME/state/local/kubeconfig.yaml` if you set `OLF_HOME`. The context
is `kind-openlakeforge-local`.

## Docker is unavailable

`olf infra deploy` stops with `Docker is not reachable at ...`, or cannot
create the cluster or build images. Start your Docker engine, check that
`docker ps` works, and run `olf` from that same shell.

## The kind cluster was deleted outside olf

After `kind delete cluster`, a Docker data reset or a machine rebuild, the
Terraform state `olf` kept still records a cluster that is gone. `olf infra
deploy` notices that no kind cluster of that name is running, deletes the
foundation and platform state files it names, and creates the cluster again.
`olf infra destroy` does the same and stops, because nothing is left to
destroy. Either way, no manual state cleanup is needed.

## A tool is missing

`olf` provisions Terraform, Helm, kubectl and kind itself, so a missing tool is
usually Docker. `olf infra doctor --provider local --phase foundation` names the
tool and the reason. A managed tool that cannot be downloaded needs network
access to its release host; with `OLF_TOOLCHAIN_MODE=host`, the tool must be on
your `PATH`.

## Ports 80 or 443 are in use

`olf infra deploy` stops before it creates the cluster with
`127.0.0.1:80 already in use` (or `:443`). Find the process, stop it and deploy
again:

```bash
lsof -nP -iTCP:80 -sTCP:LISTEN
```

`olf infra forward` needs its own ports free: 3000, 8080, 8088, 8181, 8585, 8888,
9000 and 9333.

## The cluster is unreachable

```bash
"$KUBECTL" --context kind-openlakeforge-local cluster-info
```

If it fails and `docker ps --filter name=openlakeforge-local` lists no node
containers, the Docker engine was reset. Recreate the cluster, the platform
and your code:

```bash
olf infra deploy --provider local --phase foundation
olf infra deploy --provider local --phase platform
olf infra deploy --provider local --phase artifacts
```

On Scaleway, OVHcloud, AWS or Azure, `olf infra destroy` stops and says that
the Kubernetes API does not answer: the platform cannot be destroyed without
it. If the cause is your own access (credentials, or an address the API does
not allow), fix it and run the destroy again. If the API stays down, this
destroys the cluster, so that its nodes stop billing:

```bash
olf infra destroy --provider scaleway --phase foundation --force
```

Use your own provider's name. If that command stops on a network that is still
in use, remove the resources in it and run it again. The platform's cloud
resources stay, and you remove them by hand: the message lists those that the
platform's Terraform state records. On OVHcloud, also remove the buckets and
users that olf made outside Terraform. Load balancers and volumes that the
cluster itself created are not in that state either and can outlive it and stay
billed, so check the cloud account for them.

## A pod does not start

Find it in `olf infra status`, then read why. Use the namespace it is listed under:

```bash
POD="<name of the failing pod>"
"$KUBECTL" --context kind-openlakeforge-local describe pod "$POD" -n olf-system
"$KUBECTL" --context kind-openlakeforge-local logs "$POD" -n olf-system
```

For a pod with several containers, add `-c "<container name>"` to `logs`.

## Image pulls are slow or fail

`olf infra deploy` pre-fetches the large images into the kind nodes. After a failed
pull, run that step alone, then deploy again:

```bash
olf infra deploy --provider local --phase prefetch
```

A network that intercepts HTTPS, such as a corporate proxy, makes the pulls
fail with `x509: certificate signed by unknown authority`. Configure your
Docker engine to trust your organization's CA, check that `docker pull` works,
then run the prefetch step again.

## Trino fails at random with Not authorized on WSL2

Queries, dbt models or maintenance runs fail now and then with `Not authorized`
or `Failed to load table`, each time in a different place. On WSL2 this can mean
two services set the clock: Hyper-V time sync and `systemd-timesyncd`. The clock
steps back every half minute. Polaris accepts up to 5 s of skew on the tokens it
issued, so a step larger than that makes it reject a token issued just before
it. `olf infra doctor` lists a second time source under `WSL clock`. WSL takes
its time from Windows, so stop the second service:

```bash
sudo systemctl disable --now systemd-timesyncd
```

## A browser or curl cannot open a service

With the default plain-HTTP routes there is nothing to trust. If the profile sets
`spec.access.tls: local-ca`, the browser must trust the local CA (`olf infra
access trust`). Command-line tools may need `--resolve` for `*.localhost` names. See
[Access the services](local-installation.md#access-the-services). With sign-in
on, see [Troubleshoot sign-in](identity/connect-github.md#troubleshooting).

## The deployment has drifted

If `olf infra deploy` fails on half-created resources, run it again first. To rebuild
only the platform and keep the cluster:

```bash
olf infra destroy --provider local --phase platform
olf infra deploy --provider local --phase platform
olf infra deploy --provider local --phase artifacts
```

For a clean start, run `olf infra destroy --provider local`, which deletes all data.

### Unexpected Identity Change

A Kubernetes resource whose create failed after the object existed (a rollout
or Job wait that timed out) can be stored with an empty identity. Every later
apply or destroy then stops with `Error: Unexpected Identity Change`, or with
`Error: Invalid provider configuration` on `olf` 0.9.0-beta.1 and earlier.
`olf infra deploy` and `olf infra destroy` remove that empty identity first, on
every provider and wherever the state is kept, so upgrade `olf` and run the
command again. The deploy then replaces the resource and waits for it again: if
it still does not start, look at its pod first.

## On your own cluster (onprem)

Find the failing step with `olf infra status` and `kubectl -n olf-system get pods -o wide`, then match the symptom. Every `kubectl` command in this section means `kubectl --kubeconfig <path> --context <ctx>`, the kubeconfig and context olf uses (the first row's order).

| Symptom | Cause and fix |
| --- | --- |
| `provider 'onprem' needs spec.provider.cluster.context in the profile` | The profile names no kube context. Set `spec.provider.cluster.context`. olf reads the kubeconfig from `--kubeconfig-path`, then `ONPREM_KUBECONFIG_PATH`, then `KUBECONFIG`, then `~/.kube/config`. |
| `... (kubeconfig <path>); nothing was changed.` | The context is missing from that kubeconfig, or the cluster is unreachable. Check with `kubectl --kubeconfig <path> --context <ctx> get nodes`. |
| `namespace '<ns>' already exists in cluster '<ctx>' without olf's labels ...` | The namespace is not olf's to adopt, because a later destroy would delete it. Rename or remove it, or pick another profile name or stage. |
| `This cluster does not enforce ... NetworkPolicy ...` | The CNI does not enforce NetworkPolicy, so default-deny policies would be inert. Use a CNI that does (Cilium, Calico). Ignore the closing sentence about the local provider and kindnet. |
| `namespace '...' never got its default ServiceAccount` | The cluster's controller manager is not creating ServiceAccounts. Check the controller manager, then deploy again. |
| `namespace '...' exists in cluster '<ctx>' and is not the NetworkPolicy check's` | Something else owns that namespace. Rename or remove it, then deploy again. |
| `BUILD_SUPERSET_IMAGE builds Superset and loads it into kind ...` or `BUILD_PLATFORM_API_IMAGE builds the platform API ...` | Onprem has no `kind load`, so every image comes from a registry. Unset the variable. |
| `...platform-api:src-<hash> is not published ...` | A source checkout deploys the platform API image of its sources. Wait a few minutes after a merge to `main`; for other sources see [images/platform-api](../../images/platform-api/README.md). |
| `ImagePullBackOff` | The nodes cannot reach the registry (proxy, firewall, DNS or a missing pull secret). `kubectl describe pod <pod> -n <namespace>` shows the pull error. |
| A PVC stays `Pending` | The cluster has no default StorageClass. Set one, or name an existing class in `spec.storage.storage_class` in the profile. |
| A pod stays `Pending` after a node went down | Its `local-path` volume is pinned to that node by node affinity, so the pod waits for the node to come back. See the [lab drills](https://github.com/OpenLakeForge/openlakeforge/blob/main/tools/lab/onprem-k3d/README.md#drills). |
| `StorageClass '<name>' keeps each volume on one node, so if that node stops, the pods on it ... wait for it to return.` | The class is K3s `local-path` and the cluster has more than one node. Choose a CSI StorageClass that replicates volumes (for example Longhorn) with `spec.storage.storage_class`, or accept that a lost node stops its pods until it returns. |
| A pod is rejected on creation | Pod Security `restricted` refused it. See [Pod Security (onprem)](../reference/deployment-profile.md#pod-security-onprem). |
| Traefik answers 404 | The Host does not match, or DNS does not point at the node running Traefik. Find the node with `kubectl -n olf-system get pods -o wide`. |
| Ports 80 and 443 are taken | K3s ships its own Traefik. Start the servers with `--disable=traefik`. |
| A sign-in error or redirect loop | See [Troubleshoot sign-in](identity/connect-github.md#troubleshooting). |
| The browser distrusts the certificate | Run `olf infra access trust` and follow what it prints. |
| ``another operator holds the Terraform state lock; `olf infra state status` shows who.`` | Wait for that operator. On the Kubernetes backend `state status` shows the holder (the Lease); on S3 it shows only whether a lock exists. See [Exporting, restoring and moving state](../reference/deployment-profile.md#exporting-restoring-and-moving-state-onprem). |
| A service crash-loops | Read its archived logs with `olf logs` ([CLI reference](../reference/cli.md)), or `kubectl logs <pod> -n <namespace>`. |

## Collect diagnostics

`olf infra diagnostics collect` writes a directory of text files for a bug report. A
command that fails is recorded in its own file, and the rest still run:

```bash
export KUBECONFIG="$HOME/.openlakeforge/state/local/kubeconfig.yaml"
olf infra diagnostics collect olf-diagnostics-dev \
  --namespace olf-dev --kube-context kind-openlakeforge-local
```

Repeat it with `--namespace olf-system` for the shared services. The directory
holds host disk and memory, `docker system df`, cluster nodes, pods and events,
and for the namespace its workloads, events, pod descriptions and the last 200
log lines of every container.

> [!WARNING]
> Logs and descriptions can contain hostnames and project names. Read the files
> before you attach them to a public issue.

## Check it worked

```bash
olf infra status --provider local
```

Every pod is `Running` or `Completed`, and
`olf infra e2e run --env local --suite full` ends without an error.
