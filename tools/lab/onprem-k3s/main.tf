# A customer-owned three-server cluster on rented VMs, for the #804 on-prem
# tests (#1600). cloud-init installs K3s or RKE2, with no provider
# cloud-controller or CSI driver, so the cluster stays customer-owned.
# State is local under .tmp/ and holds the S3 keys and the join token: keep it
# private and destroy the lab when done. See README.md.

locals {
  # Fixed private addresses make node 0 a known join target when cloud-init
  # renders, before any VM exists.
  node_ips    = [for i in range(3) : cidrhost(var.network_cidr, 11 + i)]
  operator_ip = cidrhost(var.network_cidr, 5)

  flavor_ids = { for f in data.ovh_cloud_project_flavors.this.flavors : f.name => f.id... }
  image_ids  = { for i in data.ovh_cloud_project_images.this.images : i.name => i.id... }

  node_flavor_id     = local.flavor_ids[var.node_flavor][0]
  operator_flavor_id = local.flavor_ids[var.operator_flavor][0]
  image_id           = local.image_ids[var.image_name][0]
  openstack_network  = ovh_cloud_project_network_private.lab.regions_openstack_ids[var.region]

  # The profile's metadata.name: olf expects the buckets <name>-dev-bronze,
  # -dev-silver, -dev-gold and -ops, and bucket names are unique per region.
  profile_name = "${var.name_prefix}-${random_id.suffix.hex}"
  buckets      = toset(["dev-bronze", "dev-silver", "dev-gold", "ops", "state"])

  node_user_data = [for i in range(3) : templatefile("${path.module}/templates/${var.distribution}.yaml.tftpl", {
    index            = i
    join_ip          = local.node_ips[0]
    token            = random_password.join_token.result
    version          = var.distribution == "k3s" ? var.k3s_version : var.rke2_version
    longhorn_version = var.longhorn_chart_version
  })]
}

data "ovh_cloud_project_flavors" "this" {
  service_name = var.service_name
  region       = var.region
}

data "ovh_cloud_project_images" "this" {
  service_name = var.service_name
  region       = var.region
}

resource "random_id" "suffix" {
  byte_length = 3
}

resource "random_password" "join_token" {
  length  = 48
  special = false
}

resource "ovh_cloud_project_ssh_key" "lab" {
  service_name = var.service_name
  name         = var.name_prefix
  public_key   = var.ssh_public_key
}

resource "ovh_cloud_project_network_private" "lab" {
  service_name = var.service_name
  name         = var.name_prefix
  regions      = [var.region]
}

resource "ovh_cloud_project_network_private_subnet_v2" "lab" {
  service_name      = var.service_name
  name              = var.name_prefix
  region            = var.region
  network_id        = ovh_cloud_project_network_private.lab.id
  cidr              = var.network_cidr
  dhcp              = true
  enable_gateway_ip = true
}

# The nodes have no public IP but must reach the internet to install the
# distribution and pull images. A Public Cloud gateway gives the private subnet
# outbound NAT and accepts nothing inbound, so the nodes stay unreachable from
# outside. It bills hourly like a VM and is destroyed with the lab.
resource "ovh_cloud_project_gateway" "lab" {
  service_name = var.service_name
  name         = var.name_prefix
  model        = "s"
  region       = var.region
  network_id   = local.openstack_network
  subnet_id    = ovh_cloud_project_network_private_subnet_v2.lab.id
}

resource "ovh_cloud_project_instance" "node" {
  count = 3

  service_name   = var.service_name
  region         = var.region
  name           = "${var.name_prefix}-node-${count.index}"
  billing_period = "hourly"
  user_data      = local.node_user_data[count.index]

  flavor {
    flavor_id = local.node_flavor_id
  }

  boot_from {
    image_id = local.image_id
  }

  ssh_key {
    name = ovh_cloud_project_ssh_key.lab.name
  }

  network {
    public = false
    private {
      ip = local.node_ips[count.index]
      network {
        id        = local.openstack_network
        subnet_id = ovh_cloud_project_network_private_subnet_v2.lab.id
      }
      gateway {
        id = ovh_cloud_project_gateway.lab.id
      }
    }
  }
}

resource "ovh_cloud_project_instance" "operator" {
  service_name   = var.service_name
  region         = var.region
  name           = "${var.name_prefix}-operator"
  billing_period = "hourly"
  user_data = templatefile("${path.module}/templates/operator.yaml.tftpl", {
    ssh_allowed_cidr = var.ssh_allowed_cidr
    network_cidr     = var.network_cidr
  })

  flavor {
    flavor_id = local.operator_flavor_id
  }

  boot_from {
    image_id = local.image_id
  }

  ssh_key {
    name = ovh_cloud_project_ssh_key.lab.name
  }

  network {
    public = true
    private {
      ip = local.operator_ip
      network {
        id        = local.openstack_network
        subnet_id = ovh_cloud_project_network_private_subnet_v2.lab.id
      }
    }
  }
}

# The customer's S3 store (#803) and the external state backend (#905). olf
# never creates buckets, so Terraform creates the ones the profile names. The
# state backend requires versioning.
resource "ovh_cloud_project_storage" "lab" {
  for_each = local.buckets

  service_name = var.service_name
  region_name  = var.storage_region
  name         = "${local.profile_name}-${each.key}"

  versioning = {
    status = "enabled"
  }
}

resource "ovh_cloud_project_user" "s3" {
  service_name = var.service_name
  description  = "${var.name_prefix} object storage"
  role_name    = "objectstore_operator"
}

resource "ovh_cloud_project_user_s3_credential" "s3" {
  service_name = var.service_name
  user_id      = ovh_cloud_project_user.s3.id
}
