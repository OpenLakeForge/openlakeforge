variable "cloud_provider" {
  description = "Provider whose managed Kubernetes and S3-compatible object store this root deploys onto. It picks the store module and the S3 endpoint of the foundation's state."
  type        = string

  validation {
    condition     = contains(["scaleway", "ovhcloud"], var.cloud_provider)
    error_message = "cloud_provider is scaleway or ovhcloud."
  }
}

variable "foundation_state_bucket" {
  description = "Object Storage bucket holding the foundation root's remote state."
  type        = string
}

variable "foundation_state_key" {
  description = "Object key of the foundation root's state in foundation_state_bucket."
  type        = string
}

variable "foundation_state_region" {
  description = "Object Storage region of foundation_state_bucket. The keys come from the process environment (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY), never from a variable."
  type        = string
}

variable "organization_id" {
  description = "Scaleway organization UUID that owns the IAM applications the store module creates; also the Scaleway provider's default organization."
  type        = string
  default     = null

  validation {
    condition     = var.cloud_provider != "scaleway" || var.organization_id != null
    error_message = "organization_id is required when cloud_provider is scaleway."
  }
}

variable "admin_principal" {
  description = "The principal the operator's own key acts as, `user_id:<uuid>` or `application_id:<uuid>`; passed to the store module, which grants it every bucket."
  type        = string
  default     = null

  validation {
    condition     = var.cloud_provider != "scaleway" || var.admin_principal != null
    error_message = "admin_principal is required when cloud_provider is scaleway."
  }
}

variable "operator_secret_name" {
  description = "Kubernetes Secret, in operator_secret_namespace, holding the operator's own API credentials, which the store module's Job mints the S3 keys with: SCW_SECRET_KEY on scaleway, OVH_CLIENT_ID and OVH_CLIENT_SECRET on ovhcloud. olf creates it before the apply; this root only names it."
  type        = string
  default     = null

  validation {
    condition     = !contains(["scaleway", "ovhcloud"], var.cloud_provider) || var.operator_secret_name != null
    error_message = "operator_secret_name is required when cloud_provider is scaleway or ovhcloud."
  }
}

variable "operator_secret_namespace" {
  description = "Namespace of operator_secret_name, where the store module's Job runs. olf creates it with the Secret before the apply, so it is not a namespace this root creates."
  type        = string
  default     = null

  validation {
    condition     = !contains(["scaleway", "ovhcloud"], var.cloud_provider) || var.operator_secret_namespace != null
    error_message = "operator_secret_namespace is required when cloud_provider is scaleway or ovhcloud."
  }
}


variable "profile_name" {
  description = "Deployment Profile name resolved by `olf profile resolve`. Identifies this deployment across its stages."
  type        = string
  default     = "openlakeforge"
}

variable "shared_namespace" {
  description = "Kubernetes namespace owning the shared platform services: PostgreSQL, Polaris, Trino, and OpenMetadata."
  type        = string
  default     = "olf-system"
}

variable "adopt_scaleway_buckets" {
  description = "Scaleway buckets to import into state in the apply, name to import ID (`<region>/<name>@<project>`). olf sets it for buckets it created, or found, outside state."
  type        = map(string)
  default     = {}
}

variable "adopt_shared_namespace" {
  description = "Import the existing shared namespace into state. olf sets it when olf infra github connect made the namespace before the first platform apply."
  type        = bool
  default     = false
}

variable "empty_buckets_on_destroy" {
  description = "Scaleway: delete a bucket's objects when Terraform destroys it (the store module's force_destroy). olf sets it on a destroy the operator confirmed, never on a deploy: a bucket is otherwise never destroyed with data in it."
  type        = bool
  default     = false
}

variable "bucket_names" {
  description = "Object-store bucket names per enabled stage and layer, derived once by the resolver as <metadata.name>-<stage>-<layer> (ADR 0004). Roots take them as given and never rebuild a name."
  type        = map(object({ bronze = string, silver = string, gold = string }))
  default     = {}
}

variable "ops_bucket_name" {
  description = "Object-store bucket used for operational artifacts: manifests, logs, reports, and run artifacts. `olf` passes <metadata.name>-ops."
  type        = string
  default     = "openlakeforge-ops"
}

variable "observability" {
  description = "Deployment Profile spec.observability as resolved by olf. The root reports it in the provider contract; metrics_enabled deploys Prometheus (ADR 0024) and alert_receivers the alert evaluator (ADR 0023). The default is what a Slim profile resolves to."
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
  description = "Alert receiver name -> the Secret in the shared namespace the evaluator reads its credentials from, rendered by olf from spec.observability.alerts.receivers (the local root's variable of the same name). The reference, never the value, enters state; the Secret is created out-of-band (ADR 0023, decision 4)."
  type = map(object({
    secret_name = string
    key         = optional(string)
    # github-discussions only.
    repository = optional(string)
    category   = optional(string)
    api_url    = optional(string)
    platform   = optional(bool, true)
  }))
  default = {}
}

variable "runbook_base_url" {
  description = "The alert runbook page that alert notifications link to, anchored with #<condition>. Null uses docs/guides/operations/alerts.md on GitHub at main."
  type        = string
  default     = null

  validation {
    condition     = var.runbook_base_url == null || can(regex("^https://[^/#\\s]+[^#\\s]*$", coalesce(var.runbook_base_url, "x")))
    error_message = "runbook_base_url is an https URL without a fragment: the link appends #<condition>."
  }
}

variable "storage_size" {
  description = "A row of release/storage-sizes.yaml (spec.storage.size); here it sizes the metrics volume, as a managed store has none to size."
  type        = string
  default     = "small"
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

variable "kubeconfig_path" {
  description = "Optional kubeconfig path. Null uses ~/.kube/config, where `scw k8s kubeconfig install` writes the foundation's context."
  type        = string
  default     = null
}

variable "helm_repository_cache_path" {
  description = "Optional Helm provider repository cache directory. An installed distribution's payload is read-only, so olf passes a writable path under OLF_HOME."
  type        = string
  default     = null
}

variable "helm_repository_config_path" {
  description = "Optional Helm provider repository config file. An installed distribution's payload is read-only, so olf passes a writable path under OLF_HOME."
  type        = string
  default     = null
}

variable "project_code_image_repository" {
  description = "Project-code image repository used by the Dagster code server and run pods."
  type        = string
  default     = "ghcr.io/openlakeforge/openlakeforge/project-code"
}

variable "project_code_image_tag" {
  description = "Project-code image tag used by the Dagster code server and run pods."
  type        = string
}

variable "project_code_image_pull_policy" {
  description = "Project-code image pull policy used by the Dagster code server and run pods."
  type        = string
  default     = "Always"
}

variable "project_code_image_revision" {
  description = "Project-code image revision used to force Dagster pod rollouts when the tag is reused."
  type        = string
  default     = "manual"
}

variable "trino_chart_package_path" {
  description = "Optional local trino Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "dagster_chart_package_path" {
  description = "Optional local dagster Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "polaris_chart_package_path" {
  description = "Optional local polaris Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "openmetadata_chart_version" {
  description = "Version of the OpenMetadata chart archive olf passes; null keeps the module's pin."
  type        = string
  default     = null
}

variable "openmetadata_chart_package_path" {
  description = "Optional local openmetadata Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "superset_chart_version" {
  description = "Version of the Superset chart archive olf passes; null keeps the module's pin."
  type        = string
  default     = null
}

variable "superset_chart_package_path" {
  description = "Optional local superset Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "traefik_chart_package_path" {
  description = "Optional local traefik Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "access_base_domain" {
  description = "Deployment Profile spec.access.base_domain (ADR 0013): the domain every route host sits under. null (no spec.access) deploys no ingress or portal; services are reached by port-forward. A *.localhost name is unpublished (Traefik is a ClusterIP Service reached through one forward); any other name publishes Traefik behind a LoadBalancer with ACME certificates."
  type        = string
  default     = null
}

variable "access_portal_enabled" {
  description = "Deployment Profile spec.access.portal.enabled: deploy the portal at the base domain. false serves bare signed-out and root pages from a static server instead, and the access-denied page and alert notifications drop their portal link. Ignored without spec.access."
  type        = bool
  default     = true
}

variable "access_tls" {
  description = "Deployment Profile spec.access.tls (ADR 0013): `none` (plain HTTP) for a *.localhost domain, `acme` (Let's Encrypt HTTP-01) for a public one. `local-ca` and `external` are not wired here."
  type        = string
  default     = "none"

  validation {
    condition     = var.access_base_domain == null ? var.access_tls == "none" : (endswith(var.access_base_domain, ".localhost") ? var.access_tls == "none" : var.access_tls == "acme")
    error_message = "access_tls must be none for a *.localhost access_base_domain and acme for a public one."
  }
}

variable "access_acme_email" {
  description = "Contact email registered with the ACME account. Required when access_tls is acme."
  type        = string
  default     = null

  validation {
    condition     = var.access_tls != "acme" || var.access_acme_email != null
    error_message = "access_acme_email is required when access_tls is acme."
  }
}

variable "access_acme_server" {
  description = "ACME directory URL; Let's Encrypt production by default."
  type        = string
  default     = "https://acme-v02.api.letsencrypt.org/directory"
}

variable "access_acme_dns01" {
  description = "Spec.access.acme_dns01: solve ACME with DNS-01 through Cloudflare instead of HTTP-01. secret_name and secret_key name the operator-created Secret holding the API token, in the shared namespace; never the token itself."
  type = object({
    provider    = string
    secret_name = string
    secret_key  = string
  })
  default = null

  validation {
    condition     = var.access_acme_dns01 == null || (var.access_tls == "acme" && var.access_acme_dns01.provider == "cloudflare")
    error_message = "access_acme_dns01 needs access_tls acme and provider cloudflare."
  }
}

variable "identity_issuer" {
  description = "Deployment Profile spec.identity.issuer (ADR 0014): `github` (Dex) deploys an adapter, `external` takes the contract from identity_external. Required for a published access_base_domain (ADR 0014 D3/D5); null deploys no issuer and no perimeter."
  type        = string
  default     = null

  validation {
    condition     = var.identity_issuer == null || contains(["external", "github"], var.identity_issuer)
    error_message = "spec.identity.issuer must be external or github."
  }

  validation {
    condition     = var.identity_issuer == null || (var.access_base_domain != null && !endswith(var.access_base_domain, ".localhost"))
    error_message = "spec.identity needs a published spec.access: sign-in needs public route hostnames, not a *.localhost domain."
  }

  # Published access with no sign-in would put Dagster and Superset on the Internet unauthenticated.
  validation {
    condition     = var.identity_issuer != null || var.access_base_domain == null || endswith(var.access_base_domain, ".localhost")
    error_message = "a published spec.access needs spec.identity: the perimeter is what keeps the routes private (ADR 0014 D3/D5)."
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
  # Dex needs a mounted root CA for a GitHub Enterprise host, which only the local root publishes.
  validation {
    condition     = var.identity_github == null || try(var.identity_github.host, null) == null
    error_message = "identity_github.host (GitHub Enterprise) is not supported on scaleway or ovhcloud yet."
  }
}

variable "platform_api_image" {
  description = "The platform API image (images/platform-api). null deploys no platform API; it is deployed with any access_base_domain. With spec.identity, which a published domain requires, it validates every token against the issuer; without it (*.localhost only) it serves every caller as the anonymous principal (ADR 0021, decision 8). olf sets it to PLATFORM_API_IMAGE, else the digest a release stamped into its catalog, else in a source checkout the image named after its sources."
  type        = string
  default     = null
}

variable "openmetadata_deps_chart_package_path" {
  description = "Optional local openmetadata-dependencies Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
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

variable "job_sizing" {
  description = "spec.jobs.size as its row of release/job-sizes.yaml, rendered by olf: the Dagster run limit, the run pods' resources and each Floe Job's resources and timeout. Null or `small` keeps the Dagster module's defaults."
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

variable "tags" {
  description = "Cloud tags from spec.provider.tags. Applied to the Scaleway buckets and IAM applications; OVHcloud's object storage takes none."
  type        = map(string)
  default     = {}
}
