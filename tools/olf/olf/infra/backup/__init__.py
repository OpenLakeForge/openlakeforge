"""`olf infra backup`: a restorable copy of the data a deployment holds, and what `restore` reads."""

from __future__ import annotations

# The providers whose platform runs the local root's in-cluster PostgreSQL and Polaris, so a backup's databases,
# Secrets and buckets carry the same names. Scaleway and OVHcloud use the s3-cloud root, which keeps those names and
# reaches its managed buckets with the platform identity's key (#1871). AWS and Azure name theirs differently (#47).
PROVIDERS = ("local", "onprem", "scaleway", "ovhcloud")
PROVIDER_NAMES = "local, onprem, scaleway and ovhcloud"


class BackupError(RuntimeError):
    """A backup cannot be taken, or a backup directory cannot be trusted."""
