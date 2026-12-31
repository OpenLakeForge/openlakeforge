# Deploy to OVHcloud

How to run your project in your own OVHcloud Public Cloud project: Managed
Kubernetes (MKS) for Kubernetes, OVHcloud Object Storage for the lakehouse
buckets and for Terraform state, and the same in-cluster Polaris catalog and
PostgreSQL as the local platform. Your `lakehouse_code/` does not change; only
the Deployment Profile does.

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
- An OVHcloud Public Cloud project that holds only this deployment, and its
  project id (`OVH_CLOUD_PROJECT_SERVICE`). OVHcloud has no bucket policies, so
  `olf` cannot restrict a bucket by principal there.
- An IAM service account (OAuth2 client id and secret) with a policy on that
  project. `olf` and the job that mints the workload storage keys use it to
  create and delete one Public Cloud user per workload, so the policy must
  allow these actions on the project: `publicCloudProject:apiovh:user/get`,
  `user/create`, `user/delete`, `user/policy/create`, `user/s3Credentials/create`,
  `user/s3Credentials/get`, `user/s3Credentials/delete` and `region/storage/get` (destroy
  lists the buckets with it when the platform key is gone), plus the rights to
  create and delete the cluster and its node pool. A service account made for
  an earlier `olf` may lack `user/s3Credentials/delete`: add it before you
  deploy again.
- An S3 access key and secret for a Public Cloud user in that project, the
  operator key. `olf` uses it for the Terraform state bucket only
  ([storage identities](../../reference/storage-identities.md#ovhcloud-object-storage)).
- The `ovh-eu` endpoint: it is the only one `olf` supports.

You do not need the OVHcloud CLI, Terraform, Helm or kubectl: `olf` uses its
own pinned tools.

## 1. Authenticate

Credentials come from the environment only; there is no login command:

```bash
export OVH_ENDPOINT=ovh-eu        # optional: ovh-eu is the default and the only value accepted
export OVH_CLIENT_ID=<service account client id>
export OVH_CLIENT_SECRET=<service account client secret>
export OVH_CLOUD_PROJECT_SERVICE=<project id>
export OVH_S3_ACCESS_KEY=<operator S3 access key>
export OVH_S3_SECRET_KEY=<operator S3 secret key>
```

Check that OVHcloud accepts them:

```bash
olf infra auth status --provider ovhcloud
```

## 2. Point the profile at OVHcloud

Edit `openlakeforge.yaml`:

```yaml
spec:
  provider:
    type: ovhcloud
    region: GRA11
  project:
    image:
      repository: ghcr.io/your-org/your-project/project-code
  stages:
    dev:
      enabled: true
```

- `region` is required: the Managed Kubernetes region, such as `GRA11`. The
  Object Storage region is derived from it
  ([`spec.provider`](../../reference/deployment-profile.md#specprovider)).
- `spec.project.image.repository` is required: OVHcloud has no default
  registry.
- Do not set `spec.storage.size`: the object store is managed, so there is
  nothing to size.
- The profile `name` becomes the bucket prefix. Pick one that is yours; see
  [`name`](../../reference/deployment-profile.md) for the length limit.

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

The node type and count follow the profile's `query.size`. The default `small`
is 2 nodes of `b3-16`. See
[node pool](../../reference/deployment-profile.md#sizes-and-the-node-pool). To
choose them, set `type` or `count` in
[`spec.cluster.nodes`](../../reference/deployment-profile.md#specclusternodes);
the flavor fixes the disk. The cluster uses the free MKS plan.

## 4. Deploy

Create the remote Terraform state bucket first. It is versioned and private to
the operator's S3 user:

```bash
olf infra state init
olf infra deploy
```

Once the cluster answers, the deploy waits up to 10 minutes for every node to be
`Ready` and schedulable, and stops with the node's name when one is not (see
[Troubleshooting](#troubleshooting)).

`olf infra state status` shows the bucket, its versioning, whether its ACL is
still private and which scopes hold a state or a lock. Creating the cluster
takes most of the time.

**Published access** takes two deploys, because your names must point at an address
OVHcloud chooses:

1. `olf infra deploy` creates the cluster and the platform's LoadBalancer, prints
   its public address, then stops because GitHub sign-in is not connected yet.
2. Point two DNS A records, `<base_domain>` and `*.<base_domain>`, at that
   address. Use DNS only, with no CDN proxy in front. With no domain of your own,
   set `base_domain` to the `<ip-with-dashes>.sslip.io` name `olf` prints
   (`151-80-202-6.sslip.io` for `151.80.202.6`); use it for test sessions only.
3. `olf infra github connect` creates the GitHub App for that domain: see
   [Connect GitHub](../identity/connect-github.md#scaleway-and-ovhcloud).
4. `olf infra deploy` again. It keeps the address, and warns first if your names
   do not point at it yet.

The LoadBalancer is billed from the first deploy until `olf infra destroy`.

Certificates are issued once the names resolve. Inside the cluster, the routed
hosts resolve to Traefik's Service through the `openlakeforge.include` key of
`kube-system/coredns-custom`, so cert-manager's HTTP-01 self check does not
loop back through the LoadBalancer address.

To solve ACME with DNS-01 through Cloudflare instead, so issuance does not
depend on the A records, set `access.acme_dns01`: see
[ACME DNS-01 with Cloudflare](../../reference/deployment-profile.md#acme-dns-01-with-cloudflare).

**GitHub sign-in without a browser.** To skip step 3, create the `olf-system` namespace and the OAuth Secret before
the deploy, as in
[Use an OAuth App instead](../identity/connect-github.md#use-an-oauth-app-instead),
with the kubeconfig of this deployment.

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
olf infra e2e run --env ovhcloud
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
a live OVHcloud deployment yet. See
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
then stops the platform's bucket writers, so nothing refills a bucket, runs the
platform destroy, and deletes every object version, the buckets and the Public
Cloud users `olf` made for the workloads. The last step needs the service
account's `user/delete` action. If you answer no, nothing changes: empty the
buckets yourself with the platform key
([storage identities](../../reference/storage-identities.md#ovhcloud-object-storage))
and run destroy again.

The state bucket survives destroy. Delete it with the operator key when you
are done, before you delete the service account.

The instance behind a node can outlive the cluster. After the foundation is
destroyed, `olf` waits up to 5 minutes for the nodes' instances to go, then
warns with the name, id, status and region of each one still on the project.
Delete those in the control panel, or with
`DELETE /cloud/project/<project>/instance/<id>`. It also warns when it could
not check.

## Limitations and costs

| Area | Today |
| --- | --- |
| Maturity | Supported in the beta ([lifecycle stages](../../release/releasing.md#lifecycle-stages)). The published `v0.8.0-beta.1` passed deploy, the full e2e and destroy in `GRA11` on 2026-12-14 with the Full preset. The Dex perimeter drills and the pipeline walkthrough run on local kind only, and the upgrade drill that gates each tag runs on `local`. |
| Backup | `olf infra backup` and `restore` cover it ([Back up and restore](../backup-and-restore.md)). On 2026-12-16 a Full stack with DEV and PROD in `GRA11` was backed up, destroyed, rebuilt and restored with its tables, runs and objects intact. `v0.8.0-beta.1` does not back up OVHcloud. |
| Stages | DEV and PROD ran together in `GRA11` on 2026-12-16 with the Full preset at `query.size: medium`: promotion, the full e2e on DEV, the core checks on PROD, and no access from one stage's S3 key to the other's data. A second run that day had governance on both: the shared OpenMetadata catalogued each stage under its own roots, and the core e2e checks passed on DEV and PROD. `v0.8.0-beta.2` and earlier accept governance on one stage only: set `capabilities.governance: false` on the others. |
| Control plane | The free MKS plan: no SLA on the control plane. During validation the API server was briefly unreachable once. |
| Storage | OVHcloud Object Storage has no STS: Trino reads with the stage's key, held in a Secret ([storage identities](../../reference/storage-identities.md#ovhcloud-object-storage)). |
| State | Remote, in an OVHcloud bucket private to the operator's S3 user by ACL; the foundation state holds the cluster's admin kubeconfig, so give no other user a wildcard S3 policy. |

The main running costs are the MKS nodes (set by `query.size`, see the
[node pool](../../reference/deployment-profile.md#sizes-and-the-node-pool)), the
LoadBalancer when published, and Object Storage. The MKS control plane is free.
They accrue until `olf infra destroy` finishes. See
[OVHcloud's pricing](https://www.ovhcloud.com/en/public-cloud/prices/).

Monthly cost of the nodes, 730 hours, EUR excluding VAT, in `GRA11`. The
instance price is from OVHcloud's public catalog on 2026-12-09. OVHcloud also
bills each node's local disk, €0.000146 per GiB an hour, which the catalog
price leaves out; both rates were read back from the project's December 2026
bill.

| `query.size` | Nodes | Per node per hour, with its disk | Per month |
| --- | --- | --- | --- |
| `small` | 2 × `b3-16` (100 GiB disk) | €0.1023 + €0.0146 | about €171 |
| `medium` | 3 × `b3-16` | €0.1023 + €0.0146 | about €256 |
| `large` | 3 × `b3-32` (200 GiB disk) | €0.2046 + €0.0292 | about €512 |

On top of the nodes:

- The MKS control plane (free plan) costs nothing.
- A published deployment adds a size S LoadBalancer, about €6 a month, plus
  its Floating IP.
- Object Storage (Standard, 1-AZ) costs about €0.007 per GB a month.

A test run (deploy, validate, destroy) of slim DEV for one hour cost about
€0.25.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `OVHcloud credentials are incomplete` | Export the variables from step 1; the message names the missing ones. |
| `OVH_ENDPOINT must be ovh-eu` | Unset `OVH_ENDPOINT` or set it to `ovh-eu`. |
| `OVHcloud did not accept OVH_CLIENT_ID and OVH_CLIENT_SECRET` | The service account is wrong or has no policy on the project in `OVH_CLOUD_PROJECT_SERVICE`. |
| `OVHcloud nodes are still not schedulable` | The deploy waits up to 10 minutes for every node to be `Ready` without the `node.cloudprovider.kubernetes.io/uninitialized` taint. Delete a named node in the control panel so that the pool replaces it, or run the `kubectl taint` command from the message if OVHcloud calls the node ready. Then deploy again; the cluster bills until you do. |
| The certificate stays pending | List the challenges with `"$KUBECTL" get challenge -A`. If one is stuck on the HTTP-01 self check, confirm `kube-system/coredns-custom` has the `openlakeforge.include` key and that the names resolve to the LoadBalancer IP from outside. |
| `olf infra destroy` refuses with non-empty buckets | Run it in a terminal and answer yes, or pass `--empty-buckets`. |
| Destroy cannot delete the workload users | Add `publicCloudProject:apiovh:user/delete` to the service account's policy, then run destroy again. |
| An error naming `olf infra state init` | Run it, then retry. |
| `olf infra destroy` stopped partway, for example on a lost connection | Run the same command again. If it says the cluster is already gone, check that the platform buckets are gone too, then run the `--phase foundation` command it prints. |

To promote revisions from CI, see
[CI/CD and environment promotion](../promote-dev-to-prod.md).
