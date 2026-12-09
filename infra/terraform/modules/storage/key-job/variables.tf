variable "release_name" {
  description = "Prefix of the ServiceAccount, Roles and Job names."
  type        = string
}

variable "job_namespace" {
  description = "Namespace the Job and its ServiceAccount run in; the env Secrets must live here."
  type        = string
}

variable "image" {
  description = "Image the Job runs; it must carry sh, kubectl, jq and curl."
  type        = string
}

variable "job_label" {
  description = "Value of the openlakeforge.io/job label on the Job's pod."
  type        = string
}

variable "labels" {
  description = "Labels on every resource this module creates."
  type        = map(string)
  default     = {}
}

variable "env" {
  description = "Environment of the Job, each variable read from a Secret by reference so no value enters Terraform."
  type = list(object({
    name        = string
    secret_name = string
    secret_key  = string
  }))
  default = []
}

variable "resources" {
  description = "Requests and limits of the Job's container."
  type = object({
    requests = map(string)
    limits   = map(string)
  })
}

variable "timeout" {
  description = "How long Terraform waits for the Job to create and update."
  type        = string
}

variable "identities" {
  description = "One key per row, written to `secret` in each of `namespaces`. `owner` is the id the provider ties the key to (it may be unknown until apply, or set at run time by the provider script's prepare)."
  type = list(object({
    name       = string
    owner      = string
    secret     = string
    namespaces = list(string)
  }))
}

variable "provider_script" {
  description = "Shell fragment defining `mint <name> <owner>`, which sets KEY_ID and KEY_SECRET and revokes the owner's earlier keys, and optionally `prepare` (runs once before the keys) and `finish` (after). It may rewrite the `identities` shell variable in prepare."
  type        = string
}
