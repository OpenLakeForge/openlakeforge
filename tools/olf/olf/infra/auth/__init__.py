"""Provider authentication state and SDK credential resolution.

This package intentionally contains no HTTP UI.  AWS returns its own device
authorization URL and Azure Identity opens Microsoft Entra's browser flow.
"""

from __future__ import annotations

from collections.abc import Mapping

from olf.common.provider_traits import provider_traits
from olf.infra.auth import aws, azure
from olf.infra.auth.aws import aws_process_credentials, aws_session, client_options, login_aws
from olf.infra.auth.azure import adopt_azure_cli, azure_credential, login_azure, selected_azure_subscription
from olf.infra.auth.state import AuthenticationError, auth_home, clear_state, load_state, save_state

__all__ = [
    "AuthenticationError",
    "adopt_azure_cli",
    "auth_home",
    "aws_process_credentials",
    "aws_session",
    "azure_credential",
    "clear_state",
    "client_options",
    "credential_selection_environment",
    "load_state",
    "login_aws",
    "login_azure",
    "save_state",
    "selected_azure_subscription",
    "terraform_auth_environment",
]


def credential_selection_environment(provider: str, environ: Mapping[str, str]) -> dict[str, str]:
    """Return only cloud credential-selection variables for a child command.

    Deployment commands inherit the process environment, but SDK adapters use
    their explicit environment mapping to choose a credential source. Keeping
    this narrow avoids putting unrelated user environment values in diagnostic
    output while preserving automation precedence.
    """
    prefixes = provider_traits(provider).credential_env_prefixes
    selected = {name: value for name, value in environ.items() if name.startswith(prefixes)}
    if environ.get("OLF_HOME"):
        selected["OLF_HOME"] = environ["OLF_HOME"]
    return selected


def terraform_auth_environment(provider: str, environ: Mapping[str, str]) -> dict[str, str]:
    """Return Terraform-only authentication overrides for managed browser state."""
    if provider == "aws":
        return aws.terraform_auth_environment(environ)
    if provider == "azure":
        return azure.terraform_auth_environment(environ)
    if provider == "scaleway":
        # The provider also reads the operator's CLI profile; a path that never exists keeps it to the process's
        # SCW_* values. The credentials themselves come through `credential_selection_environment`.
        return {"SCW_CONFIG_PATH": str(auth_home(environ) / "scaleway-no-profile")}
    if provider == "ovhcloud":
        # The provider reads OVH_ENDPOINT, OVH_CLIENT_ID and OVH_CLIENT_SECRET from the process, and consults the
        # `ovh.conf` files only when one is missing. The preflight requires both credentials, so the files are never
        # read and need no isolation. The endpoint is the one the preflight accepts.
        return {"OVH_ENDPOINT": "ovh-eu"}
    return {}
