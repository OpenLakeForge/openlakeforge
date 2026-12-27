variable "name" {
  description = "Name of the ServiceAccount, Roles and RoleBindings, and prefix of the Job's name."
  type        = string
}

variable "namespace" {
  description = "Namespace the Job and its ServiceAccount run in."
  type        = string
}

variable "image" {
  description = "Image the Job runs; it must carry sh and kubectl."
  type        = string
}

variable "script" {
  description = "Shell script the Job runs. It must keep a Secret that exists: a change to it or to the image replaces the Job."
  type        = string
}

variable "name_hash_extra" {
  description = "Mixed into the hash of the Job's name, for a value whose change must run the Job again."
  type        = string
  default     = ""
}

variable "container_name" {
  description = "Name of the Job's container."
  type        = string
}

variable "job_label" {
  description = "Value of the openlakeforge.io/job label on the Job's pod."
  type        = string
}

variable "labels" {
  description = "Labels on every resource this module creates."
  type        = map(string)
}

variable "env" {
  description = "Literal environment variables of the container, next to NAMESPACE and HOME."
  type        = map(string)
  default     = {}
}

variable "roles" {
  description = "Roles of the Job's ServiceAccount: where it may create Secrets, which it may read, and any further rules on named resources. The key is part of the resource address."
  type = map(object({
    namespace    = string
    secret_names = list(string)
    extra_rules = optional(list(object({
      api_groups     = list(string)
      resources      = list(string)
      resource_names = list(string)
      verbs          = list(string)
    })), [])
  }))
  validation {
    # An empty resourceNames list lets the Job read every Secret in the namespace.
    condition     = alltrue([for role in values(var.roles) : length(role.secret_names) > 0])
    error_message = "each role must name at least one Secret"
  }
  validation {
    condition     = alltrue([for role in values(var.roles) : alltrue([for rule in role.extra_rules : length(rule.resource_names) > 0])])
    error_message = "each further rule must name the resources it covers"
  }
}
