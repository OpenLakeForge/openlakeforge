variable "namespace" {
  description = "Kubernetes namespace where the static pages are deployed."
  type        = string
}

variable "release_name" {
  description = "Name of the static pages Deployment, Service and ConfigMap."
  type        = string
  default     = "static-pages"
}

variable "image" {
  description = "busybox image whose httpd applet serves the pages, pinned by digest (release/component-catalog.yaml, dagster_busybox)."
  type        = string
  default     = "docker.io/busybox:1.28@sha256:141c253bc4c3fd0a201d32dc1f493bcf3fff003b6df416dea4f41046e0f37d47"
}
