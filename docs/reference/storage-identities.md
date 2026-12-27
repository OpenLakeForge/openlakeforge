# Storage identities

Every S3 identity OpenLakeForge uses on an object store: its Secret and the
buckets and prefixes it needs. SeaweedFS mints these identities in the cluster
today; a store without that gateway (Scaleway, OVHcloud, a customer-run store)
needs the same set, minted in the cluster by the store's module or supplied by
the operator as Kubernetes Secrets.

Each Secret holds an access key and a secret key. The stage identity's Secret
and its key names are the ones the provider contract's `stages.<stage>.storage`
names (`credentials_secret_name`, `access_key_id_key`,
`secret_access_key_key`). Every other Secret is named by the deployment root's
wiring, not the contract, and holds the keys its module reads:
`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in every module today (the log
collector, for one, reads nothing else). Secret
names below are the local root's. Every
identity lives in the shared namespace (`olf-system`) except the stage
identity, which lives in its stage's namespace.

## Which mode needs which identities

Every mode needs every identity below: the stage's Dagster runs (Floe, dlt,
dbt) read and write with the stage identity whether or not the store has STS.
The mode changes only how Trino and the in-pod compute engines get credentials
([ADR 0019](../adr/0019-data-plane-authorization-deferral.md) D4). With STS,
Trino holds no storage key and reads with credentials Polaris vends per table
through STS `AssumeRole`; SeaweedFS serves STS on its S3 port (local, on-prem
and Azure). Without STS, Polaris creates the catalog with
`stsUnavailable: true` and Trino also uses the stage identity, so its
storage-level fence is per stage instead of per table. The mode follows the provider contract: the
generic S3-compatible adapter (`storage.s3_compatible.generic`) without an
`sts_endpoint` is keyed; every other Polaris stage needs one.

## How each mode works

With STS, the credentials Polaris vends last 15 minutes and are cached for 5.

The in-pod compute engines (Polars, DuckDB, Spark) follow the same rule as
Trino. The activation sets `OPENLAKEFORGE_STORAGE_CREDENTIALS_MODE` on the code
servers from the provider contract, and each dbt profile chooses its output from
it. An image built before those profiles always asks for vended credentials, so
runtime contract 2 marks the images that carry them, and activation refuses a
revision built at contract 1 on an in-pod stage without STS. Trino stages, and
stores that vend, still run contract 1 revisions. Floe reads with the stage's
key, without delegation, in both modes.

Trino's stage key without STS is an interim for Iceberg REST remote signing,
where Polaris keeps the key and signs each S3 request. That waits for Polaris's
`/sign` endpoint, which answers 501 in 1.9, and for Trino remote signing that
works with `session=USER`; Trino's open implementation requires `session=NONE`
([#1630](https://github.com/OpenLakeForge/openlakeforge/issues/1630)). Until
then, on a shared coordinator a stage with a named Secret reads only with its
own key, and a stage with none reads with the storage contract's key.

To move between modes a stack is redeployed: the bootstrap refuses an adopted
catalog in the other mode. No command drops a catalog, a removed stage's
included.

## The identities

`<stage>` is `dev`, `uat` or `prod`; `<ops>` is the ops bucket. A grant of
`Read, Write, List` on a prefix covers every object under it.

| Identity | Secret | Grant | Used by | When |
| --- | --- | --- | --- | --- |
| `openlakeforge-platform` | `seaweedfs-s3-creds` | Admin on every bucket | Polaris: its own storage calls and, with STS, the `AssumeRole` that vends table credentials | Always |
| `openlakeforge-<stage>` | `seaweedfs-<stage>-s3-creds`, in the stage namespace | Read, Write, List on the stage's Bronze, Silver and Gold buckets and on `<ops>/activations/<stage>/*` | The stage's Dagster runs (Floe, dlt, dbt); in keyed mode also the stage's Trino | One per enabled stage |
| `openlakeforge-log-collector` | `log-collector-s3-creds` | Write on `<ops>/activations/<stage>/logs/v2/*` for each stage and on `<ops>/platform/logs/v2/*` | Log collector | Always |
| `openlakeforge-platform-api-logs` | `platform-api-log-reader-s3-creds` | Read, List on `<ops>/activations/<stage>/logs/k8s/*` and `.../logs/v2/*` for each stage, and on `<ops>/platform/logs/v2/*` | Platform API, archived logs | With the platform API |
| `openlakeforge-platform-api-quality-<stage>` | `platform-api-quality-reader-<stage>-s3-creds` | Read, List on `<ops>/activations/<stage>/run-artifacts/quality/*` | Platform API, quality summaries | With the platform API; one per stage |
| `openlakeforge-quality-sync-<stage>` | `quality-reconciler-<stage>-s3-creds` | Read, List on `<ops>/activations/<stage>/run-artifacts/quality/*`; Read, Write, List on `<ops>/activations/<stage>/quality-sync/*` | Quality reconciler | One per governed stage |
| `openlakeforge-platform-api-audit` | `platform-api-audit-writer-s3-creds` | Write on `<ops>/audit/platform-api/*` | Platform API, audit records | With the platform API |
| `openlakeforge-platform-api-files` | `platform-api-files-s3-creds` | Read, Write, List on every stage's Bronze, Silver and Gold buckets and on `<ops>` | Platform API, files explorer | With the platform API |
| `openlakeforge-alerts` | `alert-evaluator-s3-creds` | Read, Write, List on `<ops>/alerts/*`; Read, List on `<ops>/activations/<stage>/run-artifacts/quality/*` for each stage; Read on `<ops>/activations/<stage>/ACTIVE.json*`, `<ops>/activations/<stage>/revisions/*` and `<ops>/project/revisions/*` | Alert evaluator | With alert receivers |
| `openlakeforge-platform-api-alerts` | `platform-api-alert-state-s3-creds` | Read, List on `<ops>/alerts/state/*` | Platform API, open incidents | With the platform API and alert receivers |

A stage identity names its own three layer buckets and its own ops prefix,
never another stage's.

## What a store without STS must provide

A store with no module of its own gets nothing from OpenLakeForge: the operator
creates one key per row above that applies to the deployment and stores it in
that row's Secret, under the key names above. A store module that has an
identity API mints them instead, as the Scaleway module does below. The platform
identity is the broadest: on a store whose IAM cannot express it, Polaris holds
a key with access to every stage's buckets, in keyed mode as with STS.

## How keys are made on Scaleway

The module `infra/terraform/modules/storage/scaleway-object-storage` splits the
work by whether it holds a secret (ADR 0014: no key enters Terraform state, an
output or the contract):

| Piece | Made by | Why there |
| --- | --- | --- |
| Buckets, with `force_destroy = false` unless the operator confirms `olf infra destroy` emptying them (`empty_buckets_on_destroy`, set by a targeted apply before the destroy and never on a deploy) | Terraform | No secret; a deploy, rename or replacement never deletes data |
| One IAM application per identity above, named `<deployment>-<identity>` | Terraform | No secret; `terraform destroy` removes it |
| One project-scoped IAM policy per application, with the Object Storage permission sets its row needs (delete only where the row writes) | Terraform | No secret; without it a bucket policy alone gives AccessDenied |
| One bucket policy per bucket, granting each application its row, compacted to Scaleway's limit (below) | Terraform | No secret; a change shows in the plan |
| One API key per application, written to that row's Secret in each namespace the row names | A Job in the cluster | Scaleway returns a key's secret once, at creation |

The IAM policy covers the whole project, so the bucket policies scope access:
on a bucket with a policy an application reaches only the prefixes the policy
names, and on a bucket with none it reaches everything its permission sets
allow. The module therefore gives every bucket it creates a policy, and its
project must hold only this deployment: any other bucket there with no policy is
open to every application. A bucket
policy also denies every principal it does not list, so each one grants the
operator's `admin_principal`, whose key Terraform runs with. A row confined to
a prefix may list only under it: its `s3:ListBucket` statement carries an
`s3:prefix` condition.

Scaleway accepts at most 10 statements in a bucket policy, and has no
`…IfExists` condition, so a prefix-scoped listing is always a statement of its
own. The module writes as few as it can. Only the first rule widens what a pod
reaches:

- The quality reconciler lists its stage's whole `activations/<stage>/*` on
  `<ops>`, so its listing is the stage key's statement. It can see the names of
  its own stage's other objects there, and still reads and writes only the
  prefixes of its row.
- An application's grants with the same verbs share one statement.
- A whole-bucket grant is one statement, for its objects and its listing.
- The platform API's container holds five keys: logs, quality, alert state,
  audit and files. The files key holds the whole ops bucket, so on that bucket
  the other four join its statement instead of keeping their narrower ones.
  This happens only on buckets where they already have a grant, and each key's
  IAM permission sets still cap it, so the log reader stays read-only.
- Statements that then differ only by principal are one statement.

The ops bucket is the one that fills up. It starts at 3 statements: the
operator, the platform and platform API keys, and the log collector. Each stage
adds 2, a governed stage 2 more for its quality reconciler, and alert
receivers add 3. So one governed stage needs 7, or 10 with alert receivers, and
one governed stage plus an ungoverned one needs 9. Two governed stages, or two
stages with alert receivers, need more than 10, and the plan stops with the
count instead of failing at apply. Splitting the ops bucket per stage would lift
the limit
([#1947](https://github.com/OpenLakeForge/openlakeforge/issues/1947)).

The Job calls Scaleway's IAM API with the operator's key, read from a Secret
the operator names (`operator_secret_name`); the key is never a Terraform
value. Each Secret it writes is annotated with the application it was minted
for. A Secret held in any of a row's namespaces is copied to the others, so a
redeploy reuses every key and calls Scaleway not at all. A key is minted only
when no namespace holds one for the current application: after a replaced
application (deleting an application deletes its keys) or a deleted Secret. The
Job then revokes up to 100 of the application's earlier keys; revoke any
further key by hand. To rotate one, delete its
Secret in every namespace and replace the module's
`module.key_job.kubernetes_job_v1.credentials` (`terraform apply -replace=...`).
Restart the Secret's consumers so they read it. The bucket policies grant by
application, so a rotated key needs no policy change.

The Job's Kubernetes side lives in the sibling module `storage/key-job`, which
annotates each Secret with `openlakeforge.io/key-owner`; it still reads the
earlier `openlakeforge.io/scaleway-application-id`, so an upgrade mints nothing.

A Secret left in a namespace you remove from `extra_namespaces` is not cleaned
up: the Job's Role there goes with the entry, so it can no longer delete the
copy. Delete that copy by hand. Its key stays valid until the identity's key is
rotated, by deleting all the identity's remaining Secrets so the Job mints a new
key and revokes the old ones.

## What a store module outputs

The `local` and `s3-cloud` roots read their store only through
`local.object_store` (their `contracts.tf`), so the services' wiring does not
depend on the store. A store module supplies these names:

| Name | Holds |
| --- | --- |
| `contract` | The S3-compatible storage contract: endpoint, region, bucket names, path-style flag and, when the store has STS, `sts_endpoint` and `sts_role_arn` |
| `stage_credentials` | Per stage: `credentials_secret_name`, `access_key_id_key`, `secret_access_key_key` (the stage identity) |
| `log_collector_secret_name` | The log collector's Secret |
| `log_reader_secret_name` | The platform API's archived-logs Secret |
| `quality_reader_secret_names` | Stage to the platform API's quality-reader Secret |
| `quality_sync_secret_names` | Stage to the quality reconciler's Secret, for governed stages |
| `audit_writer_secret_name` | The platform API's audit Secret |
| `files_secret_name` | The platform API's files-explorer Secret |
| `alerts_secret_name` | The alert evaluator's Secret |
| `alert_state_reader_secret_name` | The platform API's alert-state Secret |

A store module has two outputs: `contract` and `identities`, which holds every
other name. Its root computes them with `modules/storage/identities` and reads
them back from the store, so consumers wait for the Job that mints the keys.

Each Secret name is that row's Secret in the table above. A name or map entry
for an identity the deployment does not need is `null` or absent. How the keys
are created stays with the store module: its Job mints them in the cluster,
never in Terraform state
([ADR 0014](../adr/0014-identity-and-authorization.md)).

## OVHcloud Object Storage

`infra/terraform/modules/storage/ovhcloud-object-storage` provides every row above on OVHcloud, in keyed mode (no
STS). It is wired into the `s3-cloud` root. The credentials Job and the API-credentials Secret run in `job_namespace`, an operator namespace olf creates and Terraform never manages. Terraform holds no key and no bucket: a Job in the cluster makes both, and
never deletes a bucket or a user (it revokes a user's earlier keys when it mints a new one). `olf infra destroy` removes them instead (see Destroy below).

- **How a key is made.** Each row is one Public Cloud user with the `objectstore_operator` role, found again by its
  exact description `openlakeforge:<deployment>:<identity>`, so a rerun creates no second user. The Job waits for
  the user to be `ok`, imports its S3 policy (Read is `s3:GetObject`; Write is `s3:PutObject`, `s3:DeleteObject` and
  the multipart actions; List is `s3:ListBucket` on the bucket), and only then creates one S3 credential and writes
  it to the row's Secret. The minted user needs its grants, so a failed
  policy import fails the Job before that identity gets a new key or Secret (an existing one is left as it is). The policies are imported on every run, so they follow the inputs.
  A List grant on a prefix becomes `s3:ListBucket` on the bucket with a `StringLike` condition on `s3:prefix`, so a
  key lists only its own prefixes. OVHcloud enforces that condition (checked live on 2026-12-16).
- **The operator's Secret.** The Job signs in to the OVHcloud API with an IAM service account's OAuth2 client
  credentials, held in a Secret in the platform namespace under `OVH_CLIENT_ID` and `OVH_CLIENT_SECRET`. The
  account needs these actions on the project: `publicCloudProject:apiovh:user/get`, `user/create`,
  `user/policy/create`, `user/s3Credentials/create`, `user/s3Credentials/get` and `user/s3Credentials/delete` (a new
  key revokes the user's earlier ones), plus `user/delete` and `region/storage/get` for destroy.
- **Buckets.** Created with the platform identity's key, when `head-bucket` finds none. An OVHcloud bucket is private
  to its creator, so olf's own S3 clients read that key from the platform identity's Secret instead of using the
  operator's `OVH_S3_*` key.
- **Destroy.** `olf infra destroy` deletes data only after you confirm. Before anything changes it counts, with the platform key,
  the objects (versions and delete markers included) in the buckets the Job makes for this profile (`<profile>-ops`
  and `<profile>-<stage>-<layer>`; the state bucket and other deployments' buckets are never listed) and asks to
  delete them, or takes `--empty-buckets` as the answer; with no TTY and no flag it refuses. It stops the platform's
  bucket writers, and the platform Terraform destroy, which removes the platform Secret that holds the key, runs
  next. Only then does olf delete every object version, delete those buckets, and delete the Public Cloud users whose
  description starts with `openlakeforge:<profile>:`, which needs the service account's `user/delete` action. A bucket
  that is already gone is skipped. If that Secret is already gone, destroy asks the OVHcloud API whether any of those
  buckets or users remain: with none it goes on, and with some it stops before the foundation is destroyed and names
  them. The operator's S3 key cannot read them (a bucket is private to its creator), but it can be granted access one
  bucket at a time: `POST /cloud/project/{p}/region/{REGION}/storage/{bucket}/policy/{operatorUserId}` with body
  `{"roleName": "admin"}`, which needs the `publicCloudProject:apiovh:region/storage/policy/create` action (olf
  never uses it, so add it for the recovery or make the call with an identity that has it). That call replaces the operator user's whole storage policy, so a grant covers only the last
  bucket and the policy needs resetting afterwards. With it the operator's key can empty and delete that bucket. Then
  delete the users with `DELETE /cloud/project/{p}/user/{id}`.
- **Rotation.** The same as Scaleway's: delete a row's Secret in every namespace that holds a copy and replace the
  module's `module.key_job.kubernetes_job_v1.credentials`. The Job mints a new credential for the same user and
  revokes the user's earlier ones. A copy left in one namespace is copied back to the others instead, so the old key
  stays in use (the platform identity's Secret has a copy in each workload namespace). Restart the workloads that
  use the Secret so they read the new key. The Job annotates each Secret with the id of the user it was minted for
  (`openlakeforge.io/key-owner`). A Secret from before that, with no annotation, is kept if the user holds its key;
  one minted for another user is replaced.

## Where this comes from

| Fact | Source |
| --- | --- |
| Identity names and grants | `infra/terraform/modules/storage/identities/main.tf`, read by the SeaweedFS, Scaleway and OVHcloud store modules |
| Secret names, buckets and prefixes | `infra/terraform/environments/local/main.tf` |
| Mode, and the Secret-reference fields | [Provider contracts](../architecture/provider-contracts.md), `stages.<name>.storage` |
