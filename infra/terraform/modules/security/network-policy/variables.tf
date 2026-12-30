variable "stage_namespaces" {
  description = "Stage name to namespace name; each gets default-deny plus the stage rows of the flow table."
  type        = map(string)
}

variable "flows" {
  description = "Rows of release/network-flows.yaml, as decoded by yamldecode, plus the profile-driven rows of the root. Rows reach a stage namespace or one of the workloads below; others are ignored here. A stage row that names pods may carry `stages`, the stage names it is rendered in."
  type        = any
}

variable "apiserver_cidrs" {
  description = "Addresses of the kubernetes Service and the API server endpoints (/32), and the network the endpoint can move in where the provider moves it, for rows whose destination scope is apiserver (F20)."
  type        = list(string)
}

variable "shared_namespace" {
  description = "Namespace of the shared platform (olf-system); the workloads below live in it."
  type        = string
}

variable "log_collector_namespace" {
  description = "Namespace of the node log collector (the log-collector scope of the flow table); its workload policy lives there, not in the shared namespace."
  type        = string
}

variable "workloads" {
  description = "Workload name to the pod labels that select it in the shared namespace; each gets a default-deny policy plus the flow rows that name it."
  type        = map(map(string))
}

variable "node_cidrs" {
  description = "Addresses (/32) of the cluster nodes and of each node's pod-network gateway, for rows whose peer scope is node (F21: the API server calls the cert-manager webhook from one of them)."
  type        = list(string)
}

variable "object_store_cidrs" {
  description = "Addresses (/32 or /128) of a customer's S3 store outside the cluster, for rows whose destination scope is object_store. Empty when the store is SeaweedFS in the cluster."
  type        = list(string)
  default     = []
}

variable "internal_cidrs" {
  description = "Pod and Service ranges excluded from the any scope, so a row for external hosts cannot reach a pod by IP. kind's defaults, which infra/kind/local/kind-cluster.yaml does not override."
  type        = list(string)
  default     = ["10.244.0.0/16", "10.96.0.0/16"]
}

variable "agent_sandbox_namespace" {
  description = "Namespace of the agent-sandbox controller (the agent-sandbox scope of the flow table), set only where a stage uses spec.query.engine duckdb. It gets a default-deny, and the controller's workload policy lives there. null renders neither."
  type        = string
  default     = null
}

variable "query_namespaces" {
  description = "Stage name to its query namespace (the query scope of the flow table), set only where a stage uses spec.query.engine duckdb. Each gets a default-deny and the DuckDB pods' workload policy. Empty renders neither."
  type        = map(string)
  default     = {}
}
