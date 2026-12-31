variable "profile_name" {
  description = "Deployment Profile name resolved by `olf profile resolve`. Identifies this deployment across its stages."
  type        = string
  default     = "openlakeforge"
}

variable "shared_namespace" {
  description = "Kubernetes namespace owning the shared platform services: PostgreSQL, SeaweedFS, Polaris, Trino, and OpenMetadata."
  type        = string
  default     = "olf-system"
}

variable "bucket_names" {
  description = "Object-store bucket names per enabled stage and layer, derived once by the resolver as <metadata.name>-<stage>-<layer> (ADR 0004). Roots take them as given and never rebuild a name."
  type        = map(object({ bronze = string, silver = string, gold = string }))
  default     = {}
}

variable "observability" {
  description = "Deployment Profile spec.observability as resolved by olf: archive retention, search, metrics, Grafana and alert receivers. The root reports it in the provider contract and applies the log archive's retention to the object store (module seaweedfs, object_retention); metrics_enabled deploys Prometheus (ADR 0024) and alert_receivers the alert evaluator (ADR 0023). The default is what a Slim profile resolves to."
  type = object({
    archive_retention_days = optional(number, 30)
    search_enabled         = optional(bool, false)
    metrics_enabled        = optional(bool, false)
    metrics_retention_days = optional(number, 7)
    grafana_enabled        = optional(bool, false)
    alert_receivers = optional(list(object({
      name   = string
      type   = string
      stages = optional(list(string), [])
    })), [])
  })
  default = {}
}

variable "alert_receiver_secrets" {
  description = "Alert receiver name -> the Secret in the shared namespace the evaluator reads its credentials from, rendered by olf from spec.observability.alerts.receivers. A webhook receiver names the Secret and the key holding its URL; a github-discussions receiver names the GitHub App Secret (spec.identity.github.oauth_app_secret_ref; the keys app-id and private-key are fixed) and carries the repository, category and API URL it posts to. Kept out of `observability`, and so out of the provider contract: the reference (never the value) enters state because the evaluator's pod takes the credentials through secretKeyRef. The Secret is created out-of-band and olf fails the deploy when it is missing (ADR 0023, decision 4)."
  type = map(object({
    secret_name = string
    key         = optional(string)
    # github-discussions only.
    repository = optional(string)
    category   = optional(string)
    api_url    = optional(string)
    # Whether the receiver gets platform conditions (spec.observability.alerts.platform_receivers; ADR 0023,
    # decision 11). olf always sets it; the default is the profile's "omitted means every receiver".
    platform = optional(bool, true)
  }))
  default = {}
}

variable "runbook_base_url" {
  description = "The alert runbook page that alert notifications and the platform API's run quality and incident answers link to, anchored with #<condition>. Null uses docs/guides/operations/alerts.md on GitHub at main. Set it, for example in a -var-file, to serve the runbook from your own docs."
  type        = string
  default     = null

  validation {
    condition     = var.runbook_base_url == null || can(regex("^https://[^/#\\s]+[^#\\s]*$", coalesce(var.runbook_base_url, "x")))
    error_message = "runbook_base_url is an https URL without a fragment: the link appends #<condition>."
  }
}

variable "stages" {
  description = "Resolved deployment topology: one entry per stage the resolver knows about, with its enabled flag and capabilities. Disabled stages stay in the map so the root can report what an apply would remove."
  type = map(object({
    enabled    = bool
    analytics  = bool
    governance = bool
  }))
  default = {
    dev = {
      enabled    = true
      analytics  = true
      governance = true
    }
  }
}

variable "query_sizing" {
  description = "Stage -> that stage's Trino capacity (spec.query.size, or its stages.<stage>.query.size), rendered by olf from release/query-sizes.yaml. A stage without an entry deploys the base values file unchanged."
  type = map(object({
    size                    = string
    workers                 = number
    max_concurrent_runs     = number
    schedule_on_coordinator = bool
    max_memory              = string
    max_memory_per_node     = string
    max_stage_count         = number
    coordinator = object({
      heap           = string
      cpu_request    = string
      memory_request = string
      memory_limit   = string
    })
    worker = optional(object({
      heap           = string
      cpu_request    = string
      memory_request = string
      memory_limit   = string
    }))
  }))
  default = {}
}

variable "kubeconfig_path" {
  description = "Optional kubeconfig path. Defaults to the repository-local .tmp/kubeconfigs/local.yaml."
  type        = string
  default     = null
}

variable "helm_repository_cache_path" {
  description = "Optional Helm provider repository cache directory. Defaults to the repository-local .tmp/helm/local/repository-cache; an installed distribution's payload is read-only, so this must be overridden to a writable path under OLF_HOME."
  type        = string
  default     = null
}

variable "helm_repository_config_path" {
  description = "Optional Helm provider repository config file. Defaults to the repository-local .tmp/helm/local/repositories.yaml; an installed distribution's payload is read-only, so this must be overridden to a writable path under OLF_HOME."
  type        = string
  default     = null
}

variable "kube_context" {
  description = "Fallback kubeconfig context for the local foundation cluster when the foundation state is not inspected by wrapper scripts."
  type        = string
  default     = "kind-openlakeforge-local"
}

variable "provider_name" {
  description = "The provider the contract names: 'local' on the kind foundation, 'onprem' on the operator's own cluster."
  type        = string
  default     = "local"
}

variable "foundation_enabled" {
  description = "False when no foundation was applied (provider onprem): the cluster is `kube_context` in the kubeconfig, and no foundation state is read."
  type        = bool
  default     = true
}

variable "foundation_state_path" {
  description = "Local Terraform state path for the local cluster foundation root."
  type        = string
  default     = null
}

variable "ops_bucket_name" {
  description = "S3 bucket used for local operational artifacts: manifests, logs, reports, and run artifacts. `olf` passes <metadata.name>-ops; the default only serves a root applied by hand."
  type        = string
  default     = "openlakeforge-ops"
}

variable "storage_adapter" {
  description = "Storage adapter the provider contract names: seaweedfs, or s3_compatible to conform the generic S3 adapter against the in-cluster SeaweedFS S3 endpoint. SeaweedFS is deployed unless storage_endpoint names the customer's own store."
  type        = string
  default     = "seaweedfs"

  validation {
    condition     = contains(["seaweedfs", "s3_compatible"], var.storage_adapter)
    error_message = "storage_adapter must be seaweedfs or s3_compatible."
  }
}

variable "storage_sts" {
  description = "Whether the storage contract names the store's STS, so Polaris vends table-scoped credentials. false runs keyed mode (ADR 0019 D4): the contract names no STS, as an external store without one does, Polaris vends nothing and every engine reads with its stage's own key. Only with storage_adapter = s3_compatible: the SeaweedFS adapter always names its STS."
  type        = bool
  default     = true

  validation {
    condition     = var.storage_sts || var.storage_adapter == "s3_compatible"
    error_message = "storage_sts = false requires storage_adapter = s3_compatible: only the generic adapter may omit the STS."
  }
}

variable "storage_endpoint" {
  description = "URL of the customer's own S3-compatible store (onprem spec.storage.endpoint). Set, the root deploys no SeaweedFS: every consumer reads this endpoint with the one key olf writes into the Secret external-s3-creds of the shared and each stage namespace. The buckets must already exist, and olf never creates or deletes them. The key is never a variable. Only with storage_adapter = s3_compatible and storage_sts = false."
  type        = string
  default     = null

  validation {
    condition     = var.storage_endpoint == null || can(regex("^https?://[^/@[:space:]]+(/.*)?$", var.storage_endpoint))
    error_message = "storage_endpoint must be an http(s) URL without credentials."
  }

  validation {
    condition     = var.storage_endpoint == null || (var.storage_adapter == "s3_compatible" && !var.storage_sts)
    error_message = "storage_endpoint requires storage_adapter = s3_compatible and storage_sts = false: a customer store runs keyed mode (ADR 0019 D4)."
  }
}

variable "storage_egress_cidrs" {
  description = "Host CIDRs (one /32 or /128 per address) the customer's store at storage_endpoint resolved to when olf deployed, which the NetworkPolicy lets the consumers reach. A NetworkPolicy has no host names, so a change of address needs a redeploy. olf fails the deploy when the host does not resolve; destroy passes none."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.storage_egress_cidrs : can(cidrhost(cidr, 0))])
    error_message = "storage_egress_cidrs must be CIDR blocks."
  }
}

variable "s3_region" {
  description = "S3 region used by local S3-compatible storage clients."
  type        = string
  default     = "us-east-1"
}

variable "project_code_image_repository" {
  description = "Project-code image repository used by the Dagster code server and run pods."
  type        = string
  default     = "ghcr.io/openlakeforge/openlakeforge/project-code"
}

variable "project_code_image_tag" {
  description = "Project-code image tag used by the Dagster code server and run pods."
  type        = string
  default     = "local"
}

variable "project_code_image_pull_policy" {
  description = "Project-code image pull policy used by the Dagster code server and run pods."
  type        = string
  default     = "Never"
}

variable "project_code_image_revision" {
  description = "Local project-code image revision used to force Dagster pod rollouts when the tag is reused."
  type        = string
  default     = "manual"
}

variable "superset_image_repository" {
  description = "Maintainer override of the release-pinned Superset image repository; null deploys the pin in infra/helm/values/local/superset.yaml."
  type        = string
  default     = null
}

variable "superset_image_tag" {
  description = "Maintainer override of the release-pinned Superset image tag; null deploys the pin."
  type        = string
  default     = null
}

variable "superset_image_pull_policy" {
  description = "Maintainer override of the Superset image pull policy; null keeps the chart default."
  type        = string
  default     = null
}

variable "platform_api_image" {
  description = "The platform API image (images/platform-api): the image olf resolves (PLATFORM_API_IMAGE, a release's digest or the one named after the checkout's sources), or a BUILD_PLATFORM_API_IMAGE build olf loaded into kind. null deploys no platform API; it is deployed only with spec.access, validating tokens against the issuer under spec.identity and serving callers anonymously without it (ADR 0021, decision 8)."
  type        = string
  default     = null
}

variable "portal_image" {
  description = "Run this portal image instead of the one the access/portal module pins (release/component-catalog.yaml, portal), to try an unreleased build. A full reference pinned by digest. null keeps the pin."
  type        = string
  default     = null

  validation {
    condition     = var.portal_image == null || can(regex("^[^@[:space:]]+@sha256:[0-9a-f]{64}$", var.portal_image))
    error_message = "portal_image must be a full image reference pinned by digest: <repository>:<tag>@sha256:<64 hex digits>."
  }
}

variable "trino_chart_package_path" {
  description = "Optional local Trino Helm chart package used by local-up to avoid transient GitHub chart download failures."
  type        = string
  default     = null
}

variable "dagster_chart_package_path" {
  description = "Optional local Dagster Helm chart package used by local-up to avoid transient GitHub chart download failures."
  type        = string
  default     = null
}

variable "storage_size" {
  description = "Size of the self-hosted object storage volumes: a row of release/storage-sizes.yaml (spec.storage.size)."
  type        = string
  default     = "small"
}

variable "storage_class_name" {
  description = "An existing StorageClass for every PVC olf creates (spec.storage.storage_class); null uses the cluster default."
  type        = string
  default     = null
}

variable "seaweedfs_chart_package_path" {
  description = "Optional local SeaweedFS Helm chart package used by local-up to avoid transient chart download failures."
  type        = string
  default     = null
}

variable "polaris_chart_package_path" {
  description = "Optional local Polaris Helm chart package used by local-up to avoid transient chart download failures."
  type        = string
  default     = null
}

variable "openmetadata_chart_version" {
  description = "Version of the OpenMetadata chart archive olf passes; null keeps the module's pin."
  type        = string
  default     = null
}

variable "openmetadata_chart_package_path" {
  description = "Optional local OpenMetadata Helm chart package used by local-up to avoid transient chart download failures."
  type        = string
  default     = null
}

variable "openmetadata_deps_chart_package_path" {
  description = "Optional local openmetadata-dependencies Helm chart package used by local-up to avoid transient chart download failures."
  type        = string
  default     = null
}

variable "superset_chart_version" {
  description = "Version of the Superset chart archive olf passes; null keeps the module's pin."
  type        = string
  default     = null
}

variable "superset_chart_package_path" {
  description = "Optional local Superset Helm chart package used by local-up to avoid transient chart download failures."
  type        = string
  default     = null
}

variable "traefik_chart_package_path" {
  description = "Optional local Traefik Helm chart package used by local-up to avoid transient chart download failures."
  type        = string
  default     = null
}

variable "cert_manager_chart_package_path" {
  description = "Optional local cert-manager Helm chart package used by local-up to avoid transient chart download failures."
  type        = string
  default     = null
}

variable "access_base_domain" {
  description = "Deployment Profile spec.access.base_domain (ADR 0013): the domain every route host sits under. null (no spec.access) deploys no ingress, TLS, portal or perimeter."
  type        = string
  default     = null
}

variable "access_addresses" {
  description = "The addresses access_base_domain resolves to on the operator's machine, on a cluster olf did not create. Traefik runs on the node that has one of them; when none does (a load balancer in front), on any worker."
  type        = list(string)
  default     = []
}

variable "access_portal_enabled" {
  description = "Deployment Profile spec.access.portal.enabled: deploy the portal at the base domain. false serves bare signed-out and root pages from a static server instead, and the access-denied page and alert notifications drop their portal link. Ignored without spec.access."
  type        = bool
  default     = true
}

variable "access_tls" {
  description = "Deployment Profile spec.access.tls (ADR 0013). `none` (the local default) serves every route over plain HTTP: no route certificates and no browser-facing CA. `local-ca` terminates TLS at Traefik with the local CA. Trino's own certificate (ADR 0016) needs cert-manager either way."
  type        = string
  default     = "none"

  validation {
    condition     = contains(["local-ca", "none", "external"], var.access_tls)
    error_message = "access_tls must be none, local-ca or external."
  }
}

variable "access_trusted_proxies" {
  description = "CIDRs of the upstream proxy whose X-Forwarded-Proto and X-Forwarded-Host Traefik trusts when access_tls is external: the customer's edge address range. Required then, because the local default depends on the Docker network."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.access_trusted_proxies : can(cidrhost(cidr, 0))])
    error_message = "access_trusted_proxies entries must be CIDR blocks such as 172.16.0.0/12."
  }
}

variable "access_test_edge" {
  description = "Deploy a TLS-terminating proxy in front of Traefik, standing in for the customer's edge, and point in-cluster resolution of the public name at it. End-to-end fixture for access_tls external; never for a real deployment."
  type        = bool
  default     = false
}

check "external_names_its_edge" {
  assert {
    condition     = var.access_tls != "external" || length(var.access_trusted_proxies) > 0
    error_message = "access_tls external needs access_trusted_proxies: without the edge's address range Traefik trusts no forwarded header and every request reads as plain HTTP."
  }
}

variable "identity_issuer" {
  description = "Deployment Profile spec.identity.issuer (ADR 0014): `github` (Dex) deploys an adapter, `external` takes the contract from identity_external. null (no spec.identity) deploys no issuer and no perimeter."
  type        = string
  default     = null

  validation {
    condition     = var.identity_issuer == null || contains(["external", "github"], var.identity_issuer)
    error_message = "spec.identity.issuer must be external or github."
  }

  validation {
    condition     = var.identity_issuer == null || var.access_base_domain != null
    error_message = "spec.identity requires spec.access: sign-in needs the route hostnames."
  }
}

variable "identity_external" {
  description = "Deployment Profile spec.identity issuer_url, role_claim, role_mapping and optional client_ids (issuer-assigned, by consumer) for an existing issuer. Required when identity_issuer is external."
  type = object({
    issuer_url   = string
    role_claim   = string
    role_mapping = map(list(string))
    client_ids   = optional(map(string), {})
  })
  default = null
}

variable "identity_github" {
  description = "Deployment Profile spec.identity.github (ADR 0014): the organisation, canonical role to team slugs, and the OAuth App Secret reference (names only). Required when identity_issuer is github."
  type = object({
    organization = string
    host         = optional(string)
    teams        = map(list(string))
    oauth_app_secret_ref = object({
      name              = string
      client_id_key     = string
      client_secret_key = string
    })
  })
  default = null
}

variable "stage_source_egress_ports" {
  description = "Deployment Profile spec.stages.<stage>.source_egress.ports: stage name to the TCP ports its Dagster run pods may open to any address outside the pod and Service ranges (ADR 0017 F34). A stage absent or with no ports gets no external egress."
  type        = map(list(number))
  default     = {}

  validation {
    condition     = alltrue([for ports in values(var.stage_source_egress_ports) : alltrue([for p in ports : p == floor(p) && p > 0 && p < 65536])])
    error_message = "spec.stages.<stage>.source_egress.ports must be port numbers between 1 and 65535."
  }
}

variable "job_sizing" {
  description = "spec.jobs.size as its row of release/job-sizes.yaml, rendered by olf: the Dagster run time limit and run queue limit (used when a stage deploys no Trino), the run pods' resources and each Floe Job's resources and timeout. Null or `small` keeps the Dagster module's defaults."
  type = object({
    size                = string
    max_concurrent_runs = number
    max_run_seconds     = number
    run_pod = object({
      cpu_request    = string
      memory_request = string
      memory_limit   = string
    })
    floe_job = object({
      cpu_request       = string
      memory_request_mb = number
      memory_limit_mb   = number
      timeout_seconds   = number
    })
  })
  default = null
}

variable "query_engine" {
  description = "Deployment Profile spec.query.engine as resolved by olf. duckdb installs agent-sandbox (module agent_sandbox), whose SandboxClaims host each person's DuckDB pod; trino installs none of it."
  type        = string
  default     = "trino"

  validation {
    condition     = contains(["trino", "duckdb"], var.query_engine)
    error_message = "query_engine must be trino or duckdb."
  }
}

variable "trino_enabled" {
  description = "Whether each enabled stage deploys its own Trino. olf sends false when the profile needs none: preset slim, no analytics or governance, and neither spec.query.engine nor spec.compute.engine is trino."
  type        = bool
  default     = true
}

variable "agent_sandbox_manifest_path" {
  description = "Local path of agent-sandbox's release manifest, which olf downloads and checks against release/component-catalog.yaml (components.manifests.agent-sandbox). Required with query_engine = duckdb."
  type        = string
  default     = null

  validation {
    condition     = var.query_engine != "duckdb" || var.agent_sandbox_manifest_path != null
    error_message = "query_engine = duckdb needs agent_sandbox_manifest_path."
  }
}

variable "duckdb_query_image" {
  description = "The DuckDB query image of each stage's pods (images/duckdb-query). Required with query_engine = duckdb."
  type        = string
  default     = null

  validation {
    condition     = var.query_engine != "duckdb" || var.duckdb_query_image != null
    error_message = "query_engine = duckdb needs duckdb_query_image."
  }
}

variable "query_gateway_image" {
  description = "The query gateway image of each stage (images/query-gateway). Required with query_engine = duckdb."
  type        = string
  default     = null

  validation {
    condition     = var.query_engine != "duckdb" || var.query_gateway_image != null
    error_message = "query_engine = duckdb needs query_gateway_image."
  }
}
