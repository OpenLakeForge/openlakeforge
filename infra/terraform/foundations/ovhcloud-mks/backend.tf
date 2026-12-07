# The cluster this root creates cannot hold its own state, and neither can one
# operator's workstation: the state lives in a versioned Object Storage bucket.
# olf completes this block at init from a backend file that holds no
# credential; the keys reach Terraform through the process environment only.
terraform {
  required_version = ">= 1.11.0"

  backend "s3" {}
}
