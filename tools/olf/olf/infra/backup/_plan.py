"""What a backup holds, derived from the applied provider contract rather than listed by hand.

The names mirror what the local Terraform root and the bootstrap Jobs create: databases from
`environments/local/main.tf` (`stage_databases`) and `polaris`, Polaris principal Secrets from
`polaris_bootstrap.bootstrap_plan`, the rest from the modules that mint them. A layer a stage has off
(analytics, governance, Dex) contributes nothing, so a Slim deployment is not asked for a Superset database.
"""

from __future__ import annotations

from dataclasses import dataclass

from olf.common.provider_contracts import ProviderContracts
from olf.infra.backup import PROVIDER_NAMES, PROVIDERS, BackupError
from olf.infra.backup._manifest import SecretRef
from olf.infra.polaris_bootstrap import ROOT_CREDENTIALS_SECRET, bootstrap_plan

LAYERS = ("bronze", "silver", "gold")
# The Polaris metastore. Dumped before every object copy so each pointer in it names files already in the copy.
POLARIS_DATABASE = ("polaris", "polaris")
OPENMETADATA_DATABASE = ("openmetadata_db", "openmetadata_user")
DEX_DATABASE = ("dex", "dex")
LOCAL_CA_SECRET = "local-ca"
# The platform API's Superset service user: Superset's database holds its password hash, so the Secrets that hold
# the password are restored with it. Names from `modules/access/platform-api/superset_users.tf` (`superset_sources`,
# `superset_stage_secret`): the source `<prefix><stage>` in the shared namespace, the copy in each stage namespace.
SUPERSET_USER_SOURCE_PREFIX = "platform-api-superset-"
SUPERSET_USER_STAGE_SECRET = "platform-api-superset"


@dataclass(frozen=True)
class BackupPlan:
    databases: tuple[tuple[str, str], ...]  # (name, owner)
    buckets: tuple[str, ...]
    # Names only: the keys of each Secret are read from the cluster when it is bundled.
    secrets: tuple[SecretRef, ...]


def plan_from_contract(
    contracts: ProviderContracts, *, shared_namespace: str, github_oauth_secret: str | None = None
) -> BackupPlan:
    """`github_oauth_secret` is the Secret `spec.identity.github.oauth_app_secret_ref` names; it is the
    operator's, created out-of-band, so the contract does not carry it."""
    provider = contracts.deployment.get("provider")
    if provider not in PROVIDERS:
        # The names below are the local root's, which onprem deploys and the s3-cloud root keeps; the AWS and Azure
        # roots name their databases and catalog differently (cloud restore there is tracked in #47).
        raise BackupError(
            f"olf infra backup supports the {PROVIDER_NAMES} providers only; this deployment is {provider!r}."
        )
    shared = contracts.shared.values
    stages = sorted(contracts.stages.values(), key=lambda stage: stage.name.value)
    governed = bool(contracts.governed_stages)
    dex = (shared.get("identity") or {}).get("adapter") == "dex"
    access = shared.get("access") or {}
    ingress = access.get("implementation") == "access.ingress"

    databases = [POLARIS_DATABASE]
    databases += [(f"dagster_{stage.name.value}",) * 2 for stage in stages]
    databases += [(f"superset_{name.value}",) * 2 for name in sorted(contracts.analytics_stages, key=lambda n: n.value)]
    databases += [OPENMETADATA_DATABASE] if governed else []
    databases += [DEX_DATABASE] if dex else []

    buckets = [stage.storage[layer]["bucket_name"] for stage in stages for layer in LAYERS]
    buckets.append(shared["ops_storage"]["bucket_name"])

    secrets: list[tuple[str, str]] = []
    polaris = bootstrap_plan(contracts)
    if polaris is not None:
        secrets.append((shared_namespace, ROOT_CREDENTIALS_SECRET))
        credentials = [polaris.openmetadata]
        for stage in polaris.stages:
            credentials += [c for c in (stage.processing, stage.deployer, stage.catalog) if c]
        secrets += [(credential.namespace, credential.secret) for credential in credentials]
    secrets += [(stage.namespace, "superset-credentials") for stage in contracts.analytics_stages.values()]
    # The platform API makes this user, and it is deployed only with published access. The s3-cloud root makes none.
    if ingress and provider in ("local", "onprem"):
        for name, analytics in sorted(contracts.analytics_stages.items(), key=lambda item: item[0].value):
            secrets += [
                (shared_namespace, f"{SUPERSET_USER_SOURCE_PREFIX}{name.value}"),
                (analytics.namespace, SUPERSET_USER_STAGE_SECRET),
            ]
    if governed:
        secrets += [(shared_namespace, name) for name in ("openmetadata-fernet-key", "openmetadata-admin")]
        secrets.append((shared_namespace, "openmetadata-ingestion-bot"))
        if dex:
            secrets.append((shared_namespace, "openmetadata-automation-bot"))
    if github_oauth_secret:
        secrets.append((shared_namespace, github_oauth_secret))
    # The local CA is backed up only when browsers trust it: with `tls: local-ca` the routes are signed by it and
    # users ran `olf infra access trust`, so a new CA after a restore would break every browser. Otherwise
    # nothing outside the cluster trusts it and the pods mount it by path: it is disposable, and a restore or
    # rebuild keeps the platform's own CA (ADR 0013 decision 9).
    if ingress and (access.get("tls") or access.get("issuer")) == "local-ca":
        secrets.append((shared_namespace, LOCAL_CA_SECRET))

    return BackupPlan(
        databases=tuple(databases),
        buckets=tuple(buckets),
        secrets=tuple(SecretRef(namespace, name, ()) for namespace, name in dict.fromkeys(secrets)),
    )
