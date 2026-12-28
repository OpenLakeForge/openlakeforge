# Deploy to your own Kubernetes cluster (K3s)

How to run your project on a Kubernetes cluster you already operate, from an
empty cluster to the sign-in page. `olf` creates no cluster: it deploys the
same in-cluster platform as the local install (SeaweedFS or your own S3 store,
Polaris, PostgreSQL) into namespaces of its own. Your `lakehouse_code/` does
not change; only the Deployment Profile does.

> [!NOTE]
> On-prem K3s is supported in the beta, for what was tested: K3s
> v1.36.7+k3s1 with 3 servers on embedded etcd, all able to run workloads,
> Longhorn as the StorageClass, your own S3-compatible store (OVHcloud Object
> Storage through `s3_compatible`) with the S3 state backend, the Slim preset
> and private access (#804). The k3d lab in `tools/lab/onprem-k3d` (3 servers,
> 2 agents, `local-path`, in-cluster SeaweedFS) is tested too. The Full preset
> with sign-in passed the end-to-end suite in that lab, with one stage and an
> external S3 store. It has not been run on real VMs (#1867). There is no high
> availability (#1852).
> Read [Limitations](#limitations) first.

## Prerequisites

- An initialized project (`olf init`) and `olf` installed as in
  [Install and configure a local deployment](local-installation.md).
- A K3s cluster. Two setups are tested:
  - Three real VMs: K3s v1.36.7+k3s1, 3 servers on embedded etcd, all able to
    run workloads, Longhorn as the only default StorageClass, no cloud
    controller or CSI from a provider (#804).
  - The k3d lab: 3 servers and 2 agents, the `local-path` StorageClass and
    kube-router network policy.

  RKE2 v1.36.7+rke2r1 (Canal, its bundled ingress-nginx disabled, Longhorn)
  passed a smoke test on the same VMs. Other distributions are untested.
- A node network outside the K3s and RKE2 default pod CIDR 10.42.0.0/16 and
  service CIDR 10.43.0.0/16. In the VM run, a node subnet inside 10.42.0.0/16
  cut the node off.
- A kubeconfig context with cluster-admin-level rights. `olf` creates
  namespaces, NetworkPolicies and resources backed by CRDs (cert-manager), so
  a namespace-only role is not enough.
- A StorageClass: the cluster's default, or one you name with
  [`spec.storage.storage_class`](../reference/deployment-profile.md#specquery-and-specstorage).
- No other ingress controller on ports 80 and 443 before you add `spec.access`.
  Stock K3s runs its own Traefik in `kube-system` on those ports, and `olf`
  installs its own on hostPorts 80 and 443, so they conflict. `olf` does not
  check for this (#802). Start every K3s server with `--disable=traefik` (or
  `disable: [traefik]` in `/etc/rancher/k3s/config.yaml`), restart it, and
  check that `kubectl -n kube-system get svc traefik` finds nothing. The lab
  does this.
- A cluster that enforces NetworkPolicy. K3s does, through kube-router; `olf`
  checks it before it deploys.
- Outbound access from the nodes to the image registries, and a registry the
  cluster can pull your project image from
  ([the onprem paragraph](../reference/deployment-profile.md#specprovider)).
- Resources: one Slim stage needs about 4 CPU, 16 GB of memory and 35 GB of
  disk ([Hardware](local-installation.md#hardware)). The lab runs Slim on
  small nodes capped at 4 GB each. On the three K3s VMs, Slim used 350m and
  2.7 Gi, 304m and 1.4 Gi, and 274m and 1.2 Gi (CPU and memory) per node. By
  namespace: `olf-dev` 131m and 1.26 Gi, `olf-system` 183m and 363 Mi,
  Longhorn 204m and 657 Mi, the log collector 19m and 67 Mi. RKE2 used more
  (471m to 824m and 1.9 to 2.1 Gi per node) for Canal and its control plane.
  In the k3d lab, Full with one stage and sign-in used 0.6 CPU and 7.2 GiB when
  idle. Its pods request 3.4 CPU and 9.0 GiB, and their memory limits add up to
  17.9 GiB.
  There is no capacity check yet (#327).

## 1. Point the profile at your cluster

Edit `openlakeforge.yaml`:

```yaml
spec:
  provider:
    type: onprem
    cluster:
      context: my-k3s          # a context name from your kubeconfig
  preset: slim
  stages:
    dev:
      enabled: true
  project:
    image:
      repository: ghcr.io/my-org/lakehouse-code
```

- `olf init` wrote a `spec.access` block (`tls: none`) and comments about it.
  Delete them: `.localhost` access is refused on on-prem. Step 3 adds the
  on-prem block back.
- `project.image.repository` is where `olf` pushes your project's image and the
  cluster pulls it from. Leave `project` out only to run the released example
  image (an unmodified project, a released package, an amd64 machine, no
  Spark); otherwise the deploy is refused
  ([`spec.project`](../reference/deployment-profile.md#specproject)).
- `cluster.context` is required. `olf` never reads the kubeconfig's current
  context. The kubeconfig is `--kubeconfig-path`, else `ONPREM_KUBECONFIG_PATH`,
  else the first path of `KUBECONFIG`, else `~/.kube/config`
  ([`spec.provider`](../reference/deployment-profile.md#specprovider)).
- Terraform state is local by default. To keep it in the cluster (a Secret and
  a Lease in a namespace you create) or in your own S3 bucket, set `spec.state`
  ([state backends](../reference/deployment-profile.md#specprovider),
  [moving state](../reference/deployment-profile.md#exporting-restoring-and-moving-state-onprem)).
- To use your own S3 store instead of SeaweedFS, set `spec.storage`
  ([Your own S3 store](../reference/deployment-profile.md#your-own-s3-store-onprem)).

```bash
olf profile validate --project .
olf infra doctor
```

`olf infra doctor` checks Terraform, kubectl, Helm, the kube context and that
the cluster can be given a project image. `olf` downloads its own pinned tools,
so install none of them.

## 2. Deploy and check

```bash
olf infra deploy
```

There is no foundation phase: the deploy runs the platform, then the artifacts.
A Slim deploy with access and sign-in took about 5½ minutes in the lab. Before
it changes anything, `olf` checks that:

- the cluster can be given a project image: a repository is named, or the
  released example is deployed;
- a customer S3 endpoint, if you set one, is usable;
- the context is reachable, or it stops and says "nothing was changed";
- no namespace with an `olf` name exists without `olf`'s labels, because a
  later destroy would delete it;
- the cluster enforces NetworkPolicy: it prints "Checking that the cluster
  enforces NetworkPolicy..." then "NetworkPolicy is enforced.".

`BUILD_SUPERSET_IMAGE` and `BUILD_PLATFORM_API_IMAGE` are refused, since there
is no node to load a build into.

Then look at the platform and run one query:

```bash
olf infra status
olf infra query "SHOW SCHEMAS"
```

## 3. Expose the platform

Without `spec.access` there is no ingress. Add it, then run `olf infra deploy`
again:

```yaml
spec:
  access:
    base_domain: olf.example.com
  identity:
    issuer: github
    github:
      organization: my-org
      teams:
        platform-admin: [olf-platform-admins]
      oauth_app_secret_ref:
        name: github-oauth-app
```

> [!WARNING]
> `spec.identity` is required with `spec.access` on on-prem. Traefik binds
> ports 80 and 443 on a node's own IP, so anyone who can reach that IP can
> send it any `Host`. Limit who reaches it with your network, and never run
> it without sign-in.

- `base_domain` must not end in `.localhost`. `tls` defaults to `local-ca`;
  `external` is refused on on-prem
  ([`spec.access`](../reference/deployment-profile.md#specaccess)).
- Before you deploy, point DNS A records for `<base_domain>` and
  `*.<base_domain>` at the IP of one node. With no domain of your own, use
  `<ip-with-dashes>.sslip.io` (`10-20-0-13.sslip.io` for `10.20.0.13`), for test
  sessions only. `olf` runs Traefik on the node whose address your machine
  resolves the name to. To use another node, change the records and run
  `olf infra deploy` again.
- If the name leads to a load balancer in front of the nodes, Traefik runs on any
  worker. Do not point the name at a tainted node, such as a dedicated control
  plane: Traefik cannot run there.
- `olf` leaves your cluster DNS alone, so the cluster must resolve the same
  names: pods use them to reach the sign-in service.
- The names are `<base_domain>` (the portal), `auth.`, `oauth2.`,
  `dagster-dev.` and `trino-dev.`.
- Sign-in uses a GitHub App with the callback
  `https://auth.<base_domain>/callback`. In a terminal, `olf infra deploy`
  creates the App in your browser: see
  [Connect GitHub](identity/connect-github.md#turn-on-sign-in). Without a
  browser, store an OAuth App's Secret as in
  [Use an OAuth App instead](identity/connect-github.md#use-an-oauth-app-instead),
  using this cluster's kubeconfig. The profile block is described in
  [`spec.identity`](../reference/deployment-profile.md#specidentity).

Then trust the CA that signs the routes. Each browser needs it:

```bash
olf infra access trust
```

Open `https://<base_domain>`: it redirects to GitHub sign-in.

## 4. Tear down

```bash
olf infra destroy --yes
```

It deletes only the namespaces labelled as `olf`'s for this profile and their
PVCs; PVs follow the StorageClass reclaim policy. It keeps every other
namespace, the Terraform state (a Kubernetes Secret and Lease, or your S3
object), CRDs, the StorageClass and your S3 buckets. Without `--yes` it shows
the same notice and asks.

## Limitations

| Area | Today |
| --- | --- |
| Maturity | Supported (K3s). RKE2 smoke-tested. The Full preset is tested in the k3d lab only. See [#804](https://github.com/OpenLakeForge/openlakeforge/issues/804) and [#1867](https://github.com/OpenLakeForge/openlakeforge/issues/1867). |
| Availability | No HA (#1852). Traefik runs on one node. PostgreSQL runs as one pod, so losing its node stops queries until the node returns ([what to do](operate-your-cluster.md#node-and-pod-loss)). |
| Upgrade, backup and failures | See [Operate OpenLakeForge on your own cluster](operate-your-cluster.md). |

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `nothing was changed` after an unreachable context | Check `cluster.context` and the kubeconfig `olf` reads (step 1). |
| A namespace "already exists ... without olf's labels" | Rename or remove it, or pick another profile name or stage. |
| The browser warns about the certificate | Run `olf infra access trust` and follow the commands it prints. |
| A `403` on the state object right after you created the S3 user policy | A new policy can take about a minute to apply on OVHcloud Object Storage. Wait, then rerun `olf infra deploy`. |

To promote revisions from CI, see
[CI/CD and environment promotion](promote-dev-to-prod.md).
