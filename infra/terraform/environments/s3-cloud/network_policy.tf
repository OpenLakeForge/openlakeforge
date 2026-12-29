# ADR 0017: the same default-deny policies as the local root, from release/network-flows.yaml, with the rows for the
# in-cluster SeaweedFS rewritten for the managed object store and for the one shared Trino.

# F20: the policy sees the post-DNAT endpoint address, and whether it also sees the Service address depends on the
# CNI, so both are allowed.
data "kubernetes_service_v1" "apiserver" {
  metadata {
    name      = "kubernetes"
    namespace = "default"
  }
}

data "kubernetes_endpoints_v1" "apiserver" {
  metadata {
    name      = "kubernetes"
    namespace = "default"
  }
}

# Kapsule can move the API endpoint inside the cluster's private network without a deploy, so the whole range is allowed
# below. The OVHcloud foundation has no private network.
data "scaleway_vpc_private_network" "cluster" {
  count              = var.cloud_provider == "scaleway" ? 1 : 0
  private_network_id = local.foundation_contract.private_network_id
}

data "kubernetes_nodes" "all" {}

locals {
  apiserver_cidrs = concat(
    [for ip in concat(
      [data.kubernetes_service_v1.apiserver.spec[0].cluster_ip],
      flatten([for subset in data.kubernetes_endpoints_v1.apiserver.subset : [for address in subset.address : address.ip]]),
    ) : "${ip}/32"],
    flatten([for network in data.scaleway_vpc_private_network.cluster : network.ipv4_subnet[*].subnet]),
  )

  network_flows = yamldecode(file("${path.root}/../../../../release/network-flows.yaml"))

  # A workload's policy is rendered only if the workload is deployed. Names not listed are always deployed.
  workload_deployed = merge(
    { for name in ["seaweedfs", "bucket-bootstrap", "publish-local-ca", "agent-sandbox-controller", "duckdb-query"] : name => false },
    { traefik = local.access_enabled, portal = local.portal_enabled, static-pages = local.static_pages_enabled },
    { for name in ["cert-manager-controller", "cert-manager-cainjector", "cert-manager-webhook", "cert-manager-startupapicheck"] : name => length(module.cert_manager) > 0 },
    { for name in ["oauth2-proxy", "perimeter-cookie-secret"] : name => local.identity_enabled },
    { "platform-api" = local.platform_api_enabled },
    { "alert-evaluator" = local.alerts_enabled },
    { "quality-reconciler" = length(local.quality_reconciler_secrets) > 0 },
    { for name in ["prometheus", "kube-state-metrics"] : name => local.metrics_enabled },
    { for name in ["dex", "dex-credentials"] : name => local.identity_dex },
    { for name in ["openmetadata", "opensearch"] : name => local.governance_enabled },
  )

  # The one Trino of the shared namespace, which the flow file models as a coordinator in each stage namespace. It is a
  # workload here, so only the rows below reach it.
  trino_pods     = { "app.kubernetes.io/name" = "trino", "app.kubernetes.io/component" = "coordinator" }
  trino_flow_ids = ["F11", "F36", "F48"]

  # The OpenMetadata workflow Jobs (_ingestion.py, _profiler.py) label their Job and CronJob pods with their job name.
  om_workflow_jobs = ["openmetadata-trino-ingestion", "openmetadata-trino-profiler"]

  # The managed store is outside the cluster: rows that reach SeaweedFS become egress on 443, and the rows between its
  # own pods go. Rows are matched by position, since a flow id can name several rows.
  seaweedfs_name  = local.network_flows.workloads.seaweedfs["app.kubernetes.io/name"]
  flow_to_store   = [for f in local.network_flows.flows : try(f.to.pods["app.kubernetes.io/name"], "") == local.seaweedfs_name]
  flow_from_store = [for f in local.network_flows.flows : anytrue([for s in flatten([f.from]) : try(s.pods["app.kubernetes.io/name"], "") == local.seaweedfs_name])]
  base_flows = concat(
    [for i, f in local.network_flows.flows : f if !local.flow_to_store[i] && !local.flow_from_store[i] && !contains(local.trino_flow_ids, f.id)],
    [for f in local.network_flows.flows : merge(f, { to = { scope = "shared", pods = local.trino_pods } }) if contains(local.trino_flow_ids, f.id)],
    # Egress to any address on 443 for the store, because its public addresses move; upgrade to
    # object_store CIDRs if the provider publishes stable ranges. F49 scrapes SeaweedFS, which a managed store lacks.
    [for i, f in local.network_flows.flows : merge(f, { to = { scope = "any" }, ports = [443] }) if local.flow_to_store[i] && !local.flow_from_store[i] && f.id != "F49"],
  )

  profile_flows = concat(
    [
      # F10 and F8 for the shared Trino: stages reach it, and it reaches Polaris and the store.
      { id = "F10", from = { scope = "stage" }, to = { scope = "shared", pods = local.trino_pods }, ports = [8080], tag = "T" },
      { id = "F8", from = { scope = "shared", pods = local.trino_pods }, to = { scope = "shared", pods = local.network_flows.workloads.polaris }, ports = [8181], tag = "T" },
      { id = "F8", from = { scope = "shared", pods = local.trino_pods }, to = { scope = "any" }, ports = [443], tag = "T" },
    ],
    # F54: HTTP-01 needs Let's Encrypt, the self-check through the public address (or Traefik, if the CNI translates
    # it first), and Traefik's own call to the solver pod. DNS-01 needs Let's Encrypt and Cloudflare's API (443) and
    # the public resolvers its self-check queries (53), and no call to Traefik or a solver pod.
    [for row in concat(
      [{ id = "F54", from = { scope = "shared", pods = local.network_flows.workloads["cert-manager-controller"] }, to = { scope = "any" }, ports = [80, 443], tag = "T" }],
      [for row in [
        { id = "F54", from = { scope = "shared", pods = local.network_flows.workloads["cert-manager-controller"] }, to = { scope = "any" }, ports = [53], protocols = ["UDP", "TCP"], tag = "T" },
      ] : row if var.access_acme_dns01 != null],
      [for row in [
        { id = "F54", from = { scope = "shared", pods = local.network_flows.workloads["cert-manager-controller"] }, to = { scope = "shared", pods = local.network_flows.workloads.traefik }, ports = [8000], tag = "T" },
        { id = "F54", from = { scope = "shared", pods = local.network_flows.workloads.traefik }, to = { scope = "shared", pods = { "acme.cert-manager.io/http01-solver" = "true" } }, ports = [8089], tag = "T" },
      ] : row if var.access_acme_dns01 == null],
    ) : row if length(module.cert_manager) > 0],
    # F9, F10, F12 for the OpenMetadata ingestion and profiler Jobs: they run in Trino's namespace, the shared
    # one here, not beside a stage's coordinator as the flow file assumes, and mint a Polaris token, query Trino and
    # write to OpenMetadata.
    flatten([for job in local.om_workflow_jobs : [
      { id = "F9", from = { scope = "shared", pods = { "openlakeforge.io/job" = job } }, to = { scope = "shared", pods = local.network_flows.workloads.polaris }, ports = [8181], tag = "T" },
      { id = "F10", from = { scope = "shared", pods = { "openlakeforge.io/job" = job } }, to = { scope = "shared", pods = local.trino_pods }, ports = [8080], tag = "T" },
      { id = "F12", from = { scope = "shared", pods = { "openlakeforge.io/job" = job } }, to = { scope = "shared", pods = local.network_flows.workloads.openmetadata }, ports = [8585], tag = "T" },
    ] if local.governance_enabled]),
    # F55: no CoreDNS rewrite here (access.tf), so OpenMetadata's calls to the issuer's public URL leave through the
    # LoadBalancer address, not through F4's Traefik rows.
    [for row in [
      { id = "F55", from = { scope = "shared", pods = local.network_flows.workloads.openmetadata }, to = { scope = "any" }, ports = [443], tag = "T" },
    ] : row if local.published && local.governance_enabled],
    # F23: an external issuer is reached at its public URL, on the port it names, as in the local root.
    var.identity_issuer == "external" ? [{
      id = "F23"
      from = [
        { scope = "shared", pods = { "openlakeforge.io/workload" = "oauth2-proxy" } },
        { scope = "shared", pods = { "app.kubernetes.io/name" = "platform-api" } },
      ]
      to    = { scope = "any" }
      ports = [try(tonumber(regex("^(?i:https)://(?:\\[[^]]*\\]|[^/:?#]+):([0-9]+)", var.identity_external.issuer_url)[0]), 443)]
      tag   = "T"
    }] : [],
    # F34: a stage's run pods reach the external sources the profile declares for it, as in the local root.
    [for stage, ports in var.stage_source_egress_ports : {
      id     = "F34"
      stages = [stage]
      from   = { scope = "stage", pods = { "app.kubernetes.io/component" = "run_worker" } }
      to     = { scope = "any" }
      ports  = ports
      tag    = "T"
    } if length(ports) > 0],
  )

  # ADR 0024 renders no flow for Prometheus or kube-state-metrics without metrics, on either side.
  metrics_pods = [for name in ["prometheus", "kube-state-metrics"] : local.network_flows.workloads[name]]
  policy_flows = [
    for f in concat(local.base_flows, local.profile_flows) : f
    if(local.metrics_enabled || !anytrue(flatten([for end in concat(flatten([f.from]), [f.to]) : [for pods in local.metrics_pods : try(end.pods, {}) == pods]]))) && !anytrue([for end in concat(flatten([f.from]), [f.to]) : end.scope == "query"]) # this root installs no DuckDB engine, so no query scope
  ]
}

module "network_policy" {
  source = "../../modules/security/network-policy"

  stage_namespaces        = { for name, namespace in kubernetes_namespace_v1.stage : name => namespace.metadata[0].name }
  shared_namespace        = kubernetes_namespace_v1.shared.metadata[0].name
  log_collector_namespace = kubernetes_namespace_v1.log_collector.metadata[0].name
  flows                   = local.policy_flows
  workloads = merge(
    { for name, labels in local.network_flows.workloads : name => labels if lookup(local.workload_deployed, name, true) },
    { trino = local.trino_pods },
  )
  # Node IPs are read at apply; an autoscaled node needs a re-apply before F21/F47 reach it.
  node_cidrs = [
    for node in data.kubernetes_nodes.all.nodes : "${one([for a in node.status[0].addresses : a.address if a.type == "InternalIP"])}/32"
  ]
  apiserver_cidrs = local.apiserver_cidrs
  internal_cidrs  = local.providers[var.cloud_provider].internal_cidrs
}
