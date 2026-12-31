# How the EKS API endpoint and Secrets are protected, asserted on the planned
# cluster. Providers are mocked, so nothing here reaches AWS.

mock_provider "aws" {
  override_during = plan

  mock_data "aws_availability_zones" {
    defaults = { names = ["eu-west-1a", "eu-west-1b"] }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:eu-west-1:123456789012:key/test" }
  }
}

mock_provider "tls" {}

variables {
  public_access_cidrs = ["203.0.113.0/24"]
}

run "nodes_reach_the_api_privately_and_operators_from_listed_addresses" {
  command = plan

  assert {
    condition     = aws_eks_cluster.this.vpc_config[0].endpoint_private_access
    error_message = "the private endpoint must be on, so nodes reach the API inside the VPC"
  }

  assert {
    condition     = aws_eks_cluster.this.vpc_config[0].public_access_cidrs == toset(["203.0.113.0/24"])
    error_message = "the public endpoint must accept only the configured CIDRs"
  }
}

run "secrets_are_encrypted_with_the_foundation_key" {
  command = plan

  assert {
    condition     = aws_eks_cluster.this.encryption_config[0].resources == toset(["secrets"])
    error_message = "Kubernetes Secrets must be envelope-encrypted"
  }

  assert {
    condition     = aws_eks_cluster.this.encryption_config[0].provider[0].key_arn == aws_kms_key.secrets.arn
    error_message = "Secrets must be encrypted with the foundation's own KMS key"
  }
}

run "an_empty_cidr_list_is_refused" {
  command = plan

  variables {
    public_access_cidrs = []
  }

  expect_failures = [var.public_access_cidrs]
}

run "the_workers_follow_the_control_plane_version" {
  command = plan

  variables {
    kubernetes_version = "1.32"
  }

  assert {
    condition     = aws_eks_node_group.system.version == "1.32"
    error_message = "the node group must carry the cluster's version, or an upgrade leaves the workers behind"
  }
}

run "the_node_disk_follows_the_variable" {
  command = plan

  variables {
    node_disk_size_gb = 150
  }

  assert {
    condition     = aws_eks_node_group.system.disk_size == 150
    error_message = "the node group must use the node_disk_size_gb variable"
  }
}
