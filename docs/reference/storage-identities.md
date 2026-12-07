# Storage identities

Every S3 identity OpenLakeForge uses on an object store: its Secret and the
buckets and prefixes it needs. SeaweedFS mints these identities in the cluster
today; a store without that gateway (Scaleway, OVHcloud, a customer-run store)
needs the same set, created by the cloud foundation's Terraform or supplied by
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
The mode changes only Trino
([ADR 0019](../adr/0019-data-plane-authorization-deferral.md) D4). With STS,
Trino holds no storage key and reads with credentials Polaris vends per table.
Without STS, Trino also uses the stage identity, so its storage-level fence is
per stage instead of per table. The mode follows the provider contract: the
generic S3-compatible adapter (`storage.s3_compatible.generic`) without an
`sts_endpoint` is keyed; every other Polaris stage needs one.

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

Nothing here is created by OpenLakeForge on such a store: the operator, or the
cloud foundation's Terraform, creates one key per row above that applies to the
deployment and stores it in that row's Secret, under the key names above. The platform
identity is the broadest: on a store whose IAM cannot express it, Polaris holds
a key with access to every stage's buckets, in keyed mode as with STS.

## What a store module outputs

The local root reads its store module only through `local.object_store`
(`infra/terraform/environments/local/contracts.tf`), an object that keeps the
module's output names. Any store module, SeaweedFS today and a cloud store
later, must output the same interface, so the services' wiring does not change:

| Output | Holds |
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

Each Secret name is that row's Secret in the table above. A name or map entry
for an identity the deployment does not need is `null` or absent, as the
SeaweedFS module does today. How the keys are created stays with the store
module: SeaweedFS mints them in the cluster, never in Terraform state
([ADR 0014](../adr/0014-identity-and-authorization.md)).

## OVHcloud Object Storage

`infra/terraform/modules/storage/ovhcloud-object-storage` provides every row above on OVHcloud, in keyed mode (no
STS). It is not yet wired into a root. Terraform holds no key and no bucket: a Job in the cluster makes both, and
never deletes anything.

- **How a key is made.** Each row is one Public Cloud user with the `objectstore_operator` role, found again by its
  exact description `openlakeforge:<deployment>:<identity>`, so a rerun creates no second user. The Job waits for
  the user to be `ok`, imports its S3 policy (Read is `s3:GetObject`; Write is `s3:PutObject`, `s3:DeleteObject` and
  the multipart actions; List is `s3:ListBucket` on the bucket), and only then creates one S3 credential and writes
  it to the row's Secret. A user with the role and no policy reaches every bucket of the project, so a failed
  policy import fails the Job before that identity gets a new key or Secret (an existing one is left as it is). The policies are imported on every run, so they follow the inputs.
  A List grant on a prefix becomes `s3:ListBucket` on the bucket with a `StringLike` condition on `s3:prefix`, so a
  key lists only its own prefixes; whether OVHcloud enforces that condition key is to be checked on a live project.
- **The operator's Secret.** The Job signs in to the OVHcloud API with an IAM service account's OAuth2 client
  credentials, held in a Secret in the platform namespace under `OVH_CLIENT_ID` and `OVH_CLIENT_SECRET`. The
  account needs these actions on the project: `publicCloudProject:apiovh:user/get`, `user/create`,
  `user/policy/create`, `user/s3Credentials/create` and `user/s3Credentials/get`.
- **Buckets.** Created with the platform identity's key, when `head-bucket` finds none.
- **Rotation.** Delete a row's Secret in every namespace that holds a copy, then rerun the Job: it mints a new
  credential for the same user. A copy left in one namespace is copied back to the others instead, so the old key
  stays in use (the platform identity's Secret has a copy in each workload namespace). A pod reads the key when it
  starts, so restart the workloads that use the Secret before revoking the old credential, which stays valid until
  it is deleted with `DELETE /cloud/project/{serviceName}/user/{userId}/s3Credentials/{access}`.

## Where this comes from

| Fact | Source |
| --- | --- |
| Identity names and grants | `infra/terraform/modules/storage/seaweedfs/credentials.tf` |
| Secret names, buckets and prefixes | `infra/terraform/environments/local/main.tf` |
| Mode, and the Secret-reference fields | [Provider contracts](../architecture/provider-contracts.md), `stages.<name>.storage` |
