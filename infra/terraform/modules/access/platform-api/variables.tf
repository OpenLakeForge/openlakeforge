variable "namespace" {
  description = "Kubernetes namespace where the platform API is deployed."
  type        = string
}

variable "release_name" {
  description = "Name of the platform API Deployment, Service and ConfigMap."
  type        = string
  default     = "platform-api"
}

# No default: olf passes the catalog pin (components.images.platform_api), PLATFORM_API_IMAGE,
# or a BUILD_PLATFORM_API_IMAGE build it loaded into kind (images/platform-api/README.md).
variable "image" {
  description = "platform-api image reference: the catalog pin, PLATFORM_API_IMAGE, or a local build olf loaded into kind."
  type        = string
}

variable "image_pull_policy" {
  description = "Pull policy for the image; Never for an image olf loaded into kind."
  type        = string
  default     = "IfNotPresent"
}

variable "issuer_url" {
  description = "identity.oidc issuer_url: the issuer whose tokens the API validates. Null exactly when anonymous_role is set."
  type        = string
  default     = null
}

variable "anonymous_role" {
  description = "Authentication off (ADR 0021, decision 8): the canonical role a caller with no token is served as, on a deployment with no issuer. Set only on a local *.localhost profile without spec.identity; the API refuses to start otherwise."
  type        = string
  default     = null

  validation {
    condition     = (var.anonymous_role == null) != (var.issuer_url == null)
    error_message = "set exactly one of issuer_url and anonymous_role: authentication is on with an issuer, off without one."
  }
}

variable "internal_issuer_url" {
  description = "identity.oidc internal_url: the in-cluster base URL of a deployed issuer. When set, the API reads the issuer's keys from <internal_issuer_url>/keys instead of discovering them at issuer_url; `iss` is still compared with issuer_url."
  type        = string
  default     = null
}

variable "audiences" {
  description = "Client ids whose tokens the API accepts (ADR 0021, decision 3). At least one, and none with anonymous_role."
  type        = list(string)
  default     = []

  validation {
    condition     = var.anonymous_role != null ? length(var.audiences) == 0 : length(var.audiences) > 0 && alltrue([for audience in var.audiences : audience != ""])
    error_message = "audiences must list at least one non-empty client id; an empty list would accept any audience. With anonymous_role, list none."
  }
}

variable "public_origin" {
  description = "scheme://host of the portal route the API is served from, the only Origin a write may carry (ADR 0021, request rules). Null refuses every write that carries an Origin."
  type        = string
  default     = null
}

variable "person_query" {
  description = "Whether per-person queries are on: true only where Dex-backed identity runs (ADR 0019)."
  type        = bool
  default     = false
}

variable "query_endpoints" {
  description = "Each stage's Trino statement URL and catalog (lakehouse_<stage>), which the API runs a person's queries against (ADR 0019). Rendered into settings.json only with person_query, and an in-cluster URL, never a hostname a browser could use."
  type = map(object({
    statement_url = string
    catalog       = string
  }))
  default = {}
}

variable "query_engine" {
  description = "The engine behind a person's SQL: trino or duckdb (ADR 0026). Rendered into settings.json only with person_query."
  type        = string
  default     = "trino"

  validation {
    condition     = contains(["trino", "duckdb"], var.query_engine)
    error_message = "query_engine must be trino or duckdb."
  }
}

variable "query_gateways" {
  description = "With query_engine duckdb, each stage's query gateway URL, Polaris Iceberg REST base (catalog_url) and warehouse (catalog), and the Secret in this namespace holding the gateway's key under `key`. The key is mounted as an environment variable, never rendered into settings.json."
  type = map(object({
    url             = string
    catalog_url     = string
    catalog         = string
    key_secret_name = string
  }))
  default = {}
}

variable "role_claim" {
  description = "identity.oidc role_claim: the token claim holding the role values. Null without an issuer."
  type        = string
  default     = null
}

variable "role_mapping" {
  description = "identity.oidc role_mapping: canonical role to the claim values that carry it. Empty without an issuer."
  type        = map(list(string))
  default     = {}
}

variable "precedence" {
  description = "Canonical roles, highest first (release/identity-roles.yaml)."
  type        = list(string)
}

variable "stages" {
  description = "Enabled stage names, the only stages a stage-scoped operation answers for."
  type        = list(string)
}

variable "ca_configmap_name" {
  description = "ConfigMap in `namespace` whose ca.crt signs Trino's in-cluster certificate (modules/access/in-cluster-resolution); the API verifies its person queries against it. Null when Trino serves no TLS."
  type        = string
  default     = null
}

variable "dagster_graphql_urls" {
  description = "Each enabled stage's Dagster webserver GraphQL URL, keyed by stage. The API refuses to start on a key outside `stages`."
  type        = map(string)
  default     = {}
}

variable "trino_urls" {
  description = "Each enabled stage's Trino coordinator base URL, keyed by stage (not the statement URL): the service probe asks it for /v1/info. The API refuses to start on a key outside `stages`."
  type        = map(string)
  default     = {}
}

variable "openmetadata_url" {
  description = "OpenMetadata's in-cluster base URL, which the API forwards each caller's token to. Null when governance is not deployed."
  type        = string
  default     = null
}

variable "log_archives" {
  description = "Each enabled stage's log archive: the base URI its archiver writes under and the namespace it archives. The API refuses to start on a stage outside `stages`."
  type = map(object({
    base_uri  = string
    namespace = string
  }))
  default = {}
}

variable "log_archive_retention_days" {
  description = "How many days the log archive keeps a line: the provider contract's logs.archive.retention_days when its retention_supported is true, else null. The monitoring capabilities state it per stage with an archive; null states none."
  type        = number
  default     = null

  validation {
    condition     = var.log_archive_retention_days == null || try(var.log_archive_retention_days >= 1 && floor(var.log_archive_retention_days) == var.log_archive_retention_days, false)
    error_message = "log_archive_retention_days is a whole number of days, at least 1, or null."
  }
}

variable "s3_endpoint_url" {
  description = "The object store the log archives are read from; null for AWS S3."
  type        = string
  default     = null
}

variable "s3_region" {
  description = "Region the S3 client signs for."
  type        = string
  default     = "us-east-1"
}

variable "platform_log_archive" {
  description = "The shared platform namespace's log archive, read by platform-admin only: the base URI the log collector writes under and that namespace. Null leaves the platform logs route unconfigured."
  type = object({
    base_uri  = string
    namespace = string
  })
  default = null
}

variable "log_reader_secret_name" {
  description = "Secret in `namespace` holding the read-only object-store key (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY) for the log prefixes. Null leaves the logs route without a key."
  type        = string
  default     = null
}

variable "quality_manifests" {
  description = "Each stage's activation prefix, s3://<ops bucket>/activations/<stage>/, whose run-artifacts/quality/ holds its quality manifests. A stage without both an entry here and a key in quality_reader_secret_names reports the quality integration as not provided. The API refuses to start on a stage outside `stages`."
  type        = map(string)
  default     = {}
}

variable "quality_reader_secret_names" {
  description = "Each stage's Secret in `namespace` holding its read-only key (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY) for the stage's quality prefix, keyed by stage."
  type        = map(string)
  default     = {}
}

variable "alerts_state_base_uri" {
  description = "The alert evaluator's base, s3://<ops bucket>/<alerts prefix>, whose state/v1/state.json the alert incidents route reads (ADR 0023, decision 3). Null, or without alert_state_reader_secret_name, the route answers not_provided."
  type        = string
  default     = null

  validation {
    condition     = var.alerts_state_base_uri == null || (startswith(coalesce(var.alerts_state_base_uri, "x"), "s3://") && endswith(coalesce(var.alerts_state_base_uri, "x"), "/"))
    error_message = "alerts_state_base_uri is s3://<bucket>/<prefix>/, ending in /."
  }
}

variable "runbook_base_url" {
  description = "The alert runbook page the run quality answer and each alert incident link to with #<condition>, the evaluator's own runbook_base_url. Null: the answers name no runbook."
  type        = string
  default     = null

  validation {
    condition     = var.runbook_base_url == null || can(regex("^https://[^/#\\s]+[^#\\s]*$", coalesce(var.runbook_base_url, "x")))
    error_message = "runbook_base_url is an https URL without a fragment: the link appends #<condition>."
  }
}

variable "alert_state_reader_secret_name" {
  description = "Secret in `namespace` holding the read-only key (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY) for the alert evaluator's state prefix. Null leaves the alert incidents route without a key."
  type        = string
  default     = null
}

variable "openmetadata_databases" {
  description = "Each stage's catalog database as OpenMetadata names it, <catalog service>.lakehouse_<stage>, from which the API builds the FQNs of the stage's tables to read their published constraints and descriptions. A stage left out has no table lookup. The API refuses to start on a stage outside `stages`."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for stage, database in var.openmetadata_databases : endswith(database, ".lakehouse_${stage}") && length(split(".", database)) == 2])
    error_message = "A stage's database is <catalog service>.lakehouse_<stage>, so the API cannot name another stage's tables."
  }
}

variable "quality_sync_summaries" {
  description = "Each governed stage's quality reconciler summary, s3://<ops bucket>/activations/<stage>/quality-sync/summary.json (ADR 0007), which the publication health signal reads with the files key (files_secret_name). A stage left out has no publisher: its signal is disabled and the quality-sync integration not provided. The API refuses to start on a stage outside `stages`."
  type        = map(string)
  default     = {}
}

variable "audit_base_uri" {
  description = "Where the API stores audit records, s3://<bucket>/<prefix>/ (ADR 0021, decision 3). Null leaves every operation that changes state answering 503."
  type        = string
  default     = null
}

variable "audit_writer_secret_name" {
  description = "Secret in `namespace` holding the write-only object-store key (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY) for the audit prefix. Null leaves the API without an audit key."
  type        = string
  default     = null
}

variable "file_buckets" {
  description = "Each enabled stage's layer buckets the files explorer may browse (ADR 0021). The API refuses to start on a stage outside `stages`; a stage without an entry has no files routes."
  type        = map(list(string))
  default     = {}
}

variable "ops_bucket" {
  description = "The ops bucket the files explorer lists for platform-admin only. Null leaves it out."
  type        = string
  default     = null
}

variable "files_max_upload_bytes" {
  description = "The largest object the files explorer accepts in one upload; a bigger body answers 413."
  type        = number
  default     = 1073741824

  validation {
    condition     = var.files_max_upload_bytes > 0 && floor(var.files_max_upload_bytes) == var.files_max_upload_bytes
    error_message = "files_max_upload_bytes is a positive whole number of bytes."
  }
}

variable "object_store" {
  description = "Which object store holds the buckets, reported by the file capabilities for the portal to name: seaweedfs, s3_compatible (a customer's own store), scaleway, ovhcloud or aws. Null names none."
  type        = string
  default     = null

  validation {
    condition     = var.object_store == null || contains(["seaweedfs", "s3_compatible", "scaleway", "ovhcloud", "aws"], coalesce(var.object_store, "x"))
    error_message = "object_store is seaweedfs, s3_compatible, scaleway, ovhcloud, aws or null."
  }
}

variable "files_secret_name" {
  description = "Secret in `namespace` holding the files explorer's object-store key (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY) for the layer buckets and the ops bucket. Null leaves the API without a files key."
  type        = string
  default     = null
}

variable "superset_service_users" {
  description = "Each stage with Superset whose platform API service user this module mints a password for: stage name to its namespace (ADR 0021, decision 3). Empty mints none."
  type        = map(string)
  default     = {}
}

variable "bootstrap_job_image" {
  description = "Image of the Jobs that mint the Superset service users' passwords and the query signing key (release/component-catalog.yaml, k8s_bootstrap). Needed with superset_service_users or person_query."
  type        = string
  default     = null
}

variable "superset_urls" {
  description = "Each stage's Superset base URL, reached in-cluster (F35). The API refuses to start on a stage outside `stages`; a stage without one has no report routes."
  type        = map(string)
  default     = {}
}

variable "probe_namespaces" {
  description = "Stage name to the namespace whose pods, Deployments and StatefulSets the API may list for its service probes (ADR 0021, decision 7). Empty by default: the pod then mounts no ServiceAccount token. Refused by a precondition on the Role: the API's own namespace and kube-system. Never a cluster-wide scope."
  type        = map(string)
  default     = {}
}

variable "log_collector_probe_url" {
  description = "Base URL of the log collector's spool probes, the headless Service with one address per collector pod (ADR 0022, decision 2), reached over F42. Null leaves the spool signals disabled."
  type        = string
  default     = null
}

variable "log_collector_daemon_set" {
  description = "The log collector's DaemonSet as <namespace>/<name>. The API gets `get` on that one object, to tell an idle stage from a missing collector pod. Null grants nothing."
  type        = string
  default     = null
}

variable "polaris_health_url" {
  description = "Base URL of Polaris's management port; the service probe reads /q/health/ready from it without a credential, over F43. Null leaves the Polaris signal disabled."
  type        = string
  default     = null
}

variable "metrics" {
  description = "The metrics read path (ADR 0024, decision 4): the profile's resolved metrics.enabled, and the provider contract's metrics query_url (the prometheus-http-v1 base URL, read over F45) and retention_days. Disabled renders the metrics routes and integration as disabled; enabled with a null query_url as not_provided."
  type = object({
    enabled        = bool
    query_url      = optional(string)
    retention_days = optional(number, 7)
  })
  default = { enabled = false }

  validation {
    condition     = var.metrics.query_url == null || var.metrics.enabled
    error_message = "metrics.query_url needs metrics.enabled: a disabled profile has no backend to read."
  }
}

variable "service_callers" {
  description = "Service principal name to the one ServiceAccount that may authenticate as it with a projected token, checked by a TokenReview (ADR 0021, decision 3). Today only alert-evaluator, the alerts module's ServiceAccount. Empty by default: no token but an issuer's is accepted and no ClusterRole is created."
  type        = map(object({ namespace = string, service_account = string }))
  default     = {}

  validation {
    condition     = alltrue([for name in keys(var.service_callers) : contains(["alert-evaluator"], name)])
    error_message = "service_callers names only principals the API's permission matrix knows (SERVICE_CALLERS in permissions.py)."
  }
}

variable "service_audience" {
  description = "The audience a service caller's projected token must carry; the alerts module projects its token for this value."
  type        = string
  default     = "openlakeforge-platform-api"
}
