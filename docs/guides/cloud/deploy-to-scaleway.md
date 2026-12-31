# Deploy to Scaleway

How to run your project in your own Scaleway project: Kapsule for Kubernetes,
Scaleway Object Storage for the lakehouse buckets and for Terraform state, and
the same in-cluster Polaris catalog and PostgreSQL as the local platform. Your
`lakehouse_code/` does not change; only the Deployment Profile does.

> [!WARNING]
> A deployment creates billable resources. Read
> [Limitations and costs](#limitations-and-costs) first, and tear it down when
> you are done.

## Prerequisites

- An initialized project (`olf init`) and `olf` installed as in
  [Install and configure a local deployment](../local-installation.md).
- A running Docker engine: the deploy builds the project image and downloads
  DuckDB extensions from `extensions.duckdb.org`.
- A registry the cluster can pull your project image from, such as a public
  GHCR package, and push access to it from this machine.
- A Scaleway project that holds only this deployment: the bucket policies
  `olf` creates protect the buckets they cover, and any other bucket without
  a policy in the same project is open to every workload key.
- An IAM application with an API key dedicated to the deployment. The live run
  used `AllProductsFullAccess` scoped to that project, plus `IAMManager` at
  organization scope, because `olf` creates and deletes one API key per
  workload. Give the key an expiry.
- A machine that reaches the Kapsule API on TCP 6443. Some networks allow only
  80 and 443; check once the cluster exists with `nc -vz <host> 6443`
  (`Test-NetConnection <host> -Port 6443` on Windows).

You do not need the Scaleway CLI, Terraform, Helm or kubectl: `olf` uses its
own pinned tools.

## 1. Authenticate

Credentials come from the environment only; there is no login command:

```bash
export SCW_ACCESS_KEY=<access key>
export SCW_SECRET_KEY=<secret key>
export SCW_DEFAULT_PROJECT_ID=<project id>
export SCW_DEFAULT_ORGANIZATION_ID=<organization id>
```

Check that Scaleway accepts them:

```bash
olf infra auth status --provider scaleway
```

## 2. Point the profile at Scaleway

Edit `openlakeforge.yaml`:

```yaml
spec:
  provider:
    type: scaleway
    region: nl-ams
  project:
    image:
      repository: ghcr.io/your-org/your-project/project-code
  stages:
    dev:
      enabled: true
```

- `region` is required. Use `nl-ams`: Kapsule in `fr-par` may be unavailable
  for capacity (the API answers `K8SClustersTypeKapsule quota 0/0`; see
  [`spec.provider`](../../reference/deployment-profile.md#specprovider)).
- `spec.project.image.repository` is required: Scaleway has no default
  registry.
- Do not set `spec.storage.size`: the object store is managed, so there is
  nothing to size.
- The profile `name` becomes the bucket prefix. Bucket names are global to all
  Scaleway customers, so pick one nobody else has, of at most 31 characters.

Choose how you reach the platform, in `spec.access`
([reference](../../reference/deployment-profile.md#specaccess)):

| Mode | Profile | Reach it with |
| --- | --- | --- |
| Forwarded | `base_domain` ending in `.localhost`, `tls: none`, no `spec.identity` | `olf infra forward` |
| Published | a public `base_domain`, `tls: acme`, `acme_email`, and `spec.identity` | `https://<service>.<base_domain>` |

```bash
olf profile validate --project .
```

## 3. Optional configuration

The node type and count follow the profile's `query.size`; see
[node pool](../../reference/deployment-profile.md#sizes-and-the-node-pool). To
choose them, or the root disk of each node, set
[`spec.cluster.nodes`](../../reference/deployment-profile.md#specclusternodes):

```yaml
spec:
  cluster:
    nodes:
      disk_gb: 150
```

Without `disk_gb` the disk is Kapsule's default, 20 GB. Floe downloads source
files there. Changing it replaces the node pool, so set it before the first
deploy. With `jobs.size: large`, 1 GB Parquet files loaded up to 2.1 TB on
150 GB per node (three PRO2-S, about 0.06 EUR per hour for the disks at SBS
5K); 10 GB files were evicted even at 150 GB.

## 4. Deploy

Create the remote Terraform state bucket first. It is versioned and readable
only by your key's principal:

```bash
olf infra state init
olf infra deploy
```

`olf infra state status` shows the bucket, its versioning and which scopes
hold a state or a lock. Creating the cluster takes most of the time.

**Published access** takes two deploys, because your names must point at an address
Scaleway chooses:

1. `olf infra deploy` creates the cluster and the platform's LoadBalancer, prints
   its public address, then stops because GitHub sign-in is not connected yet.
2. Point two DNS A records, `<base_domain>` and `*.<base_domain>`, at that
   address. Use DNS only, with no CDN proxy in front. With no domain of your own,
   set `base_domain` to the `<ip-with-dashes>.sslip.io` name `olf` prints; use it
   for test sessions only.
3. `olf infra github connect` creates the GitHub App for that domain: see
   [Connect GitHub](../identity/connect-github.md#scaleway-and-ovhcloud).
4. `olf infra deploy` again. It keeps the address, and warns first if your names
   do not point at it yet.

The LoadBalancer is billed from the first deploy until `olf infra destroy`.

Certificates are issued once the names resolve. A `.dev` or other
HSTS-preloaded domain is refused by browsers until its certificate exists. If
challenges stay pending with `no such host`, restart CoreDNS with `olf`'s own kubectl and the deployment's kubeconfig (from a
source checkout, the kubeconfig is `<project>/.tmp/kubeconfigs/scaleway.yaml`
instead; see [`--kubeconfig-path`](../../reference/cli.md)):

```bash
KUBECTL="$(olf toolchain path kubectl)"
export KUBECONFIG=~/.openlakeforge/state/scaleway/kubeconfig.yaml
"$KUBECTL" -n kube-system rollout restart deployment coredns
```

Every stage has its own Trino. A deployment made with one shared Trino moves on
the next `olf infra deploy`: queries stop while it runs, and the Trino host
changes from `trino.<base_domain>` to `trino-<stage>.<base_domain>`, which needs
its own DNS record if you have no `*.<base_domain>` record.

## 5. Open and validate the platform

With forwarded access, port-forward the services and stop with Ctrl-C:

```bash
olf infra forward
```

Run the end-to-end suite after you stop `olf infra forward`: `olf` runs one
command at a time.

```bash
olf infra e2e run --env scaleway
```

It ends with `... e2e validation passed.`

### Query as a signed-in person

A published deployment with GitHub sign-in serves the platform API and each
stage's Trino, so a person needs the project's Deployment Profile and no
kubeconfig. `olf runs list` needs the `data-engineer` role; what `olf query`
reads depends on [your role](../../reference/roles-and-permissions.md#what-each-role-reads-and-writes).

```bash
olf login
olf runs list --stage dev
olf query --stage dev "SHOW SCHEMAS"
```

The portal's queries go through the same API. Neither path has been run against
a live Scaleway deployment yet. See
[Query as yourself](../../reference/cli.md#query-as-yourself) and
[Read the platform](../../reference/cli.md#read-the-platform).

## 6. Tear down

```bash
olf infra destroy
```

Destroy empties the data and ops buckets itself. Before it changes anything it
lists the buckets that hold objects and asks:

```text
This permanently deletes 1,284 objects in 7 buckets (<names>). Continue?
```

Pass `--empty-buckets` to skip the question; without a terminal and without the
flag, destroy refuses and changes nothing. `--yes` never empties buckets. It
then stops the platform's bucket writers, so nothing refills a bucket, and
Terraform deletes the objects with the buckets.

The state bucket survives destroy. Delete it with the operator key when you
are done, before you delete the IAM application.

## Limitations and costs

| Area | Today |
| --- | --- |
| Maturity | Supported in the beta ([lifecycle stages](../../release/releasing.md#lifecycle-stages)). Deploy, full e2e and destroy passed in `nl-ams` on 2026-12-11 with the Slim preset. The e2e drills and the pipeline walkthrough run on local kind only, and the upgrade drill that gates each tag runs on `local`. |
| Clusters | One Kapsule cluster per Scaleway project. |
| Stages | Validated with DEV only. |
| Storage | Scaleway Object Storage has no STS: Trino reads with the stage's key, held in a Secret ([storage identities](../../reference/storage-identities.md#how-keys-are-made-on-scaleway)). |
| State | Remote, in a Scaleway bucket; the foundation state holds the cluster's admin kubeconfig. |

The main running costs are the Kapsule nodes (set by `query.size`, see the
[node pool](../../reference/deployment-profile.md#sizes-and-the-node-pool)), the
load balancer when published, and Object Storage. They accrue until
`olf infra destroy` finishes.

Monthly cost of the nodes at list price, 730 hours, read from Scaleway's public
catalog on 2026-12-11 (Scaleway announces price changes for 2027-01-01):

| `query.size` | Nodes | Per month |
| --- | --- | --- |
| `small` | 2 × DEV1-XL (€0.065076/h) | about €95 |
| `medium` | 3 × DEV1-XL | about €143 |
| `large` | 3 × PRO2-S (€0.22338/h) | about €489 |

On top of the nodes:

- The Kapsule control plane (Mutualized) is free.
- A published deployment adds an LB-S load balancer, about €17 a month, plus
  its IP.
- Block Storage SSD volumes cost about €0.095 per GB a month.
- Object Storage (Standard, Multi-AZ) costs about €0.016 per GB a month.

A full deploy, e2e and destroy of `small` in `nl-ams` cost about €0.30. See
[Scaleway's pricing](https://www.scaleway.com/en/pricing/) for current prices.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `Scaleway credentials are incomplete` | Export the four `SCW_*` variables from step 1. |
| `K8SClustersTypeKapsule (0/0)` | Kapsule is not open to you in that region. Validate a payment method, or use `nl-ams` from a new project directory and profile name. |
| `BucketAlreadyExists` | The profile `name` is taken: bucket names are global. Choose another. |
| The deploy hangs or fails reaching the cluster | Your network blocks TCP 6443. Run from one that allows it. |
| An error naming `olf infra state init` | Run it, then retry. |
| `olf infra destroy` stopped partway, for example on a lost connection | Run the same command again. If it says the cluster is already gone, check that the platform buckets are gone too, then run the `--phase foundation` command it prints. |
| Certificates stay pending with `no such host` | Restart CoreDNS as in step 4. |

To promote revisions from CI, see
[CI/CD and environment promotion](../promote-dev-to-prod.md).
