variable "manifest_path" {
  description = "Local path of agent-sandbox's release manifest (sandbox-with-extensions.yaml), which olf downloaded and checked against the sha256 in release/component-catalog.yaml (components.manifests.agent-sandbox)."
  type        = string
}

variable "image" {
  description = "The controller image, pinned by digest (release/component-catalog.yaml, agent_sandbox_controller). It replaces the tag the manifest names."
  type        = string
  nullable    = false
  default     = "registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1.0.15@sha256:31481ec7aaa0f41dfa051be08dd1229c33b2e81eb2c5cc6229ede91bd1f3a6f0"

  validation {
    condition     = can(regex("^[^@[:space:]]+@sha256:[0-9a-f]{64}$", var.image))
    error_message = "image must be a full image reference pinned by digest: <repository>:<tag>@sha256:<64 hex digits>."
  }
}

variable "namespace_labels" {
  description = "Labels added to the manifest's agent-sandbox-system namespace; the network policy rows select it by the openlakeforge.io/scope label."
  type        = map(string)
  default     = {}
}

variable "watch_namespaces" {
  description = "Namespaces the controller watches, the only ones it gets rights in. Never empty: without a namespace the controller watches the whole cluster."
  type        = list(string)

  validation {
    condition     = length(var.watch_namespaces) > 0
    error_message = "watch_namespaces must name at least one namespace."
  }
}
