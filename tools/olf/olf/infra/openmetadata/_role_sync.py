"""The CronJob that grants OpenMetadata roles from GitHub teams (ADR 0014).

OpenMetadata 1.13.6 cannot map roles from the token, so a job reads the mapped teams' members and patches
users. It runs in-cluster on the pinned `ingestion-base` image (the only pinned image with Python and, in
the image's Airflow dependency set, `cryptography`; the script falls back to `openssl`), with the script
mounted from a ConfigMap because that image has no `olf`. Built here and applied by `deploy-metadata`, like
the ingestion CronJob; the App credentials reach the pod through secretKeyRefs, so no manifest holds them.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from olf.common.profile import GitHubSpec
from olf.infra import github_app
from olf.infra.openmetadata._auth import AUTOMATION_BOT, AUTOMATION_JWT_KEY
from olf.infra.openmetadata._sso import CONFIGMAP
from olf.infra.pod_security import CONTAINER_SECURITY_CONTEXT, POD_SECURITY_CONTEXT

NAME = "openmetadata-role-sync"
# Inside the 15 min native-service revocation bound of identity-sessions-and-recovery.md.
SCHEDULE = "*/5 * * * *"
_SCRIPT_DIR = "/etc/olf/role-sync"


def github_api(host: str | None) -> str:
    return github_app.api_base(host or "github.com")


def _secret_env(name: str, secret: str, key: str) -> dict[str, Any]:
    return {"name": name, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}


def role_sync_manifests(
    github: GitHubSpec, *, image: str, namespace: str, om_url: str, precedence: list[str]
) -> list[dict[str, Any]]:
    labels = {"openlakeforge.io/job": NAME}
    meta = {"namespace": namespace, "labels": labels}
    app = github.oauth_app_secret_ref.name
    container = {
        "name": "sync",
        "image": image,
        "command": ["python3", f"{_SCRIPT_DIR}/role_sync.py"],
        "securityContext": CONTAINER_SECURITY_CONTEXT,
        "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "256Mi"}},
        "env": [
            {"name": "GITHUB_API", "value": github_api(github.host)},
            {"name": "GITHUB_ORG", "value": github.organization},
            {"name": "ROLE_TEAMS", "value": json.dumps({role: list(slugs) for role, slugs in github.teams.items()})},
            {"name": "ROLE_PRECEDENCE", "value": json.dumps(precedence)},
            {"name": "OM_URL", "value": om_url},
            _secret_env("OM_JWT", AUTOMATION_BOT, AUTOMATION_JWT_KEY),
            # Fixed key names `olf infra github connect` writes.
            _secret_env("APP_ID", app, "app-id"),
            _secret_env("PRIVATE_KEY", app, "private-key"),
        ],
        "volumeMounts": [{"name": "script", "mountPath": _SCRIPT_DIR, "readOnly": True}],
    }
    pod = {
        "restartPolicy": "Never",
        "securityContext": POD_SECURITY_CONTEXT,
        "containers": [container],
        "volumes": [{"name": "script", "configMap": {"name": NAME}}],
    }
    script = (Path(__file__).with_name("role_sync_script.py")).read_text()
    return [
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": NAME, **meta}, "data": {"role_sync.py": script}},
        {
            "apiVersion": "batch/v1",
            "kind": "CronJob",
            "metadata": {"name": NAME, **meta},
            "spec": {
                "schedule": SCHEDULE,
                "concurrencyPolicy": "Forbid",
                "successfulJobsHistoryLimit": 1,
                "failedJobsHistoryLimit": 3,
                "jobTemplate": {
                    "spec": {
                        "backoffLimit": 0,
                        "activeDeadlineSeconds": 240,
                        "template": {"metadata": {"labels": labels}, "spec": pod},
                    }
                },
            },
        },
    ]


def deployment_profile_path(environ: Mapping[str, str] | None = None) -> Path:
    """The Deployment Profile a deploy runs under, which may not exist."""
    from olf.common import config

    # A deploy's contract environment names the profile: its project root is then the frozen revision.
    source = os.environ if environ is None else environ
    return Path(source.get("OLF_DEPLOYMENT_PROFILE") or config.project_root(environ=environ) / "openlakeforge.yaml")


def apply_role_sync(namespace: str, *, om_url: str, environ: Mapping[str, str] | None = None) -> str:
    """Apply the CronJob when the profile signs in with GitHub and the App Secret holds its credentials.

    Returns what happened, for the log. An `external` issuer, or authentication off, never syncs: OIDC
    alone cannot enumerate members, so those users stay at the read baseline.
    """
    import yaml

    from olf.common import config
    from olf.common.profile import load_deployment_profile
    from olf.infra import k8s

    profile_path = deployment_profile_path(environ)
    if not profile_path.is_file():
        return "no role sync: no Deployment Profile"
    identity = load_deployment_profile(
        profile_path, distribution_root=config.distribution_root(environ=environ)
    ).identity
    if identity is None or identity.github is None:
        return "no role sync: the profile does not sign in with GitHub"
    github = identity.github
    try:
        has_app = bool(k8s.secret_value(github.oauth_app_secret_ref.name, "app-id", namespace, environ=environ))
    except k8s.KubectlError:
        has_app = False
    if not has_app:
        return "no role sync: the GitHub Secret has no 'app-id' (a hand-made OAuth App); run 'olf github connect'"
    # The bot exists with sign-in off too, so only the published SSO configuration says the issuer is in use.
    if k8s.configmap_data(CONFIGMAP, namespace, environ=environ) is None:
        return "no role sync: OpenMetadata does not sign in through the issuer"
    # The Job writes with the automation bot's token. Only an absent Secret means no bot: any other read error
    # raises, so the deploy fails instead of skipping.
    if not k8s.secret_value(AUTOMATION_BOT, AUTOMATION_JWT_KEY, namespace, missing_ok=True, environ=environ):
        return f"no role sync: OpenMetadata has no automation bot (Secret {AUTOMATION_BOT})"
    catalog = yaml.safe_load((config.distribution_root(environ=environ) / "release/component-catalog.yaml").read_text())
    image = catalog["components"]["images"]["openmetadata_ingestion"]
    roles = yaml.safe_load((config.distribution_root(environ=environ) / "release/identity-roles.yaml").read_text())
    for manifest in role_sync_manifests(
        github, image=image, namespace=namespace, om_url=om_url, precedence=list(roles["precedence"])
    ):
        k8s.apply_manifest(manifest, environ=environ)
    return f"OpenMetadata roles sync from GitHub teams every 5 minutes ({NAME})"
