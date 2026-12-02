# Identity credential inventory

The inventory #181 requires before any identity implementation produces a new
credential. It records what exists on the local stack today, what v0.5-alpha
adds, and the rule for where new credentials come from. Kubernetes Secrets
stay the storage mechanism; Vault, External Secrets Operator and managed
backends are deferred. Scope is local: no AWS account or remote state is
needed, and cloud rows stay contract-shaped only (ADR 0014).

Status words: **exists** means the row is implemented in the tree; **planned**
is a decision for a later change, not code.

## Generate outside Terraform

Marking a Terraform value sensitive hides it from output; it does not keep it
out of state. The Dex module therefore has no `random_password` and no
Terraform-managed Secret: an idempotent in-cluster bootstrap Job
(`dex-credentials-<revision>`, `modules/identity/dex/credentials.tf`)
creates each identity Secret **only if it is missing**. Terraform handles
references (`secret_ref{name,key}`, `secretKeyRef`) and never creates, reads or
hashes the value. `olf check contracts` fails if an identity module declares a
`random_*` resource, a Secret resource or a Secret data source, or has a
sensitive or unwrapped output.

The in-cluster PostgreSQL module follows the same rule (#400): the Job
`postgresql-credentials-<hash>` creates the admin, Polaris and per-database
Secrets if missing, and copies each database password into the namespaces that
run its consumers. Rotating a database password is not automated: PostgreSQL
applies a new value only when its bootstrap Job re-runs. The admin password is
set once, when the data volume is first initialised, so deleting
`postgresql-admin-creds` on a live volume locks the platform out of PostgreSQL.
Back that Secret up with the data volume. `olf check contracts` applies the
no-`random_*`, no-Secret rule to this module too.

Clusters deployed before this change hold Secrets Terraform generated.
`removed { lifecycle { destroy = false } }` blocks make state forget them
without deleting them, and the Job keeps an existing Secret, so the upgrade
rotates nothing. Their old values remain in earlier state files until those
are discarded.

| Rule | Behaviour |
| --- | --- |
| Reuse | An existing Secret with the expected key is kept. Redeploy is not rotation. |
| Commit point | `kubectl create secret` is the only write, one API call per Secret, and fails if the Secret exists, so a Job never overwrites a value a consumer may already hold and no partial Secret exists. |
| Direction | The Secret is the source of truth; Dex reads the client secrets through `secretEnv` at start. Nothing is read back out of Dex. |
| Rotation | Explicit: `olf infra secrets rotate dex-client-perimeter` deletes the Secret, replaces the bootstrap Job, and restarts Dex and the consumers; `superset` and `openmetadata` stay manual ([runbook](../../guides/identity/rotate-secrets.md)). |
| Job RBAC | `create` on Secrets in its own namespace (cannot be limited by `resourceNames`; #46 inventories this exception as E1 in [ADR 0017](../../adr/0017-local-network-policy-and-rbac.md)); `get` only on the three consumer client Secrets it owns. |

### Missing-secret recovery

| Situation | Behaviour |
| --- | --- |
| A client Secret is deleted | When the bootstrap Job is next replaced it regenerates it. This is a rotation of that client: Dex and the consumers restart, and the Job logs that it created the Secret. |
| A Secret exists but lacks the expected key | Fail with the Secret and key named; never patch a foreign Secret. |
| Operator-provided Secret (the GitHub OAuth App, `issuer: external` clients) is missing | Fail before deploying a consumer, naming the Secret and key the profile references. The bootstrap never generates these. The GitHub OAuth App Secret is enforced today by `olf infra deploy` before the platform apply (an interactive run creates the GitHub App inline instead, #428); the external-client Secrets are not yet. |

### Interrupted bootstrap

| Interrupted at | Result on re-run |
| --- | --- |
| Before a value is stored | Nothing persisted, no consumer saw it; regenerated. |
| After some Secrets are created | Created ones are reused, the rest created. |
| After the Secrets, before Dex restarted | Dex still holds the old values. Consumers that started on the new ones fail token requests until Dex restarts, then recover on retry. |
| During a rotation (Secret deleted, new one created, consumers not restarted) | Same as above; a completed sign-in, as the rotation runbook says, is the completion check. |

Precedent already in the tree: `olf`'s Polaris bootstrap creates the per-stage
principal Secrets and handles "principal exists, Secret missing" by rotating
the principal for a stage-namespace Secret, which a re-enabled stage loses, and
by stopping for a shared-namespace one, whose client may still be in use;
`olf`'s OpenMetadata bootstrap, run by `olf infra deploy` after the platform
apply, writes the ingestion-bot Secret. Neither puts the value in
Terraform state.

## Identity credentials

| Credential | Purpose | Generator | Secret reference | Consumer | Rotation / recovery (owner: platform operator) | Terraform observes value |
| --- | --- | --- | --- | --- | --- | --- |
| OIDC client `perimeter`, `superset`, `openmetadata` (exists); `olf-cli` is a public client with no credential and no row | Client authentication to the token endpoint | Bootstrap Job, 32 random alphanumeric characters | `dex-client-<consumer>`, key `client-secret`; with `issuer: external`, operator-provided `oidc-client-<consumer>` | Dex; oauth2-proxy, Superset and OpenMetadata | [Rotate secrets](../../guides/identity/rotate-secrets.md) | No |
| Perimeter cookie secret (exists) | Signs and encrypts oauth2-proxy session cookies | In-cluster Job `oauth2-proxy-cookie-<hash>`, 32 random characters, create-if-missing | `oauth2-proxy-cookie`, key `cookie-secret` | oauth2-proxy | Delete the Secret, replace the Job, restart the proxies; signs out every user once | No |
| GitHub OAuth App (exists) | Dex's GitHub connector authenticates to GitHub | Operator, issued by GitHub | `spec.identity.github.oauth_app_secret_ref`: name, `client_id_key` (default `client-id`), `client_secret_key` (default `client-secret`); a Secret in `olf-system` the operator creates ([how](../../guides/identity/connect-github.md)) | Dex, through `secretKeyRef` | Rotated in GitHub, then the Secret, then a Dex restart | No |

No row serves two classes (#178): the OIDC clients and the perimeter secret are
class 1 plumbing, and the workload credentials below are class 2 and are never members
of a canonical role.

## Existing workload and datastore credentials (residual debt)

Scope rule from #181: credentials not touched by local identity work are listed
here, not migrated. All are in the debt register
([`technical-debt.md`](../../technical-debt.md)).

| Credential | Generator | Secret reference | Terraform observes value |
| --- | --- | --- | --- |
| PostgreSQL admin, per-service database users (including `dex`) and the Polaris database user (#400) | In-cluster Job `postgresql-credentials-<hash>` (`modules/storage/postgresql/credentials.tf`), create-if-missing, 32 random alphanumeric characters | `postgresql-*-creds` Secrets, one copy per consuming namespace | No |
| AWS RDS master password (#400) | RDS itself: `manage_master_user_password` creates and rotates it in Secrets Manager. State holds the secret ARN only | The bootstrap Job reads it at every run through EKS Pod Identity (a role limited to `secretsmanager:GetSecretValue` on that ARN) and hands it to `psql` in memory; no Kubernetes Secret keeps it | No |
| AWS RDS per-database passwords (#400) | Init container of the Job `<prefix>-rds-bootstrap-<hash>` (`modules/storage/rds-postgresql/templates/credentials.sh.tftpl`), create-if-missing, 32 random alphanumeric characters | `credentials_secret_name` Secrets (key `postgresql-password`), one copy per consuming namespace | No |
| SeaweedFS S3 admin, per-stage, log-reader and audit-writer keys (#400) | In-cluster Job `seaweedfs-credentials-<hash>` (`modules/storage/seaweedfs/credentials.tf`), create-if-missing: `olf` plus 16 hex characters as the access key, 40 random alphanumeric characters as the secret. The same Job builds the gateway's `seaweedfs-s3-auth` config with `jq` from those Secrets and the identity data Terraform passes (names, Secret references, bucket grants), and annotates the S3 Deployment with a hash of it so a stage change rolls the gateway. It also writes the gateway's IAM file with the STS role Polaris assumes (ADR 0019) and an STS signing key, 32 random bytes, kept from the existing file | `seaweedfs-s3-creds` (platform), `seaweedfs-<stage>-s3-creds` (stage namespace) and, when the platform API is deployed, `platform-api-log-reader-s3-creds` (`olf-system`; identity `openlakeforge-platform-api-logs`, `Read` and `List` on each stage's `activations/<stage>/logs/k8s/` and `activations/<stage>/logs/v2/` only, which the platform API's archived-logs route reads with) and `platform-api-audit-writer-s3-creds` (`olf-system`; identity `openlakeforge-platform-api-audit`, `Write` on `audit/platform-api/` only, with which the platform API stores its audit records; the pod maps it to `OPENLAKEFORGE_AUDIT_ACCESS_KEY_ID` and `OPENLAKEFORGE_AUDIT_SECRET_ACCESS_KEY` so it never stands in for the log reader's key) and `platform-api-quality-reader-<stage>-s3-creds` (`olf-system`, one per enabled stage; identity `openlakeforge-platform-api-quality-<stage>`, `Read` and `List` on that stage's `activations/<stage>/run-artifacts/quality/` only, with which the platform API builds quality summaries; the pod maps it to `OPENLAKEFORGE_QUALITY_ACCESS_KEY_ID_<STAGE>` and `OPENLAKEFORGE_QUALITY_SECRET_ACCESS_KEY_<STAGE>`) and `platform-api-files-s3-creds` (`olf-system`; identity `openlakeforge-platform-api-files`, `Read`, `Write` and `List` on each enabled stage's layer buckets and the ops bucket, which the platform API's files explorer uses; the pod maps it to `OPENLAKEFORGE_FILES_ACCESS_KEY_ID` and `OPENLAKEFORGE_FILES_SECRET_ACCESS_KEY`) and, with alert receivers, `platform-api-alert-state-s3-creds` (`olf-system`; identity `openlakeforge-platform-api-alerts`, `Read` and `List` on `alerts/state/` of the ops bucket only, with which the platform API's alert incidents route reads the evaluator's state; the pod maps it to `OPENLAKEFORGE_ALERTS_ACCESS_KEY_ID` and `OPENLAKEFORGE_ALERTS_SECRET_ACCESS_KEY`), keys `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`; the gateway reads `seaweedfs-s3-auth` (`seaweedfs_s3_config`, `seaweedfs_iam_config`) | No |
| Polaris root client (#400) | Polaris module Job `polaris-token-key-<hash>`, in-cluster, create-if-absent, 32 random alphanumeric characters | `polaris-bootstrap-credentials` | No |
| Superset `SECRET_KEY`, admin password (#400) and Redis password (#1529) | In-cluster Job `superset-credentials-<hash>` in each stage namespace (`modules/analytics/superset/credentials.tf`), create-if-missing, adding a missing key to an existing Secret; reuses the key in the chart Secret `superset-env` when an earlier release made it | `superset-credentials` (`secret-key`, `admin-password`, `redis-password`), read by the Superset pods and Redis through `secretKeyRef` | No |
| Superset service user of the platform API, one per stage with Superset (ADR 0021, decision 3) | In-cluster Job `platform-api-superset-users-<hash>` in `olf-system` (`modules/access/platform-api/superset_users.tf`), create-if-missing, 32 random alphanumeric characters. It copies each password into the stage's namespace and overwrites a copy that differs. Superset's init script creates the user `olf-platform-api` with role `olf_platform_api` from it | `platform-api-superset-<stage>` (`olf-system`, the source, for the platform API) and `platform-api-superset` (each stage namespace, read by Superset through `secretKeyRef`), keys `username`, `password` | No |
| OpenMetadata admin password (#400) | `olf`'s OpenMetadata bootstrap (`tools/olf/olf/infra/openmetadata/_bootstrap.py`), run by `olf infra deploy` after the platform apply, creates the Secret if missing, 24 random alphanumeric characters plus `Aa1!` to meet OpenMetadata's password policy, then changes the built-in `admin` password through `PUT /api/v1/users/changePassword`. Whenever basic login is on, the bootstrap and `olf infra openmetadata deploy-metadata` without `spec.identity` check that the Secret's password logs in and, if not, set it with the administrator's token, the automation bot's on a stack first deployed with identity (#1281) | `openmetadata-admin` (`admin-password`) in the OpenMetadata namespace; `olf` reads it unless `OPENMETADATA_ADMIN_PASSWORD` is set | No |
| Polaris token-signing key | Polaris module Job, in-cluster, create-if-absent | `<release>-token-broker` (`symmetric.key`) | No |
| OpenMetadata Fernet key (encrypts the credentials OpenMetadata stores, such as a stage's Superset service connection password) | OpenMetadata module Job, in-cluster, create-if-absent | `<release>-fernet-key` (`fernet-key`) | No |
| Polaris per-stage principals (processing, OpenMetadata, deployer) | Polaris, written by its bootstrap Job | `trino_credentials_secret_name` and siblings in the catalog contract | No |
| OpenMetadata ingestion-bot JWT | OpenMetadata, written by `olf`'s bootstrap after the platform apply | `openmetadata-ingestion-bot`, copied by `olf` to governed stage namespaces and deleted from the others (`tools/olf/olf/infra/openmetadata/_replication.py`); with no governed stage, deleted from the OpenMetadata namespace too | No |

`olf`'s bootstrap keeps a stored ingestion-bot token that OpenMetadata still
accepts, because running Dagster pods read their copy at start; it mints a new
one only when the Secret is missing or the token no longer verifies. A redeploy
is therefore not a rotation. A copy in a stage namespace is replaced only when
it differs from the source.

With governance off for every stage the bootstrap does not run, and the apply
has removed OpenMetadata. `olf infra deploy` then deletes, by exact name, the
ingestion-bot Secret and its stage copies and every
`openmetadata-quality-writer-<stage>` Secret
(`retire_governance` in `tools/olf/olf/infra/openmetadata/_platform.py`). If
the OpenMetadata Service still exists, it also tries to delete the
`olf-quality-writer-<stage>` bots; when OpenMetadata does not answer, it warns
and the deploy goes on. A bot that OpenMetadata comes back with has no Secret,
so the next governed bootstrap mints it a new token, which replaces the old
one, or deletes it. The admin-password and automation-bot Secrets are not
touched.

## Exposure scan

`olf infra e2e run --env local` runs `identity credential exposure`
(`tools/olf/olf/infra/e2e/_secret_exposure.py`) after every other assertion except the
workload secret rotation drill, which comes last so the scan checks the
credentials that were live for the whole run. It reads the **current** values of
the identity Secrets from the cluster and looks for those exact strings: the
three OIDC client secrets (names from the identity contract), the perimeter
cookie secret (`oauth2-proxy-cookie`) and the credentials generated in-cluster
since #400: the PostgreSQL admin, Polaris and per-database passwords, the
Polaris root client secret, the OpenMetadata admin password and each stage's
Superset `SECRET_KEY` and admin password. It
also looks for each value base64-encoded (the form Kubernetes stores Secret data
in) and JSON-escaped (the form in `-o json` and Terraform state). A failure names
the surface and the Secret (`name/key`), never the value.

With an external issuer (`identity.external_oidc`) the operator-provided client
Secrets are scanned when present. When an earlier
assertion fails, the scan still runs (best effort) and only logs its result, so
the run reports the original failure.

| Surface | What is read |
| --- | --- |
| Terraform state | The platform root's and the foundation's state files (source checkout: `terraform.tfstate` in each root; installed: under `OPENLAKEFORGE_TERRAFORM_STATE_ROOT`). |
| ConfigMaps | `kubectl get configmap -o json` in the platform namespace and every stage namespace in the provider contract, not only the stage the run selected. |
| Diagnostics | The bundle `olf infra diagnostics collect` writes for each of those namespaces. |
| Logs | `kubectl logs --all-containers --tail=2000` of every pod in those namespaces, which includes completed Job pods. |

The drill `credential preservation across a redeploy` (`--checks all`,
`tools/olf/olf/infra/e2e/_credential_preservation.py`) reads the same migrated values,
deletes the Jobs that create them (by name: `postgresql-credentials-*`,
`superset-credentials-*`, `polaris-token-key-*` and `seaweedfs-credentials-*`),
runs a platform `terraform apply` and then `olf`'s OpenMetadata bootstrap, which
creates the OpenMetadata admin password, as `olf infra deploy` does, fails if a
deleted Job was not recreated (a new uid), and fails by name if any value
changed or disappeared. It is skipped on a stack that builds its Superset
image locally (arm64 or `BUILD_SUPERSET_IMAGE`), because an apply outside
`olf infra deploy` would put the pinned amd64 image back. It runs after the scan and before the rotation
drill.

A surface that cannot be read (no state file yet, a failed `kubectl`) is
logged as skipped, not passed. A value shorter than 16 characters is not
scanned for, because it would match ordinary text; the generated secrets are 32
characters, so this only affects a short operator-chosen secret, which is then
logged as not scanned.

Not covered:

- Helm release Secrets (`sh.helm.release.v1.*`) hold the rendered values
  compressed, and are not decoded. Rendered values reach the scan only through
  ConfigMaps and logs.
- CI logs and uploaded CI artifacts: the scan sees the cluster's logs, not the
  workflow's own output.
- Pod logs older than the tail, logs of pods that were replaced before the
  scan, logs of a container's previous instance after a restart (`kubectl logs
  --previous` is not collected), and any surface outside the platform and stage
  namespaces.
- A failure before the assertions start (the pod readiness check) does not run
  the scan.
- Operator-chosen secrets (external-issuer client secrets) containing `<`, `>` or `&` are not matched in Kubernetes JSON output, which Go encodes as `\u003c`, `\u003e`, `\u0026`; generated secrets are alphanumeric and unaffected.
- Old Terraform state files left from before the bootstrap Job (see "Generate
  outside Terraform"): only the current state is read.
- Only the current values are searched, so a rotated-out value that leaked
  earlier is not found.
- The local e2e exercises the scan's wiring (`kubectl`, `olf infra diagnostics
  collect`, state paths) on a cluster, and it passes there; the rotation drill
  runs after it, so the credential the drill replaces is not scanned afterwards.

## Not claimed

The bootstrap Job's unit-level guard is the `olf check contracts` rule above.
The drills for the earlier issuer module (upgrade from Terraform-generated
Secrets, the missing-key and missing-admin failures) are not carried over; the
same Job shape now lives in `modules/identity/dex`. Rotation there is
exercised by the local e2e's workload secret rotation drill (`dex-client-perimeter`, exercised in the local
e2e on 2026-10-23, took about 100 s); the `superset` and `openmetadata`
clients and the Polaris token key are not.
