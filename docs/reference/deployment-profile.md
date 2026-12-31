# Deployment Profile reference

`openlakeforge.yaml` at the project root says where a project deploys, which
stages it runs, how people reach its services and who may sign in. This page
lists every field, its type and default, and the rules `olf` checks across
fields.

The file is validated against `docs/schema/deployment-profile.schema.json` and
then by `tools/olf/olf/common/profile.py`, which is the authority where the two differ.
Check a profile without deploying:

```bash
olf profile validate --project .
olf profile resolve --project . --json
```

`resolve` also reports the developer-only environment variables set in your
shell that change what a deploy builds or does, such as
`PROJECT_CODE_IMAGE_TAG` or `LOCAL_FOUNDATION_RESET`: an `overrides:` line in
the text output (`overrides: none` when empty) and an `overrides` list in
`--json`. `olf infra deploy` and `olf infra plan` print the same list as a
warning. The profile has no field for them; the registry is
`tools/olf/olf/common/developer_overrides.py`.

Every object rejects fields it does not list. The decisions behind the model are
in [ADR 0011](../adr/0011-deployment-profile-and-stages.md) (profile and stages),
[ADR 0013](../adr/0013-service-access-and-ingress.md) (access) and
[ADR 0014](../adr/0014-identity-and-authorization.md) (identity).

---

## A complete example

```yaml
apiVersion: openlakeforge.io/v1beta1
kind: DeploymentProfile

metadata:
  name: openlakeforge

spec:
  provider:
    type: local
  preset: slim
  stages:
    dev:
      enabled: true
    prod:
      enabled: true
  access:
    base_domain: olf.localhost
    tls: local-ca
  identity:
    issuer: github
    github:
      organization: my-org
      teams:
        platform-admin: [platform-team]
        analyst: [analysts]
      oauth_app_secret_ref:
        name: github-oauth-app
```

---

## Envelope

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `apiVersion` | string | yes | Must be `openlakeforge.io/v1beta1`. A `v1alpha1` file is refused until `olf project migrate` rewrites it ([migration guide](../guides/migrate-from-v0-5-alpha.md)). |
| `kind` | string | yes | Must be `DeploymentProfile`. |
| `metadata` | object | yes | See below. |
| `spec` | object | yes | See below. |

### `metadata`

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `name` | string | yes | Names this deployment. Must match `^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$`: it becomes the `openlakeforge.io/profile` label on every namespace the deployment owns, and teardown finds them by it. It is also the bucket prefix (`<name>-<stage>-<layer>`, plus `<name>-ops` on local, Azure, Scaleway and OVHcloud, ADR 0004). A bucket name is at most 63 characters, so `name` is at most 51 (`<name>-prod-bronze`) and cannot start with `xn--`. On `provider.type: aws` it is at most 42, because the UAT and PROD buckets also carry a `-<suffix>` of 8 random characters (`<name>-prod-bronze-<suffix>`); `olf profile validate` rejects a longer name and prints the length the bucket name would reach. On `provider.type: scaleway` bucket names are global across all Scaleway customers and carry no suffix, so choose a name nobody else has, of at most 31 characters: a taken bucket name fails the apply with `BucketAlreadyExists`. `provider.type: ovhcloud` is the same, without the 31-character limit: OVHcloud bucket names are unique within OVHcloud. Changing it on a deployed local or Azure platform renames the buckets: see "Renaming buckets" in [Back up and restore](../guides/backup-and-restore.md). |

---

## `spec`

| Field | Type | Required | Default | Meaning |
| --- | --- | --- | --- | --- |
| `platform` | object | no | absent: any olf release | The olf release the profile deploys with. |
| `provider` | object | yes | | Where the platform runs. |
| `preset` | `slim` or `full` | yes | | Default optional capabilities for every stage. |
| `stages` | object | yes | | Which lifecycle stages exist. |
| `access` | object | no | absent: no ingress | How user-facing services are published. |
| `identity` | object | no | absent: sign-in off | Who may sign in and which roles they hold. |
| `project` | object | no | absent: the public example image | Your project's source repository and image registry. |
| `query` | object | no | `engine: trino`, `size: small` | What answers SQL, and its default size for every stage. |
| `compute` | object | no | `engine: trino` | What builds the Gold dbt models, chosen apart from `query`. |
| `maintenance` | object | no | `engine: bergman`; `trino` on `aws` and `azure` | [What maintains](#specmaintenanceengine) the Silver and Gold tables. |
| `storage` | object | no | provider adapter; `size: small` | Object storage adapter and self-hosted size. `size` is rejected on `aws`, `scaleway` and `ovhcloud`. `onprem` can name [your own S3 store](#your-own-s3-store-onprem) and a `storage_class` for its volumes. |
| `cluster` | object | no | provider default | Cluster adapter selector, and on a cloud provider the [Kubernetes version](#specclusterkubernetes_version), the [API access list](#specclusterapi_access_cidrs) and the [node pool](#specclusternodes). |
| `catalog` | object | no | provider default | Catalog adapter selector. |
| `metadata_database` | object | no | provider default | Metadata database adapter selector. |
| `state` | object | no | `backend: local` | Terraform state backend selector. |
| `observability` | object | no | log archive on; metrics by preset; search and Grafana off | Which observability capabilities the platform offers. |

### What the profile owns

The profile describes what makes the platform what it is: the cluster (node
pool, API access), the cloud account, resource tags and image sources. The
environment keeps only credentials, operator-machine paths such as the
kubeconfig, retries and timeouts, and CI flags
([ADR 0011 D13](../adr/0011-deployment-profile-and-stages.md)). The node pool is
[`spec.cluster.nodes`](#specclusternodes). Not every field exists yet: the
project-code image repository falls back to `PROJECT_CODE_IMAGE_REPOSITORY`
when `spec.project.image.repository` is unset.
[#1929](https://github.com/OpenLakeForge/openlakeforge/issues/1929) tracks the
issues that move them in.

- Quantities: workload sizing (`query`, `jobs`, `storage`) is `small`, `medium`
  or `large` and nothing else. Only `spec.cluster.nodes` may carry a node type,
  a count and a disk size, because they are cloud products you buy.
- No generic override: there is no `helm_values` or `tfvars` field. A need that
  recurs gets a typed field.
- Developer-only variables (`PLATFORM_API_IMAGE`, `BUILD_*_IMAGE`,
  `*_IMAGE_PLATFORM`) are not profile fields. `olf profile resolve`, `olf infra
  deploy` and `olf infra plan` report any that are set.
- The project-code image tag is not a profile field: it changes with every
  build and belongs to the ProjectRevision.

### `spec.platform`

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `version` | string | yes | A release line such as `"0.9"`, or one release such as `"0.9.2"` or `"0.9.0-beta.1"`. |

A line matches every release with that major and minor version, pre-releases
included. A full version matches only itself. `olf infra deploy`, `plan` and
`destroy` refuse to run on another olf, and name both versions. To upgrade,
install the new olf and change the field; see
[Upgrade](../guides/operate-your-cluster.md#upgrade). A source checkout is
compared by its base version (`distribution.version` in
`release/component-catalog.yaml`) and prints a notice.

Without the field nothing is checked and `olf profile validate` prints a
notice. `validate` and `resolve` never refuse on a mismatch. `olf init` writes
the current release line.

### `spec.provider`

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `type` | `local`, `aws`, `azure`, `onprem`, `scaleway` or `ovhcloud` | yes | The deployment target. `local` is a kind cluster on this machine. `aws` and `azure` are preview: the schema accepts them, but the beta compatibility promise covers `local`, `onprem`, `scaleway` and `ovhcloud` only (see [releasing.md](../release/releasing.md#lifecycle-stages)). `olf profile validate` prints a notice for them. |
| `region` | string, non-empty | yes for `aws`, `azure`, `scaleway` and `ovhcloud` | Cloud region, with no default: a profile without one is rejected, whatever `AWS_REGION` says. Rejected when `type` is `local` or `onprem`. For `aws` it is the region of the cluster, buckets and Glue catalog, such as `eu-west-1`. For `azure`, such as `westeurope`, it is the AKS location; with an existing resource group that group must be in this region. For `scaleway` it is the Kapsule and Object Storage region, such as `fr-par`. For `ovhcloud` it is the Managed Kubernetes region, such as `GRA11`. |
| `account.project_id` | string, non-empty | no, `scaleway` only | The Scaleway project the deployment lives in. Without it the project comes from `SCW_DEFAULT_PROJECT_ID`, and a shell still set for another project deploys there. With it, `olf` uses this value wherever it read the variable, so the variable is no longer needed; if it is set to a different value, `deploy`, `plan` and `destroy` refuse before any cloud call and name both values. `olf profile validate` prints a notice while it is absent. |
| `account.service` | string, non-empty | no, `ovhcloud` only | The OVHcloud Public Cloud project (service name), with the same rules against `OVH_CLOUD_PROJECT_SERVICE`. |
| `account.resource_group` | string, non-empty | no, `azure` only | The Azure resource group the cluster lives in. `deploy`, `plan` and `destroy` refuse without it, naming this field; `olf profile validate` prints a notice while it is absent. olf refuses a Terraform variables file on a cloud: `AWS_TFVARS_FILE`, `AZURE_TFVARS_FILE`, a `sandbox.tfvars` at the old default paths and `--var-file`. The message maps each variable to its profile field. |
| `account.create_resource_group` | boolean | no, `azure` only, default `false` | `true` lets Terraform create the group and delete it on destroy. `false` deploys into an existing group you manage. Only valid with `account.resource_group`. olf refuses a value that disagrees with the foundation state on `plan`, `deploy` and `destroy`: changing it would destroy the group or try to create one that exists, and `destroy` removes a group the state owns whatever the profile says. |
| `tags` | map of string to string | no, `aws`, `azure`, `scaleway` and `ovhcloud` | Cloud tags, such as an owner or a cost center, put on the resources that take them (see [Cloud tags](#cloud-tags)). Absent: olf sets none. Rejected on `local` and `onprem`. |
| `cluster.context` | string, non-empty | `onprem` only | The kubeconfig context of your own cluster. Every kubectl, Helm and Terraform call uses it; the kubeconfig's current context is never read. Rejected on every other type. The kubeconfig is `--kubeconfig-path`, else `ONPREM_KUBECONFIG_PATH`, else the first path of `KUBECONFIG`, else `~/.kube/config`. |

`onprem` runs the local platform on a cluster you operate. There is no
foundation: olf creates no cluster, so only the `platform` and `artifacts`
phases exist. `olf infra plan`, `doctor`, `status` and `forward` work against
the named context. `olf infra deploy` (`--phase all`) runs the platform and then the
artifacts phase for a Slim profile, after checking that the
cluster enforces NetworkPolicy; `--phase platform` and `--phase artifacts` run
alone. `olf project deploy` works with a registry image. The foundation and
prefetch phases do not exist. On onprem `spec.access` counts as published,
because Traefik binds port 80 on the node IP and anyone who can reach it can
send any `Host`. It therefore needs `spec.identity`, and its `base_domain` must
not end in `.localhost`: olf leaves your cluster DNS alone, so pods resolve the
name through your DNS. Its `tls` is `local-ca` (the default); `external` is
not supported on onprem yet. A profile with governance or alert
receivers runs the platform API from the catalog-pinned image, or the one named
by `PLATFORM_API_IMAGE` (a registry your cluster can pull from);
`BUILD_PLATFORM_API_IMAGE` is refused, as there is no kind to load a build into
([images/platform-api](../../images/platform-api/README.md)). `olf infra destroy`
removes only what olf created: the namespaces carrying olf's
`openlakeforge.io/managed-by` and `openlakeforge.io/profile` labels, and the
Terraform-managed resources. If one of the profile's namespaces exists without
those labels, it refuses before changing anything. It never patches CoreDNS, and it fails closed,
keeping all state, if the cluster is unreachable. It lists what it deletes and needs `--yes` (or an
interactive yes); PVCs in those namespaces go with them and PVs follow the
StorageClass reclaim policy. `--phase foundation` is refused.
`olf infra e2e run -f <profile>` validates the deployment on that context, with
no kind drills; it needs no `--env`.

On `onprem` the project-code image is always a registry reference and is never
loaded into a node: the public example by digest, or a build that `olf` pushes to
`spec.project.image.repository`. A local build that is not pushed (`--no-push`,
or edited code with no repository) is refused; `olf infra deploy` refuses a
missing repository before it changes anything. `olf` pushes through the host
named in the repository and the cluster pulls the digest from that same host,
so it must be reachable from both. Where it is not (the k3d lab pushes through
`localhost:5101` but its pods pull `olf-registry.localhost:5101`), push the
image yourself and pass the digest-pinned pull reference to `olf infra project build --image`.

`type` selects the deployment target and the default adapter for each
capability. The optional selectors below currently accept only those
defaults. Unsupported selections name their implementation issue; they never
silently deploy the provider default instead.

| Field under `spec` | Local | AWS (preview) | Azure (preview) | Onprem | Scaleway | OVHcloud | Other selections |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `cluster.adapter` | `kind` | `eks` | `aks` | `existing` | `kapsule` | `mks` | |
| `storage.adapter` | `seaweedfs` | `s3` | `seaweedfs` | `seaweedfs`, or `s3_compatible` with `storage.endpoint` | `s3_compatible` | `s3_compatible` | External S3-compatible elsewhere: #803 |
| `catalog.adapter` | `polaris` | `glue` | `polaris` | `polaris` | `polaris` | `polaris` | AWS Polaris: #681 |
| `metadata_database.adapter` | `postgresql` | `rds` | `postgresql` | `postgresql` | `postgresql` | `postgresql` | External PostgreSQL: #335 |
| `state.backend` | `local` | `local` | `local` | `local`, `kubernetes`, `s3` | `s3` | `s3` | Remote state elsewhere: #905/#132 |

Onprem's `state: {backend: kubernetes, namespace: <name>}` keeps the platform
Terraform state in a Secret (`tfstate-default-<metadata.name>-platform`),
locked by a Lease, in that namespace of your cluster. The namespace must exist:
olf never creates, labels or deletes it, and `olf infra destroy` leaves it and
the Secret in place. A deployment that already has a local state file
(`.tmp/onprem/platform.tfstate`) is refused by a deploy, which never moves state
across backends: use `olf infra state export` and `restore` below. Your kubeconfig user needs read and write
access to Secrets and Leases in that namespace. `olf infra state init` checks
that namespace and those rights without creating anything, and `olf infra state
status` reports the Secret, the Lease holder and the state's serial and lineage.

Onprem's `state: {backend: s3, endpoint, bucket, region}` keeps the same state in
`openlakeforge/<metadata.name>/platform.tfstate` of a bucket in your own
S3-compatible store (`region` defaults to `us-east-1`), locked with S3-native
locking (`use_lockfile`). The bucket must already exist with versioning enabled;
olf never creates, empties or deletes it. Keys come only from the environment:
`OLF_STATE_ACCESS_KEY_ID` and `OLF_STATE_SECRET_ACCESS_KEY` (separate from the
data store's), and a private CA from `AWS_CA_BUNDLE`. A missing key, a missing or
unversioned bucket, an unreachable endpoint or an existing local state file stops
the deploy before Terraform runs. `olf infra state status` reports the bucket,
its versioning and whether the state and lock objects exist, never their content.
`olf infra state init` checks the store before the first deploy and creates nothing: it reports the endpoint, the
bucket, its versioning and whether the store refuses a second `If-None-Match: *` write (`conditional_writes`), using a
probe object that it deletes again, and it exits 1 for a store that would not stop two operators.

#### Exporting, restoring and moving state (onprem)

`olf infra state export --output platform.tfstate` writes the platform state
(`terraform state pull`, or `platform.tfstate` for local state) to a new file
with mode 0600, prints its lineage, serial and resource count, and refuses to
overwrite a file. The file holds secrets in plain text: keep it private.

`olf infra state restore platform.tfstate --yes` pushes a file back to the
remote backend. It refuses a different lineage, saves the current state to
`state-backups/<timestamp>.tfstate` under the deployment's work directory first,
and when the file's serial is not newer pushes it as the current serial plus
one. It never forces a push or a lock: a running apply holds the lock and makes
`restore` fail with nothing changed.

To move local state into a backend, export it first, set `spec.state`, then
restore the file. The backend holds only the empty state `terraform init` made,
so the file is pushed into that state's lineage (export again afterwards for a
copy that restores later), and
`platform.tfstate` is renamed to `platform.tfstate.moved` only after a pull
back shows the backend holds it. The next deploy then plans no changes.

To move state between remote backends, such as Kubernetes to S3, export it,
change `spec.state`, then restore the file. `restore` (and only `restore`)
re-points the root's Terraform data directory at the new backend with
`terraform init -reconfigure`; it never passes `-migrate-state`, and a deploy
still refuses a changed backend. The old backend keeps its state, which you
remove yourself once the next deploy plans no changes.

State is lost when its store is: the cluster's etcd with the Kubernetes
backend, the external store with S3. Take an export after each deploy you
cannot redo, and keep it off the cluster.

#### Pod Security (onprem)

On `onprem`, olf labels the namespaces it creates with Pod Security Admission
levels, so a cluster whose default policy is stricter still admits olf.
Namespace labels take precedence over the cluster default. olf never labels a
namespace it does not own, such as the one holding `state.namespace`.

| Namespace | `enforce` | `warn` and `audit` |
| --- | --- | --- |
| Each stage (`olf-dev`, ...) | `restricted` | `restricted` |
| Shared (`olf-system`) | `restricted`, or `privileged` when access is enabled | `restricted` |
| Log collector (`olf-log-collector`) | `privileged` | `restricted` |
| The NetworkPolicy check's (`olf-netpol-canary`, temporary) | `baseline` | not set |

The node log collector DaemonSet mounts hostPath to read container logs and
runs as root, which `baseline` refuses, so it has the namespace
`olf-log-collector` to itself and that is the one namespace that is always
`privileged`. With access enabled the shared namespace is `privileged` too,
because Traefik takes hostPorts 80 and 443 there, which both `baseline` and
`restricted` refuse; without access it enforces `restricted`. `warn` and
`audit` stay at `restricted`, so a pod that regresses is reported even in the
privileged shared namespace.

Every olf workload in the stage and shared namespaces sets the `restricted`
security context: a numeric non-root uid, `runAsNonRoot` on each container,
`RuntimeDefault` seccomp, no privilege escalation and every capability
dropped. The pods `olf` itself creates there (the end-to-end drills, the
OpenMetadata ingestion and role-sync Jobs) run as `nobody` the same way. The
only exception is the log collector, which keeps its own `privileged`
namespace (hostPath, root). Verified with a server-side dry run of
`enforce=restricted` on the k3d lab (Slim profile with Superset); the optional
OpenMetadata, OpenSearch and Dex pods are configured the same way but have not
been dry-run.

A Kubernetes API answer of `K8SClustersTypeKapsule (0/0)` means Kapsule is not open to you in that region: on a new Scaleway account the quota stays 0 until a payment method is validated (and may lag after it), or Scaleway has frozen new clusters there for capacity (support confirmed this for fr-par on 2026-12-08). To use another region such as `nl-ams`, deploy from a new project directory with a new profile name; with an installed olf, which keeps one deployment per provider under `OLF_HOME`, also use a separate `OLF_HOME` (for example `OLF_HOME=~/.openlakeforge-nl-ams`). The state bucket is named from the profile, not the region, so changing only the region of a profile whose state bucket already exists points the backend at a region where that bucket is not. Renaming the profile inside the same project is refused with "Backend configuration changed", because olf never moves a deployment to another state bucket on its own.

`olf profile resolve --project . --json` includes an `adapters` object with
all five resolved choices. Omitting the selectors has the same effect as
writing the provider defaults. These selectors add no support for external
services yet; their connection settings arrive with the corresponding
implementation.

#### Cloud tags

```yaml
spec:
  provider:
    tags:
      owner: data-platform
      cost-center: "4410"
```

Quote a number: a tag value is a string. A key is 1 to 128 characters, with no
space at either end and none of `=` `,` `<` `>` `%` `&` `\` `?` `/`. A value is 1 to
256 characters. Neither may contain `${` or `%{`, which Terraform reads as a template. One rule serves all four clouds, so it follows the strictest:
Scaleway writes a tag as `key=value`, and Azure refuses those characters in a name.

| Provider | Tagged | Not tagged |
| --- | --- | --- |
| `aws` | Every taggable resource, through the provider's `default_tags`, in the foundation and the platform. | |
| `azure` | The resource group (when olf creates it), the container registry and the AKS cluster. | The role assignment takes no tags. |
| `scaleway` | The private network, the Kapsule cluster and its pool, the Object Storage buckets, and the IAM applications. Each is written `key=value`; the buckets take a map. | The IAM policies and bucket policies take no tags. |
| `ovhcloud` | Nothing yet. | The Managed Kubernetes cluster and its node pool take no tags in the pinned provider (they only label Kubernetes nodes), and the bucket module has none. |


### `spec.cluster.kubernetes_version`

```yaml
spec:
  cluster:
    kubernetes_version: latest   # the default; or a minor version such as "1.32"
```

`latest` is the default: olf passes nothing, and the cloud gives you the
Kubernetes version its foundation uses by default. A minor version (`"1.32"`)
pins it. A patch version such as `"1.32.1"` is refused: the cloud picks the
patch.

The field is for `aws`, `azure`, `scaleway` and `ovhcloud`. `local` and `onprem`
refuse it: kind pins its node image, and an onprem cluster is not olf's.

On `scaleway`, a pinned minor turns on Kapsule's auto upgrade: the cluster
receives the patch releases of that minor on its own, in a window that starts
at 03:00 UTC every day and lasts two hours. `ovhcloud` also patches within the
minor.

Moving to a higher minor version is an upgrade: `olf infra plan` prints
`Kubernetes upgrade: 1.31 -> 1.32`. A lower minor than the cluster runs is
refused before Terraform runs, because a cluster cannot be downgraded. On a
first deploy, or on a cluster created before this field existed, olf does not
yet know the running version and checks nothing.

`olf profile resolve` prints `kubernetes: <value>` and, with `--json`, a
`cluster.kubernetes_version` key. It shows the profile's value, not the version
the cluster runs.

### `spec.cluster.api_access_cidrs`

```yaml
spec:
  cluster:
    api_access_cidrs: [203.0.113.0/24]
```

The CIDR blocks allowed to reach the cluster's Kubernetes API. The list is not
empty, and every entry is an IPv4 CIDR block. `0.0.0.0/0`, `::/0`, an IPv6
block, an empty list and anything that is not a CIDR are refused. `local` and
`onprem` refuse the field: the cluster is not olf's.

Without the field, a foundation deploy or plan on `aws` and `azure` refuses before Terraform runs, and a foundation destroy refuses after `terraform init`, before it destroys the foundation (Terraform needs the value to destroy too). A foundation with no state is a no-op, and `olf infra destroy` removes the platform before it reaches this check. The other two behave as before.

| Provider | Terraform setting | Without the list |
| --- | --- | --- |
| `aws` | `public_access_cidrs` on the EKS cluster. The EKS endpoint list is IPv4 only. | Refused: the setting has no default. |
| `azure` | `api_server_authorized_ip_ranges` on the AKS cluster. | Refused: the setting has no default. |
| `scaleway` | `scaleway_k8s_acl`, created only when the list is set. | Kapsule's default rule allows every address. |
| `ovhcloud` | `ovh_cloud_project_kube_iprestrictions`, created only when the list is set. | The API is not restricted. |

Include the address olf deploys from. Once the list is applied, a runner
outside it loses access to the cluster and the deploy cannot finish. olf does
not detect this.


### `spec.cluster.nodes`

```yaml
spec:
  cluster:
    nodes:
      type: PRO2-S   # the provider's instance name
      count: 3
      disk_gb: 150
```

The node pool of the cluster `olf` creates. Every key is optional, an absent
key keeps the provider's default below, and an empty `nodes` is refused.
`local` and `onprem` refuse the field: the cluster is not olf's.

| Key | `scaleway` | `ovhcloud` | `azure` | `aws` |
| --- | --- | --- | --- | --- |
| `type` | [follows `query.size`](#sizes-and-the-node-pool) | follows `query.size` | none: a deploy needs it | `m7i.large` |
| `count` | follows `query.size` | follows `query.size` | 3 | 3, in a group of 1 to 4 |
| `min`, `max` | refused | refused | refused | 1 and 4 |
| `disk_gb` | Kapsule's default, 20 | refused: the flavor fixes the disk | 128 | the EKS default, 20 |

- `type` is one of the names under `types` in `release/node-sizes.yaml`;
  validation refuses another. A listed type is not a promise that your account
  has quota for it, or that your region and the managed Kubernetes service
  offer it.
- `count`, `min` and `max` are integers of at least 1. `disk_gb` is an integer
  of at least 20, or 30 on `azure`.
- On `aws`, set either `count` (the group's desired, minimum and maximum size)
  or `min` and `max` together (the group starts at `min`). The foundation
  installs no autoscaler, so `max` only leaves room to scale by hand.
- Changing `type` or `disk_gb` on a running cluster replaces the pool and
  restarts every pod. On `azure`, the provider cycles it through a temporary
  pool without cordoning or draining the old nodes.
- A foundation destroy needs no `type`, on `azure` either.

These environment variables are no longer read: a foundation deploy or plan
refuses while one is set, and a destroy ignores them.

| Variable | Field |
| --- | --- |
| `AWS_NODE_INSTANCE_TYPES` | `spec.cluster.nodes.type` (one type, not a list) |
| `AWS_NODE_DESIRED_SIZE` | `spec.cluster.nodes.count` |
| `AWS_NODE_MIN_SIZE`, `AWS_NODE_MAX_SIZE` | `spec.cluster.nodes.min`, `.max` |
| `AZURE_NODE_VM_SIZE` | `spec.cluster.nodes.type` |
| `AZURE_NODE_COUNT` | `spec.cluster.nodes.count` |
| `SCW_ROOT_VOLUME_GB` | `spec.cluster.nodes.disk_gb` |

`olf profile resolve` prints each key with its source: `profile`, `default` or
`follows query=<size>`, such as
`nodes: type=DEV1-XL (follows query=small) count=3 (profile) disk_gb=unset (default)`.
With `--json`, the same is under `cluster.nodes`.

### `spec.preset`

| Value | `analytics` default | `governance` default |
| --- | --- | --- |
| `slim` | `false` | `false` |
| `full` | `true` | `true` |

The preset is the default for each stage's `capabilities` (below); a stage that
states its capabilities keeps its own values.

### `spec.query.engine` and `spec.compute.engine`

Two engines, chosen separately. The query engine answers SQL from people,
Superset and OpenMetadata. The compute engine builds the Gold dbt models.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `spec.query.engine` | `trino`, `duckdb` (experimental) | `trino` | `duckdb` is accepted only on the `slim` preset, on `local` and `onprem`, and when every enabled stage's storage vends credentials (has an `sts_endpoint`); anywhere else the profile is refused. `olf infra deploy` and `plan` also refuse it without `spec.identity.issuer: github`, as people sign in through Dex to query. With it the Platform API sends a person's SQL to each stage's query gateway (ADR 0026). Trino stays deployed unless the stage needs none (below): Superset and OpenMetadata use it. |
| `spec.compute.engine` | `trino`, `polars`, `duckdb`, `spark` | `trino` | `trino` sends the models' SQL to the query engine. `polars`, `duckdb` and `spark` run them in a Kubernetes Job per product. |

A stage deploys no Trino only when all of these hold: the preset is `slim`
with `analytics` and `governance` off on every enabled stage, neither engine is
`trino`, and the provider is `local` or `onprem`. Every other profile deploys
Trino as before, and `olf infra query` refuses a stack without one.

Gold models materialized as `table` build on all four engines. Incremental
models are supported on `trino` only.

Both hold for every stage, so a revision promoted from DEV to PROD is built by
the same engine. After changing `compute.engine`, run `olf project deploy` for
each stage: it rolls out again even when the revision has not changed. Tables
stay where they are, and the next run replaces them.

Switching to `spark` is the exception: the current revision's image does not
install Spark, so it cannot run the new engine. Build a new revision instead.
This builds the image with Spark and a revision from it, and activates that
revision on DEV:

```bash
olf infra deploy --phase artifacts
```

Then promote that revision to the other stages with `olf infra project deploy`
([CLI reference](cli.md)).

```yaml
spec:
  query:
    engine: trino
  compute:
    engine: polars
```

With `polars`:

- It is accepted on `local`, `onprem`, `scaleway` and `ovhcloud`, with the
  in-cluster SeaweedFS or your own S3 store. Where the store has STS, Polaris
  issues each table's storage credentials. Where it has none, the build uses
  the stage's own key, as Trino does
  ([ADR 0019](../adr/0019-data-plane-authorization-deferral.md) D4). On AWS
  and Azure it is refused: AWS catalogs Gold in Glue, and Azure has not run it.
- The project-code image installs `dbt-polars` 0.7.0. The Gold project's
  dbt-trino configs, `on_table_exists` and `view_security`, mean nothing to
  Polars: the build ignores them and logs one warning for each model.
- Each product's dbt build runs in its own Kubernetes Job. Give it the memory
  its models need with the `dbt` part of its job in
  [`jobs.yml`](descriptors.md#jobsyml).
- An amount of exactly half a cent can round to the other cent, because Trino
  and Polars round floating-point values to `decimal` differently.

With `duckdb`:

- It is accepted where `polars` is, and gets its storage credentials the
  same way: vended where the store has STS, the stage's own key where it has
  none. Its profile uses the Polars profile's catalog settings.
- The published project-code image installs `dbt-duckdb`.
- The Gold project needs `macros/materialization_table_duckdb.sql`, which
  `olf product new` writes when it creates the Gold project. Add it by hand to a
  project created before it: without it every model fails.
- DuckDB takes its Job's memory limit (`jobs.yml`) less 1 GiB, and spills what does not
  fit to the pod's disk, so a model can be larger than the pod's memory.

With `spark`, Spark runs in local mode inside each product's dbt Job, with no
Spark cluster:

- It is accepted where `polars` is, and gets its storage credentials the
  same way. Its catalog uses the Polars profile's keyed settings.
- olf builds the project-code image with Spark when the profile picks it:
  Java, PySpark and the Iceberg jars add about 785 MB. The published image
  does not install Spark, and its code servers refuse to start with this
  engine.
- Spark takes 60% of the Job's memory limit for its heap and leaves the rest
  to its buffers outside the heap. Give larger products more memory in
  [`jobs.yml`](descriptors.md#jobsyml).
- A build starts Spark first, which adds about 20 seconds to each run.
- OpenMetadata gets no lineage for Gold: OpenLineage's dbt wrapper does not
  support Spark running inside dbt, so these builds run plain `dbt`.

#### Memory of a Slim stage with and without Trino

Measured on 2026-12-26 on a local kind cluster, on a GitHub-hosted runner with
4 vCPUs and 16 GB of memory: the `slim` preset, DEV only, Trino `small`, the
demo data, one run of each setup
([run 52010612963](https://github.com/OpenLakeForge/openlakeforge/actions/runs/52010612963)).
The figures add up the memory in use by OpenLakeForge's own pods, not the
Kubernetes nodes', which need more.

| | Both engines `trino` (the default) | `compute.engine: duckdb`, queries on `trino` | Both engines `duckdb` (no Trino) |
| --- | --- | --- | --- |
| Memory requested, at rest | 5.6 GiB | 5.6 GiB | 3.6 GiB |
| Idle, before any query | 2.8 GiB | 2.4 GiB | 1.7 GiB |
| Peak during a product run | 3.2 GiB | 3.0 GiB | 2.3 GiB |
| Peak, one person, light query | 3.5 GiB | 3.3 GiB | 2.0 GiB |
| Peak, one person, heavy query | 4.5 GiB | 4.3 GiB | 3.2 GiB |
| Peak, two people, heavy query each | 4.6 GiB | 4.3 GiB | 4.6 GiB |
| Idle again after the queries | 4.5 GiB | 4.3 GiB | 1.8 GiB |

- The query sums 50 million generated rows, repeated for 90 seconds: into 1
  million groups when light, 10 million when heavy. It reads no Gold table.
- Without Trino, each person who queries gets a DuckDB pod. Its DuckDB container
  requests 256Mi, not counted in the first row, and the pod reached 1.4
  GiB on the heavy query. So the saving shrinks with each person who queries at
  the same time, and with two heavy ones it was gone. More than two were not
  measured.
- Trino keeps the memory it grew to: the last row was read 2 to 4 minutes after
  the last query. A DuckDB pod ends 15 minutes after its person's last query, or
  8 hours after it started if that comes first. Here the 15 minutes applied,
  and the last row was read after that.
- Memory was read every few seconds, so a shorter peak can be missed.
- The requested figures are those of that run. The requests have since been
  [resized](#requests-against-measured-use): with Trino the total moves by less
  than 0.1 GiB, without it it is about 0.5 GiB lower.

#### Requests against measured use

Requests of the Full preset at `small`, the same on every provider that runs
the workload, next to what each pod used on a local kind cluster: DEV and PROD,
demo data, `main` 5120c3b0, sampled every 5 minutes for 25 hours on
2026-11-22 and 23. A per-stage row gives the higher of the two stages.

| Pod | Request (CPU, memory) | CPU mean / p95 | Memory typical / peak |
| --- | --- | --- | --- |
| Trino coordinator, per stage | 250m, 2560Mi | 24m / 54m | 1772 / 2500 MiB |
| Dagster code server, per stage | 500m, 384Mi | 83m / 101m | 263 / 332 MiB |
| Dagster webserver, per stage | 100m, 256Mi | 10m / 12m | 133 / 142 MiB |
| Dagster daemon, per stage | 100m, 256Mi | 27m / 34m | 183 / 217 MiB |
| Superset web, per stage | 100m, 384Mi | 1m / 1m | 211 / 217 MiB |
| Superset Redis, per stage | 25m, 64Mi | 10m / 13m | 16 / 24 MiB |
| OpenMetadata | 250m, 1Gi | 16m / 28m | 982 / 1000 MiB |
| OpenSearch | 100m, 1280Mi | 9m / 14m | 952 / 969 MiB |
| Polaris | 200m, 640Mi | 3m / 19m | 520 / 576 MiB |
| PostgreSQL | 150m, 256Mi | 78m / 101m | 195 / 228 MiB |
| SeaweedFS master | 25m, 128Mi | 3m / 4m | 53 / 92 MiB |
| SeaweedFS volume | 25m, 128Mi | 3m / 4m | 44 / 64 MiB |
| SeaweedFS filer | 25m, 192Mi | 5m / 7m | 116 / 149 MiB |
| SeaweedFS S3 gateway | 50m, 192Mi | 4m / 6m | 96 / 138 MiB |
| Traefik | 25m, 96Mi | 1m / 3m | 73 / 124 MiB |
| Dex | 10m, 64Mi | under 1m / 1m | 27 / 44 MiB |
| oauth2-proxy, each of two | 10m, 32Mi | under 1m / 1m | 13 / 21 MiB |
| Platform API | 10m, 128Mi | 3m / 5m | 89 / 94 MiB |
| Portal | 5m, 64Mi | under 1m / 1m | 53 / 78 MiB |
| cert-manager controller | 10m, 64Mi | 1m / 2m | 56 / 82 MiB |
| cert-manager cainjector | 10m, 64Mi | 1m / 2m | 32 / 44 MiB |
| cert-manager webhook | 10m, 64Mi | 1m / 2m | 38 / 56 MiB |
| Log collector, per node | 25m, 64Mi | 5m / 7m | 42 / 52 MiB |

- Prometheus and kube-state-metrics are in the
  [metrics reference](metrics.md#footprint).
- The run was mostly idle: each product ran once in DEV and on its schedule in
  PROD, and nobody queried or browsed for long. A 5-minute sample misses short
  peaks and start-up.
- The run also had a Superset Celery worker in each stage (150m and 640Mi
  requested, 91m mean CPU, 402 MiB typical). Nothing gave it work, so it no
  longer runs.
- The samples predate OpenMetadata 2.1, Superset 7.0.0rc3 and later portal and
  platform API releases. The new requests were not measured again.
- The CPU requests are above the p95, because a pod's start needs more than
  its idle use.
- The code server's CPU request does not come from this run but from a
  measurement under load, a full e2e on Scaleway: 410m on average and 830m at
  peak, taken before its readiness probe was made cheaper. To lower it, measure
  the code server again under load.
- Polaris keeps 200m of CPU: its JVM has started too slowly on a busy node.
- In total, Full with DEV and PROD requests 3.1 CPUs and 12.3 GiB for its
  long-running pods, with one log collector, and 3.9 CPUs and 13.8 GiB with one
  `small` run pod and one Floe Job. `kube-system` and the one-off Jobs of a
  deploy come on top.

#### Services that stay running

Slim is the default of `olf init`, and Full is one line away (`spec.preset`).
No service is scaled to zero or stopped for quiet hours: nothing in front of a
service can start it when a request, a query or a schedule arrives, so the
caller would fail instead of waiting. The table lists the services of the Full
preset; the memory and CPU of each are in
[Requests against measured use](#requests-against-measured-use).

| Service | Verdict | Reason |
| --- | --- | --- |
| Trino coordinator | Stays running | Nothing can wake it for a query, and dbt, Superset and OpenMetadata would fail while it starts. A `slim` stage with `analytics` and `governance` off and other [engines](#specqueryengine-and-speccomputeengine) deploys none. |
| Dagster webserver | Stays running | Serves the runs, and `olf` and the platform API launch and read them through it. |
| Dagster daemon | Stays running | Schedules and sensors need it. |
| Dagster code server | Stays running | Schedules and sensors are evaluated in it. |
| Superset web | Can be left out | `analytics: false` leaves it out. |
| Superset Redis | Can be left out | Holds Superset's cache, so it goes with Superset. |
| OpenMetadata | Can be left out | Lineage from runs, the quality reconciler and the platform API read or write it at any time. `governance: false` on every stage leaves it out. |
| OpenSearch | Can be left out | OpenMetadata's search, so it goes with OpenMetadata. |
| OpenMetadata ingestion | Runs only when needed | Already runs only as a Job. |
| Polaris | Stays running | Every engine and job reaches the tables through it. On `aws`, AWS Glue replaces it. |
| PostgreSQL | Stays running | Holds the metadata of Dagster, Polaris, Superset and OpenMetadata. On `aws`, Amazon RDS replaces it. |
| SeaweedFS (master, volume, filer, S3 gateway) | Stays running | Holds the tables. Not deployed where the object store is the provider's or your own. |
| Traefik | Can be left out | Deployed only with `spec.access`; every route goes through it. |
| cert-manager (controller, cainjector, webhook) | Can be left out | Deployed only with `spec.access`; issues and renews certificates. |
| Portal | Can be left out | The landing page, deployed only with `spec.access`. |
| Platform API | Can be left out | Deployed only with `spec.access`; it answers requests at any time. |
| Dex | Can be left out | Deployed only with `spec.identity.issuer: github`; a sign-in can arrive at any time. |
| oauth2-proxy | Can be left out | Deployed only with `spec.identity`; checks every request to a protected route. |
| Prometheus and kube-state-metrics | Can be left out | `spec.observability.metrics.enabled: false` leaves them out. A stopped one records nothing. |
| Log collector | Stays running | Archives pod logs as they are written; finished pods are deleted. |

OpenSearch is configured for a small team: a single node, a 1 GiB maximum heap
and no persistent volume. It comes back empty after a restart, and
`olf infra deploy` then runs OpenMetadata's search reindex from what
PostgreSQL holds.

#### Superset without a Celery worker

Superset runs no Celery worker, because alerts, reports, thumbnails, global
async queries and per-database async queries are off. The chart's worker
Deployment stays at zero replicas, and Redis stays for the web pod's cache.

Importing a report bundle sets `allow_run_async: false` on its database. If an
Administrator turns on **Asynchronous query execution** for a database in
Superset, SQL Lab queries on it are queued and never run: they stay pending.
Turn the setting off again. An import of a bundle that uses the database also
turns it off.

### `spec.maintenance.engine`

What the [`iceberg_maintenance`](../architecture/floe-validation.md#iceberg-table-maintenance)
job maintains the Silver and Gold tables with, on every stage.

| Value | Choose it when | Accepted on |
| --- | --- | --- |
| `bergman` | You want a short, light job: a small program runs in the job's own pod, then exits. No Trino is needed. The default where it is accepted. | `local`, `onprem`, `scaleway`, `ovhcloud` |
| `trino` | You already run Trino to query or build Gold, and want it to do this work too. The default on `aws` and `azure`. | Every provider, when the stack deploys Trino |

A stack that deploys no Trino (above) refuses `trino`: maintenance alone does
not add one. The choice is separate from what builds and queries the tables.
After changing it, run `olf project deploy` for each stage.

```yaml
spec:
  maintenance:
    engine: trino
```

When the job runs, and what it keeps in each layer, are the project's choice:
[`maintenance.yml`](descriptors.md#maintenanceyml).

### `spec.query` and `spec.storage`

Each takes an optional `size`, which defaults to `small`.
`spec.storage.size` is one size for the whole platform. `spec.query.size` is
the default for every stage, and `stages.<stage>.query.size` overrides it for
one stage (a small DEV beside a larger PROD). On the local, onprem, Scaleway
and OVHcloud providers each stage runs its own coordinator at its own size.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `spec.query.size` | `small`, `medium`, `large` | `small` | Default Trino size for every stage. Every size is one coordinator, no workers. Only `small` on `aws` and `azure`. |
| `spec.stages.<stage>.query.size` | `small`, `medium`, `large` | `spec.query.size` | That stage's Trino size; same values and rejections as `spec.query.size`. |
| `spec.storage.size` | `small`, `medium`, `large` | `small` | The SeaweedFS object storage volumes. Not valid on `aws`. |
| `spec.storage.adapter` | `seaweedfs`, `s3_compatible` | `seaweedfs` | `onprem` only: `s3_compatible` uses your own store instead of SeaweedFS. |
| `spec.storage.endpoint` | http(s) URL | none | `onprem` with `s3_compatible`, required. Must not carry credentials. |
| `spec.storage.region` | string | `us-east-1` | `onprem` with `s3_compatible`: the signing region the store expects. |
| `spec.storage.storage_class` | StorageClass name | the cluster's default | `onprem` only. An existing StorageClass for every PersistentVolumeClaim `olf` creates: PostgreSQL, the metrics volume and, with SeaweedFS, its master, filer and volume server. |

`storage_class` must exist before `olf infra deploy`, which refuses to start
otherwise, naming the class and listing the ones the cluster has. A claim's
class cannot change, so naming a class on a deployment whose claims sit on
another one is refused before anything is applied, listing those claims; `olf`
never recreates a volume. Naming the class the claims already use, or removing
`storage_class` while they sit on the cluster's default, changes only the
StatefulSets' claim templates: `olf` deletes those StatefulSets with
`--cascade=orphan` (pods and volumes stay) and the apply recreates them. A class such as `local-path` binds each volume to
the node that first used it, so a pod cannot fail over to another node.

#### Your own S3 store (onprem)

With `adapter: s3_compatible`, `olf infra deploy` deploys no SeaweedFS and every
component (Polaris, Trino, Dagster, the log, alert and quality consumers,
OpenMetadata) reads and writes your store at `endpoint`. The endpoint must be
reachable from the pods and from the machine running `olf`, which checks the
buckets and publishes project revisions to it directly. The store runs in keyed
mode (no STS), so Polaris vends no table-scoped credentials, as on
Scaleway and OVHcloud.

```yaml
spec:
  storage:
    adapter: s3_compatible
    endpoint: https://s3.example.internal:9000
```

- Buckets are yours. They must exist before `olf infra deploy`, named
  `<metadata.name>-<stage>-<layer>` (`bronze`, `silver`, `gold`) for each
  enabled stage, plus `<metadata.name>-ops`. `olf` checks each one before it
  changes anything and fails naming every missing bucket. `olf` never creates a
  bucket, and `olf infra destroy` never makes a call to the store, so buckets
  and objects stay.
- The access key is not in the profile. Export `ONPREM_S3_ACCESS_KEY_ID` and
  `ONPREM_S3_SECRET_ACCESS_KEY` when you deploy; `olf` fails before any change
  if either is missing. `olf` writes them with `kubectl` into a Secret named
  `external-s3-creds` in the shared namespace and in each enabled stage's
  namespace. They never appear in a Terraform variable, plan or state.
- **One key serves every component.** The per-consumer least-privilege
  identities SeaweedFS mints are not created for your store, so each
  component can read and write every bucket the key reaches. Give the key
  access to these buckets only. Stages are therefore not isolated from each
  other in storage, and the e2e stage isolation probe does not check it.
- The NetworkPolicy that lets the pods reach the store names addresses, not
  host names. `olf` resolves the endpoint's host from the machine running it at
  every deploy (an IP address is used as is) and fails before any change if it
  does not resolve. A change of the store's address needs a redeploy.
- Replacing the key restarts the Deployments, DaemonSets and StatefulSets that
  read `external-s3-creds`, because pods take it at start.
- `ssl_mode` follows the endpoint scheme (`https` is `required`). A private CA
  is not supported yet: the pods must trust the store's certificate already.
- Not applied to your store: the log archive retention
  (`spec.observability.logs.archive.retention_days`), because that is a SeaweedFS path TTL. Set the lifecycle
  rules below on the `<metadata.name>-ops` bucket yourself; `olf infra doctor` prints them for your profile.
  The SeaweedFS metrics targets and the `olf infra forward` SeaweedFS ports are also absent.

  | Prefix | Expire after |
  | --- | --- |
  | `activations/<stage>/logs/v2/`, for each enabled stage | `retention_days` (default 30) |
  | `platform/logs/v2/` | `retention_days` |
  | `alerts/history/` | 30 days |
  | `alerts/state/` | never: it holds the open incidents and the outbox |
- Unfinished multipart uploads on your store are yours to remove too: on every bucket, add a rule that
  aborts them after 7 days. The bundled SeaweedFS does this with a daily CronJob, `seaweedfs-upload-cleanup`.
- `olf infra backup` and `restore` work against your store; see
  [backup and restore](../guides/backup-and-restore.md#limits).

`query.size` accepts `small`, `medium` and `large` on `local`, `onprem`,
`scaleway` and `ovhcloud`. On `aws` and `azure` a size above `small` fails
validation, because those roots do not size Trino from the profile yet, so a
profile never asks for capacity the deployment does not provide. Any other
value, and any CPU, memory, worker or volume field on these blocks, is rejected as an
unknown value or field.
A profile that omits both fields deploys exactly as it did before they existed,
and `olf profile resolve` prints `sizes: storage=small jobs=small` and each enabled
stage's `query=` size (`query`, `jobs` and `storage` in `--json`, `query` per stage).

`query.size` picks one row of `release/query-sizes.yaml`, which sets Trino's
workers, heap, memory, per-query limits and `query.max-stage-count`, and the
stage's Dagster run-queue limit (`max_concurrent_runs`) wherever Trino is deployed;
without Trino, `jobs.size` sets that limit. It changes only the
Trino and Dagster Helm values, never the project image or a ProjectRevision. The local root
and the s3-cloud root that Scaleway and OVHcloud share receive each stage's row
as their `query_sizing` Terraform variable.

Every size is one coordinator that also runs the queries: `medium` and `large`
give it a larger heap and more memory per query, not workers. Workers wait for
network flows to the coordinator and fault-tolerant execution
([#324](https://github.com/OpenLakeForge/openlakeforge/issues/324)). The
`medium` and `large` values are not measured yet. The node pool must have room
for the coordinator: a `medium` one requests 10Gi of memory and 2 CPUs, a
`large` one 20Gi and 4 CPUs, beside the rest of the stack. On `scaleway` and
`ovhcloud` the [node pool](#sizes-and-the-node-pool) provides it.

Every `query.size` row sets `max_stage_count: 300`, twice Trino's default of
150. A query uses about two stages per table it reads, so one Gold query can
read at most about 150 tables; Trino refuses a wider one with
`QUERY_HAS_TOO_MANY_STAGES`. Split such a model into staging models, each over
fewer tables. Each stage costs the coordinator scheduling work and memory, so
raise the value in `release/query-sizes.yaml` only together with the
coordinator heap.

`storage.size` picks one row of `release/storage-sizes.yaml`, which sets the
PVC size of the SeaweedFS master, filer and volume server and the number of
volume slots on the volume server. It reaches the local and Azure roots as the
`storage_size` Terraform variable. The Terraform SeaweedFS module and `olf`
(for the expansion rule below) read that one file. The `medium` and `large` rows are provisional starting
values taken from the rough ranges below; the #329 report will calibrate them,
and nothing here has measured how much data a host or cluster needs for them.
A capacity preflight is #327.

| Size | Trino (`release/query-sizes.yaml`) | SeaweedFS volume server | Master / filer metadata | Aimed at (provisional) | Available |
| --- | --- | --- | --- | --- | --- |
| `small` | Coordinator only (`workers: 0`), 2G heap, 4Gi memory limit | 20Gi, 80 slots | 1Gi / 5Gi | Tens of GB: laptop, evaluation | Yes |
| `medium` | Coordinator only, 8G heap, 12Gi memory limit | 300Gi, 380 slots | 2Gi / 20Gi | A few hundred GB: one team, one or two domains | Yes; Trino not on `aws` or `azure` |
| `large` | Coordinator only, 16G heap, 22Gi memory limit | 2Ti, 2128 slots | 5Gi / 50Gi | 1-5 TB: several domains of about 100 tables each | Yes; Trino not on `aws` or `azure` |

#### Sizes and the node pool

Only Trino scales with size, so on `scaleway` and `ovhcloud` the node pool
follows the largest enabled stage's `query.size`, unless
[`spec.cluster.nodes`](#specclusternodes) names a type or a count. There is no
cluster size of its own; `olf profile resolve` prints the result, such as
`nodes: type=DEV1-XL (follows query=small) count=2 (follows query=small) disk_gb=unset (default)`.
The rows live in `release/node-sizes.yaml` and are provisional until `olf bench` and billed
sessions measure them
([#338](https://github.com/OpenLakeForge/openlakeforge/issues/338)). Run
live so far: `small` on Scaleway, `small` and `medium` on OVHcloud.

| `query.size` | `scaleway` | `ovhcloud` |
| --- | --- | --- |
| `small` | 2 x `DEV1-XL` | 2 x `b3-16` |
| `medium` | 3 x `DEV1-XL` | 3 x `b3-16` |
| `large` | 3 x `PRO2-S` | 3 x `b3-32` |

Changing `query.size` and running `olf infra deploy` again changes the pool,
and olf has no migration step for it. A node-count change is an in-place pool
update. A node-type change replaces the pool (the node type is a replace-on-change
argument of `scaleway_k8s_pool` and `ovh_cloud_project_kube_nodepool`). The
foundation has one pool and no `create_before_destroy`, so the old nodes go
before the new ones exist and every pod restarts. In the table that is any move
to or from `large`; `small` to `medium` only adds a node.

#### Changing the storage size

A volume only grows. `olf deploy` compares `storage.size` with the
PersistentVolumeClaims it finds before it changes anything:

| Change | Result |
| --- | --- |
| Same size, or a first deployment | Nothing to do. |
| Larger, and the claim's StorageClass sets `allowVolumeExpansion: true` | `olf` expands the claims, then applies. The data stays. |
| Larger, and the StorageClass does not allow expansion | Refused before anything is applied. The message names the StorageClass. |
| Smaller | Refused before anything is applied, whatever the StorageClass allows. |

`olf` never deletes and recreates a volume to apply a size. Kubernetes does not
let a StatefulSet's volume claim template change, which is where the SeaweedFS
chart writes the size, so when it expands claims `olf` also deletes the three
SeaweedFS StatefulSets with `--cascade=orphan` (the controller objects only;
pods and volumes are left alone) and the apply recreates them.

On the local profile the kind cluster's default StorageClass, `standard`, is
the `rancher.io/local-path` provisioner. kind v0.32.0 installs it from
`pkg/build/nodeimage/const_storage.go` without `allowVolumeExpansion`, which
defaults to false, so a deployment on kind can start at any size but cannot
grow or shrink afterwards. Check what your cluster allows:

```bash
kubectl get storageclass -o custom-columns=NAME:.metadata.name,EXPANDABLE:.allowVolumeExpansion
```

To change the size where expansion is refused, start a deployment at the size
you want and move the data over. On the local profile that means rebuilding the
cluster, which deletes all Bronze, Silver and Gold data and the run history:

1. Set `spec.storage.size` in `openlakeforge.yaml`.
2. Run `olf destroy --provider local`.
3. Run `olf deploy --provider local`.
4. Re-run your pipelines to rebuild the tables from their sources.

`olf infra restore` cannot carry data across this change: it refuses a backup
taken with a different `openlakeforge.yaml`
([Back up and restore](../guides/backup-and-restore.md#limits)). If the tables
cannot be rebuilt from their sources, do not change the size.

### `spec.jobs`

One optional field, `size` (`small`, `medium` or `large`, default `small`).
It sets Dagster's run time limit, the Floe Job deadline and the Polaris token
lifetime for every job. It also sizes the run pods (the dlt Bronze extracts and
dbt) and the Floe Jobs of every job that the project's
[`jobs.yml`](descriptors.md#jobsyml) does not size, and it is the size a
`jobs.yml` entry without one starts from. It picks one row of
`release/job-sizes.yaml`, which a Terraform root receives as its `job_sizing`
variable. The local root (providers `local` and `onprem`) and the s3-cloud root
(`scaleway`, `ovhcloud`) pass it on; on `aws` and `azure` a size above `small`
fails validation, because their roots do not yet.
On a stack that deploys no Trino, the size also sets each stage's Dagster run-queue
limit (`max_concurrent_runs`: 2, 4 or 6); where Trino is deployed, `query.size` sets it.

| Size | Run limit | Run pod (request / limit) | Floe Job (request / limit, deadline) | Polaris token lifetime |
| --- | --- | --- | --- | --- |
| `small` | 4 h | 512Mi / 2Gi | 1 GiB / 6 GiB, 1 h | 1 h |
| `medium` | 12 h | 1Gi / 4Gi | 8 GiB / 12 GiB, 6 h | 6 h |
| `large` | 24 h | 2Gi / 8Gi | 16 GiB / 24 GiB, 18 h | 18 h |

On `scaleway` and `ovhcloud`, activation refuses a job part that no node of the
pool can hold (see [`jobs.yml`](descriptors.md#jobsyml)).

`small` is the laptop sizing, and a root passes nothing for it, so a profile
without `spec.jobs` deploys exactly as before. `medium` and `large` are not
measured yet and need a node pool with room for them: the Floe Job of a
`large` stage alone requests 16 GiB and 4 CPUs. Floe downloads each source
file to the Job's temporary directory, and no Job requests that disk, so the
node's root disk must hold about 3 times the Parquet being loaded at once on
that node. Measured on Scaleway with `large`: four entities of 10 GB files
used about 130 GB of node disk and were still growing when the Job was
evicted; 1 GB files loaded 2.1 TB in total on a 150 GB root disk. On Scaleway
set the disk with [`spec.cluster.nodes.disk_gb`](#specclusternodes)
([guide](../guides/cloud/deploy-to-scaleway.md#3-optional-configuration)).

The token lifetime is how long a token from Polaris lives, set to the Floe Job
deadline. Trino never refreshes the Gold dbt token during a query, so a Gold
statement may run as long as a Floe Job of the same size; a longer one is
refused at commit. It also applies to every other Polaris token of the
deployment.

### `spec.stages`

An object with at least one of the keys `dev`, `uat` and `prod`. Any other key is
rejected. A stage left out is disabled: `prod` is never created implicitly.

Each stage takes:

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `enabled` | boolean | `true` | Whether the stage is deployed. |
| `capabilities` | object | the preset's defaults | Optional services in this stage. |
| `source_egress` | object | absent: no external egress | External ports this stage's Bronze sources reach. |

`capabilities` takes:

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `analytics` | boolean | `false` | Deploy Superset in this stage. |
| `governance` | boolean | `false` | Deploy OpenMetadata governance for this stage. |

The preset defaults apply only when the stage has no `capabilities` object at
all. Once `capabilities` is written, a capability it leaves out is `false`.
A disabled stage resolves both capabilities to `false` whatever was written.

`source_egress` takes one field, `ports`: a non-empty list of distinct TCP port
numbers. On `local`, the stage's Dagster run pods may open those ports to any
address outside the cluster's pod and Service ranges, and no other pod gets
them; a stage without `source_egress` reaches nothing outside the cluster
([ADR 0017](../adr/0017-local-network-policy-and-rbac.md), F34). NetworkPolicy
cannot name a host, so the hosts themselves stay in the stage's source
bindings. The AWS and Azure roots apply no NetworkPolicy, so there the field
has no effect. A disabled stage gets no egress whatever was written.

```yaml
stages:
  dev:
    source_egress:
      ports: [443, 5432] # an HTTPS API and a PostgreSQL source
```

### `spec.project`

Omit the block and the deployment uses OpenLakeForge's public example image
(`ghcr.io/openlakeforge/openlakeforge/project-code`). Declare it and the deployment is yours:
it never falls back to the example.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `repository` | `https://` or `ssh://` URL | no | Where the project's source lives. Provenance only: `olf infra project image` and `build` use the checked-out directory, never a fetched ref. |
| `image.repository` | `host[:port]/path` | no on `aws`/`azure` (the provider registry, ECR or ACR, is used), yes on `local`, `scaleway` and `ovhcloud` | The project-code image repository. Registry host first, lowercase, no tag or digest. A bare `acme/code` is rejected, not read as Docker Hub. |
| `image.pull_secret_ref.name` | Kubernetes Secret name | no | A `kubernetes.io/dockerconfigjson` Secret you create in each stage namespace, for a private image. The profile holds the name, never the credential. |

The block must declare `repository` or `image`. Unknown fields (`password`,
`token`, ...), credentials or a query string in a URL, and a tag or digest on
the image are rejected, as is a pull secret without an `image`.

The image repository resolves in this order, first match wins
(`olf profile resolve` prints the winner as `project.source`):

1. `spec.project.image.repository` (`profile`);
2. `PROJECT_CODE_IMAGE_REPOSITORY`, or its `AWS_`/`AZURE_` alias
   (`environment`; a malformed value is an error);
3. the provider registry, for a project that declares only `repository` on
   `aws` or `azure` (`provider-default`);
4. the public example, only when `spec.project` is absent (`public-example`).

Existing profiles have no `spec.project` and keep working unchanged.

On the `local` provider the public example is the project-code image the release
published, pinned by digest in the `project_code` entry of the package's
`release/component-catalog.yaml`. `olf infra deploy` pulls it once on the workstation
and loads it into kind, so no Docker build and no registry credential is needed
and the pods pull nothing. A
source checkout carries no such entry (a release stamps in the digest of the
image built from its own commit), so there `olf infra deploy` builds the example
locally. So does anything that is not the unmodified example: a `lakehouse_code/`
in your project that differs from the bundled one, `PROJECT_CODE_IMAGE_TAG`, or
a machine that is not amd64 (the release image is amd64 only).
On `aws` and `azure` the same pin is deployed as it is, with the same conditions
(a non-amd64 `*_IMAGE_PLATFORM` also builds): the cluster pulls the public
package, and nothing is built or pushed to ECR or ACR. Anything else builds and
pushes to the provider registry. For the example, `olf infra project image` prints that
pinned reference without building, so `olf infra project build` and `olf infra project deploy`
promote one image digest through the stages. On `local`, `olf infra project image`
pushes to the resolved repository above; a `lakehouse_code/` that differs from
the bundled one with neither `spec.project.image.repository` nor
`PROJECT_CODE_IMAGE_REPOSITORY` is refused, never pushed to the public example's
package.

```yaml
# Local, your own image on GHCR (private: also name the pull secret).
project:
  repository: https://github.com/acme/lakehouse.git
  image:
    repository: ghcr.io/acme/lakehouse-code
    pull_secret_ref: {name: ghcr-pull}
# AWS: ECR is the default registry, so only the source is declared.
project:
  repository: https://github.com/acme/lakehouse.git
# AWS/Azure with an explicit registry.
project:
  image:
    repository: 123456789012.dkr.ecr.eu-west-1.amazonaws.com/acme/lakehouse-code  # or acme.azurecr.io/...
```

> [!NOTE]
> `olf infra project deploy` and the artifacts phase of `olf infra deploy` both read
> `spec.project`, so both consume `pull_secret_ref`. `olf infra deploy` also takes
> `image.repository` from the profile, except on `aws` and `azure`, which push to their
> own registry.

#### Pulling a private image

`olf` never creates the pull Secret and never reads a registry credential.
Create it yourself in each stage namespace that runs the project, with a
read-only token (for GHCR, a personal access token with `read:packages`; not
the Actions `GITHUB_TOKEN`, which expires with the workflow run):

Set `KUBECONFIG_FILE` to the kubeconfig olf uses for this deployment (see
`--kubeconfig-path` in [Options shared by lifecycle commands](cli.md#options-shared-by-lifecycle-commands);
on `onprem`, the one in the `cluster.context` row above) and `KUBE_CONTEXT` to
its context (on `onprem`, `spec.provider.cluster.context`, because olf never reads
the kubeconfig's current context). `GHCR_USER` and `GHCR_TOKEN` are your account
and its read-only token.

```bash
KUBECTL="$(olf toolchain path kubectl)"
"$KUBECTL" --kubeconfig "$KUBECONFIG_FILE" --context "$KUBE_CONTEXT" \
  create secret docker-registry ghcr-pull -n olf-dev \
  --docker-server=ghcr.io --docker-username="$GHCR_USER" --docker-password="$GHCR_TOKEN"
```

Repeat for each other stage the profile enables (`olf-uat`, `olf-prod`). To rotate, recreate the Secret under the
same name; running pods keep their pulled image and the next pull uses the new
token. Before rolling anything out, `olf infra project deploy` and the artifacts phase of
`olf infra deploy` check that the Secret exists in the stage namespace, has type `kubernetes.io/dockerconfigjson` and
lists the image's registry. A failed check leaves the running revision and
`ACTIVE.json` untouched. It does not contact the registry, so an expired or
revoked token shows up as `ImagePullBackOff` on the pod.

The platform phase creates the stage namespaces, so on a first deploy the Secret
cannot exist before it. `olf infra deploy` then completes every earlier phase and
stops at artifacts with the `kubectl create secret` hint. Create the Secret in each
enabled stage's namespace, then run `olf infra deploy --phase artifacts` with the
same options as the first run (`--stage`, `--project-root`), or it activates the
default stage instead.

The activation then names the Secret in `imagePullSecrets` on the code-location
Deployments (and, through them, Dagster run pods) and, on a provider with no node
log collector (AWS and Azure), on the `openlakeforge-k8s-log-archive` CronJob, and
adds it to the stage's `dagster` ServiceAccount, which Floe Jobs run as. A rollback restores the Secret the
previous release used.

### `spec.observability`

Names capabilities, not products: no field selects a metrics or log backend.
It is platform-wide, not per stage. `olf profile validate` and `olf profile
resolve` check and print it, and `olf profile resolve --json` reports the
resolved values as `observability`, including when the block is omitted.
Terraform reports the resolved values in the provider contract's
[`shared.observability`](../architecture/provider-contracts.md#sharedobservability),
but only metrics and the alerts act on them today, on the local provider:
`metrics.enabled` deploys a Prometheus server in `olf-system` that keeps
`metrics.retention_days` of history on a volume sized by `spec.storage.size`
([ADR 0024](../adr/0024-metrics-prometheus-reference-and-read-path.md); the
series it serves and its footprint are in [metrics](metrics.md)), and with
at least one receiver an evaluator CronJob posts notifications to it ([send
alerts to a webhook](../guides/operations/alerts.md)). The other fields change
no running component yet.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `logs.archive.retention_days` | integer, 1 to 3650 | `30` | How long the durable log archive keeps logs. On `local`, `onprem` with SeaweedFS, `scaleway` and `aws` the object store expires archived logs after this many days, under the prefixes listed in [the log archive guide](../guides/operations/log-archive.md#retention). The archive is always on, so there is no `enabled` switch and a profile that sets `logs.archive.enabled` is rejected. |
| `logs.search.enabled` | boolean | `false` | Indexed log search. Browsing archived logs does not need it. |
| `metrics.enabled` | boolean | `false` with `preset: slim`, `true` with `preset: full` | Metrics collection and history. An explicit value wins over the preset. |
| `metrics.retention_days` | integer, 1 to 3650 | `7` | How long metrics history is kept. |
| `grafana.enabled` | boolean | `false` | Grafana for operators. |
| `alerts.receivers` | list | empty | Where alert notifications go; see below. |
| `alerts.platform_receivers` | list of receiver names | every receiver | The receivers told about platform conditions: a stage whose Dagster cannot be read (`stage_unreadable`), an alert policy the evaluator cannot use (`policy_unreadable`), a degraded platform service (`service_degraded`) and a platform API the evaluator cannot read (`health_unreadable`). A project's `alerts.yml` cannot route these. Each name must be a declared receiver; the list is non-empty and has no repeats. |

A receiver takes `name` (lowercase, same pattern as `metadata.name`, unique in
the list) and `type`, both required. The types are `webhook`, a generic HTTPS
endpoint, and `github-discussions`, a repository's Discussions; `email` and
`slack` are rejected until they exist. The other required fields depend on the
type:

| Type | Required | Rejected |
| --- | --- | --- |
| `webhook` | `secret_ref` | `repository`, `category` |
| `github-discussions` | `repository`, `category` | `secret_ref` |

`secret_ref` takes `name` and `key`, both required: the Kubernetes Secret
(created out-of-band) and the data key that hold the receiver's credential. A
credential written inline is rejected as an unknown field.

`repository` is `owner/name` (letters, digits and `-` in the owner; letters,
digits, `.`, `_` and `-` in the name) and `category` is the name of a
Discussions category in it. A `github-discussions` receiver holds no
credential of its own: it posts as the GitHub App whose credentials sit in the
Secret `spec.identity.github.oauth_app_secret_ref` names (keys `app-id` and
`private-key`), so the profile must set `spec.identity.issuer: github` and the
App must be installed on the repository's owner with the Discussions
permission ([Connect GitHub](../guides/identity/connect-github.md)).

`olf infra alerts bind` has nothing to bind for a `github-discussions` receiver.

```yaml
identity:
  issuer: github
  github:
    organization: my-org
    teams:
      platform-admin: [olf-admins]
    oauth_app_secret_ref:
      name: github-oauth-app
observability:
  alerts:
    receivers:
      - name: team-discussions
        type: github-discussions
        repository: my-org/olf-alerts
        category: Alerts
        stages: [dev, prod]
```

A receiver may also take `stages`, a non-empty list of stage names without
repeats (`dev`, `uat`, `prod`), each of which must be enabled in `spec.stages`.
It limits the receiver to alerts from those stages. Leaving it out means every
enabled stage, and `olf profile resolve --json` always shows the effective list.

`alerts.platform_receivers` lists the receivers that get platform conditions.
A receiver left out still gets the alerts a project's `alerts.yml` routes to
it. `olf profile resolve --json` shows the effective list as
`observability.alerts.platform_receivers`. A receiver's `stages` limits platform
conditions too, so a `prod`-only receiver never hears about `dev`.

```yaml
observability:
  logs:
    archive:
      retention_days: 90
  metrics:
    enabled: true
  alerts:
    receivers:
      - name: on-call
        type: webhook
        stages: [prod]
        secret_ref:
          name: alert-webhooks
          key: webhook-url
      - name: data-eng
        type: webhook
        secret_ref:
          name: alert-webhooks
          key: chat-url
    platform_receivers: [on-call]
```

### `spec.access`

Declaring the block turns the ingress on; `access: {}` asks for the defaults.
Without it there is no ingress at all.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `base_domain` | string | `olf.localhost` | Lowercase DNS name with at least one dot. Every service host is `<service>.<base_domain>` or `<service>-<stage>.<base_domain>`, and the portal is served at the base domain itself. |
| `tls` | `none`, `local-ca`, `external` or `acme` | `none` on `local` and on a `*.localhost` base domain, `acme` on `scaleway` and `ovhcloud` with a public one, `local-ca` elsewhere | Who terminates TLS for the routes. `none` serves plain HTTP and is valid only on `local`, `scaleway` or `ovhcloud` with a `*.localhost` base domain. On `scaleway` and `ovhcloud` nothing is published: `olf infra forward` forwards Traefik on `127.0.0.1:80` and the stack answers at `http://<base_domain>` (binding port 80 needs root or `net.ipv4.ip_unprivileged_port_start=80`), and any other `tls` on a `*.localhost` base domain is refused. `acme` (only `scaleway` and `ovhcloud`, only with a public `base_domain`, and then the only value they accept) publishes Traefik behind a LoadBalancer and gets one Let's Encrypt HTTP-01 certificate per host, so DNS for `<base_domain>` and every route host (`auth.`, `oauth2.`, `dagster-<stage>.` and so on) must already point at the LoadBalancer. The first `olf infra deploy` creates the LoadBalancer before the platform and prints its public address: create A records to it for `<base_domain>` and `*.<base_domain>`; certificates are issued once DNS resolves. On `ovhcloud`, pods resolve those names to Traefik's Service through the `openlakeforge.include` key of `kube-system/coredns-custom`, so the HTTP-01 self check does not hairpin through the LoadBalancer. It requires `acme_email` and `spec.identity`. `local-ca` signs the routes with a CA the platform creates; it is for evaluation, because every browser must trust that CA (`olf infra access trust`). `external` means your own proxy, tunnel or load balancer terminates HTTPS in front of OpenLakeForge: Traefik serves HTTP and every generated URL, callback and cookie is `https://`; it needs a `base_domain` that does not end in `.localhost`. `issuer` was the v1alpha1 name of this field and is rejected in v1beta1. cert-manager and the CA are deployed with every value, for the CA ConfigMap the pods mount; with `none` the CA is not backed up (ADR 0013 D9). |
| `acme_email` | email address | none | The Let's Encrypt account contact. Required with `tls: acme`, refused with any other `tls`. |
| `acme_dns01` | object | none (HTTP-01) | Solve ACME with DNS-01 through Cloudflare; only with `tls: acme`. See [ACME DNS-01 with Cloudflare](#acme-dns-01-with-cloudflare). |
| `trusted_proxies` | list of CIDR blocks | none | Required with `tls: external`, refused with any other `tls`. The address range your proxy connects to Traefik from; only those peers' `X-Forwarded-Proto` and `X-Forwarded-Host` are believed, and a request from anywhere else is handled as plain HTTP whatever headers it carries. `0.0.0.0/0` and `::/0` are refused. |
| `portal.enabled` | boolean | `true` | Deploy the portal at the base domain. `false` leaves it out: `<base_domain>/signed-out.html` and the base domain root answer one-line HTML pages (`Signed out` and `OpenLakeForge`) from a static server, the access-denied page loses its "Return to the portal" link, alert notifications carry no portal link, and the platform API keeps answering at `/api`. `olf profile resolve` prints `portal: on` or `portal: off`. Built for every provider that serves `spec.access`. |

#### ACME DNS-01 with Cloudflare

HTTP-01 is the default. It needs, for every routed name, a public A record to
the LoadBalancer that is **DNS only** (a grey cloud in Cloudflare: a proxied
record sends the challenge to Cloudflare, not to the cluster). cert-manager's
self-check resolves from inside the cluster, so a lookup made before the records
existed can leave NXDOMAIN cached; if a challenge stays pending with
`no such host`, run `kubectl -n kube-system rollout restart deployment coredns`.

`acme_dns01` swaps the solver for DNS-01 through Cloudflare, so issuance no
longer depends on the A records, their proxy status or in-cluster DNS. Create a
Cloudflare API token with `Zone · DNS · Edit` and `Zone · Zone · Read` for the
zone that holds `base_domain`, then store it in the shared namespace
(`olf-system`), which is cert-manager's cluster resource namespace and where the
ClusterIssuer reads it from:

```bash
kubectl create namespace olf-system   # skip if it exists; the platform apply adopts it
kubectl -n olf-system create secret generic cloudflare-api-token --from-literal=api-token=<token>
```

`olf infra deploy` refuses to apply while that Secret or its key is missing, and
reads key names only. Every name must sit under that one zone.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `acme_dns01.provider` | `cloudflare` | none | **Required** with the block; the only accepted value. |
| `acme_dns01.api_token_secret_ref.name` | Secret name | none | **Required.** The Secret holding the token. |
| `acme_dns01.api_token_secret_ref.key` | Secret key | `api-token` | The key in that Secret that holds the token. |

```yaml
access:
  base_domain: data.example.com
  tls: acme
  acme_email: ops@example.com
  acme_dns01:
    provider: cloudflare
    api_token_secret_ref:
      name: cloudflare-api-token
```

### `spec.identity`

Declares who signs in. `issuer` selects one of two shapes, and the other
shape's fields are rejected.

| Field | Type | Applies to | Meaning |
| --- | --- | --- | --- |
| `issuer` | `github` or `external` | both | **Required.** Which OIDC issuer signs people in. |
| `github` | object | `github` | **Required** for `github`; rejected for `external`. |
| `issuer_url` | string, `https://` URL | `external` | **Required.** The issuer's URL; the token `iss` claim must equal it. It needs a host and no query, fragment, whitespace or control characters. |
| `role_claim` | string, non-empty | `external` | **Required.** The token claim holding role values, for example `groups` or `cognito:groups`. |
| `role_mapping` | object | `external` | **Required.** Canonical role to the claim values that grant it. |
| `client_ids` | object | `external` | Optional issuer-assigned client ids, keyed by consumer. |

For `github`, `issuer_url`, `role_claim`, `role_mapping` and `client_ids` must
not be written: `olf` derives them (`role_claim` becomes `groups`, and each role
maps to `<organization>:<slug>` for its teams).

The canonical roles, highest first, are `platform-admin`, `data-engineer`,
`analyst` and `viewer` (`release/identity-roles.yaml`). Any other role name is
rejected.

#### `spec.identity.github`

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `organization` | string, `^[A-Za-z0-9-]+$` | yes | The organisation login exactly as GitHub shows it, case included: Dex compares it exactly. |
| `host` | hostname string | no | A GitHub Enterprise Server hostname, with no scheme or path. Absent means `github.com`. Dex then trusts the platform CA for it. |
| `teams` | object | yes | Canonical role to a list of GitHub team slugs. At least one role. |
| `oauth_app_secret_ref` | object | yes | The Secret holding the GitHub OAuth App client id and secret. |

`teams` rules: each key is a canonical role; each value is a non-empty list of
team slugs as GitHub shows them in the team URL (`olf` lowercases them). A slug
may not repeat within a list, and one team may not map to two roles.

`oauth_app_secret_ref`:

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `name` | string | none; **required** | The Kubernetes Secret's name: a DNS subdomain of at most 253 characters, each label at most 63. You create the Secret; the profile never carries a value. |
| `client_id_key` | string | `client-id` | The Secret key holding the client id. |
| `client_secret_key` | string | `client-secret` | The Secret key holding the client secret. Must differ from `client_id_key`. |

Keys match `[-._a-zA-Z0-9]+` and are at most 253 characters.

#### `spec.identity.role_mapping` (`external` only)

An object whose keys are canonical roles (at least one). Each value is a
non-empty list of non-empty claim-value strings. A value may not repeat within a
role, and one claim value may not map to two roles.

#### `spec.identity.client_ids` (`external` only)

An object with at least one key from `perimeter`, `superset`, `openmetadata`
and `olf-cli`; each value is a non-empty string. A consumer left out uses its
own name as the client id. `external` deploys no issuer: you provide the three
client Secrets the contract names, as described in ADR 0014. `olf-cli` is a
public client and has no Secret.

---

## Cross-field rules

| Rule | Rejected when |
| --- | --- |
| Platform version is a release or a line | `spec.platform.version` is not a string like `0.9`, `0.9.2` or `0.9.0-beta.1`, or `spec.platform` holds another key. |
| At least one stage runs | Every stage is disabled. |
| DEV gates the others | `uat` or `prod` is enabled while `dev` is disabled or absent: every promotion sources from DEV. |
| Storage size is not for managed storage | `spec.storage.size` is set with `type: aws`, `scaleway` or `ovhcloud`: the object store is managed, so there is no volume to size. `storage.adapter: s3` (`aws`) and `s3_compatible` (`scaleway`, `ovhcloud`) are accepted. |
| Trino maintenance needs a Trino | `spec.maintenance.engine` is `trino` on a stack that [deploys none](#specqueryengine-and-speccomputeengine), or `bergman` on `aws` or `azure`. |
| Region is cloud-only | `spec.provider.region` is set with `type: local`. |
| Account is for three clouds | `spec.provider.account` is set with any `type` but `scaleway`, `ovhcloud` or `azure`, or holds a key other than `project_id` (`scaleway`), `service` (`ovhcloud`) or `resource_group` and `create_resource_group` (`azure`, where `resource_group` is required). |
| Tags are for four clouds | `spec.provider.tags` is set with `type: local` or `onprem`, is empty, or holds a key or value outside the [rule above](#cloud-tags), or a value that is not a string. |
| Region is missing | `type` is `aws`, `azure`, `scaleway` or `ovhcloud` and `spec.provider.region` is not set. |
| Identity needs access on local | `type: local` has `spec.identity` but no `spec.access`: sign-in needs the route hostnames. |
| Onprem access needs identity and a real domain | `type: onprem` declares `spec.access` without `spec.identity`, or with a `base_domain` ending in `.localhost`. |
| Authentication off publishes nothing | There is no `spec.identity`, and `spec.access` is declared on `aws` or `azure`, or with a `base_domain` not ending in `.localhost` on `local`. Without identity no one signs in, so it is allowed only where nothing is reachable beyond the operator's machine (never on `onprem`, where any `spec.access` is published): locally on `*.localhost`, on `scaleway` and `ovhcloud` with a `*.localhost` base domain (reached through one `olf infra forward`; a public one needs `spec.identity`), and on the clouds without `spec.access`, where services are reached with `olf infra forward`. |
| A local, Scaleway or OVHcloud project names its image | `type: local`, `scaleway` or `ovhcloud` declares `spec.project` without `image.repository`: none has a default registry. |
| Plain HTTP is for `*.localhost` | `spec.access.tls` is `none` and the provider is not `local`, `scaleway` or `ovhcloud`, or `base_domain` does not end in `.localhost`. |
| Scaleway and OVHcloud sign-in needs a published domain | `type: scaleway` or `ovhcloud` declares `spec.identity` together with `spec.access` on a `*.localhost` `base_domain`. |
| Scaleway and OVHcloud tls mismatch | `type: scaleway` or `ovhcloud` declares `tls` other than `none` on a `*.localhost` `base_domain`, or other than `acme` on a public one. |
| ACME contact | `tls: acme` without a valid `acme_email`, `acme_email` with another `tls`, or `tls: acme` on a provider other than `scaleway` or `ovhcloud`. |
| ACME DNS-01 | `acme_dns01` with a `tls` other than `acme`, a `provider` other than `cloudflare`, a missing `api_token_secret_ref.name`, an invalid Secret name or key, or any other field. |
| External TLS needs a public name | `spec.access.tls` is `external` and `base_domain` ends in `.localhost`: no upstream proxy can terminate TLS there. |
| Renamed TLS field | `spec.access` says `issuer`, the v1alpha1 name of `tls`. |
| Trusted proxies | `tls` is `external` without `trusted_proxies`; `trusted_proxies` with another `tls`; an entry that is not a CIDR block, or that is `0.0.0.0/0` or `::/0`. |
| Portal off | `portal` is not an object, sets a field other than `enabled`, or `enabled` is not a boolean. |
| Issuer shape | `external` lacks `issuer_url`, `role_claim` or `role_mapping`; `github` lacks `github` or sets `issuer_url`, `role_claim` or `role_mapping`; `github` is set without `issuer: github`; `client_ids` is set without `issuer: external`. |

On `local`, `olf infra deploy` also refuses a `spec.access.tls` other than
`local-ca`, `none` or `external` before it creates the cluster.

> [!NOTE]
> `olf init` writes a profile with `access: {tls: none}` and no
> `spec.identity`: plain HTTP on `*.olf.localhost` with authentication off.

---

## Related

* [ADR 0011: Deployment Profile and stages](../adr/0011-deployment-profile-and-stages.md)
* [ADR 0013: service access](../adr/0013-service-access-and-ingress.md)
* [ADR 0014: identity and authorization](../adr/0014-identity-and-authorization.md)
* [`olf` CLI](cli.md)
