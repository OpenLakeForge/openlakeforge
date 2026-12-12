terraform {
  required_version = ">= 1.11.0"

  required_providers {
    ovh = {
      source  = "ovh/ovh"
      version = "~> 2.26"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

# Credentials come from the environment (OVH_CLIENT_ID and OVH_CLIENT_SECRET, an
# OAuth2 service account); none is a variable or an output of this root.
provider "ovh" {
  endpoint = var.ovh_endpoint
}
