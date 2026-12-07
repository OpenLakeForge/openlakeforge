# The state lives in the provider's Object Storage, as the foundation's does.
# olf completes this block at init from a backend file that holds no credential;
# the keys reach Terraform through the process environment only.
terraform {
  required_version = ">= 1.11.0"

  backend "s3" {}
}
