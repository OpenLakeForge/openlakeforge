"""Interactive, SDK-managed cloud authentication commands."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping
from datetime import UTC, datetime

import typer

from olf.common.log import fail
from olf.common.provider_traits import CLOUD_PROVIDER_NAMES
from olf.infra.auth import (
    AuthenticationError,
    adopt_azure_cli,
    azure_credential,
    clear_state,
    load_state,
    login_aws,
    login_azure,
)

app = typer.Typer(help="Authenticate cloud providers through their official SDK flows.", no_args_is_help=True)

_PROVIDER_HELP = "--provider must be one of: aws, azure, scaleway."


def _select(values: list[str], label: str) -> str:
    typer.echo(f"Available {label}s:")
    for index, value in enumerate(values, start=1):
        typer.echo(f"  {index}. {value}")
    choice = typer.prompt(f"Select {label}", type=int)
    if choice < 1 or choice > len(values):
        raise AuthenticationError(f"invalid {label} selection")
    return values[choice - 1]


@app.command()
def login(
    provider: str = typer.Option(..., "--provider", help="aws, azure or scaleway (environment only)."),
    profile: str = typer.Option("", "--profile", help="Existing AWS profile to adopt."),
    start_url: str = typer.Option("", "--start-url", help="AWS IAM Identity Center start URL."),
    sso_region: str = typer.Option("", "--sso-region", help="AWS IAM Identity Center region."),
    account_id: str = typer.Option("", "--account-id", help="AWS account ID."),
    role_name: str = typer.Option("", "--role-name", help="AWS role name."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Print AWS device URL instead of opening it."),
    tenant_id: str = typer.Option("", "--tenant-id", help="Azure tenant ID."),
    subscription_id: str = typer.Option("", "--subscription-id", help="Azure subscription ID."),
    device_code: bool = typer.Option(False, "--device-code", help="Use Azure device-code authentication."),
) -> None:
    """Authenticate through AWS IAM Identity Center or Microsoft Entra."""
    try:
        if provider == "aws":
            if not profile and not start_url:
                # A shared default profile is the least surprising reuse path.
                # If it is absent or expired, collect the IAM Identity Center
                # coordinates interactively; deploy itself never prompts.
                try:
                    state = login_aws(profile=os.environ.get("AWS_PROFILE") or "default")
                    typer.echo(f"AWS authentication ready ({state['source']}).")
                    return
                except Exception:
                    start_url = typer.prompt("AWS IAM Identity Center start URL")
                    sso_region = typer.prompt("AWS IAM Identity Center region")
            elif start_url and not sso_region:
                sso_region = typer.prompt("AWS IAM Identity Center region")
            state = login_aws(
                profile=profile or None,
                start_url=start_url or None,
                sso_region=sso_region or None,
                account_id=account_id or None,
                role_name=role_name or None,
                open_browser=not no_browser,
                choose=_select,
            )
            typer.echo(f"AWS authentication ready ({state['source']}).")
        elif provider == "azure":
            if not device_code and not tenant_id and shutil.which("az"):
                try:
                    state = adopt_azure_cli(subscription_id=subscription_id or None, choose=_select)
                    typer.echo(f"Azure CLI session selected for subscription {state['subscription_id']}.")
                    return
                except Exception:  # A missing/expired optional CLI session simply falls through to browser login.
                    pass
            state = login_azure(
                tenant_id=tenant_id or None,
                subscription_id=subscription_id or None,
                device_code=device_code,
                choose=_select,
            )
            typer.echo(f"Azure authentication ready for subscription {state['subscription_id']}.")
        elif provider == "scaleway":
            from olf.infra.deployment.cloud.scaleway import REQUIRED_ENV

            raise AuthenticationError(
                f"Scaleway has no interactive login: export {', '.join(REQUIRED_ENV)} in the shell that runs olf."
            )
        else:
            raise AuthenticationError(_PROVIDER_HELP)
    except AuthenticationError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc


def _scaleway_status(environ: Mapping[str, str]) -> None:
    """Scaleway credentials are process environment only: report which names are set, then ask Scaleway."""
    from olf.common.deployment.errors import DeploymentPreconditionError
    from olf.common.tooling.redact import redact_text
    from olf.common.tooling.toolkit import Toolkit
    from olf.infra.deployment.cloud.scaleway import REQUIRED_ENV, ScalewayBackend

    report = {name: "set" if environ.get(name) else "missing" for name in REQUIRED_ENV}
    typer.echo(json.dumps(report, indent=2))
    try:
        ScalewayBackend().preflight(Toolkit.default(), env=environ)
    except DeploymentPreconditionError as exc:
        raise AuthenticationError(redact_text(str(exc), environ)) from exc
    typer.echo("Scaleway accepted the API key.")


@app.command()
def status(provider: str = typer.Option(..., "--provider", help=_PROVIDER_HELP)) -> None:
    """Show the selected authentication source without printing secrets."""
    try:
        if provider not in CLOUD_PROVIDER_NAMES:
            raise AuthenticationError(_PROVIDER_HELP)
        if provider == "scaleway":
            _scaleway_status(os.environ)
            return
        state = load_state(provider)
        if state is None:
            raise AuthenticationError(
                f"No {provider} authentication is configured. Run 'olf infra auth login --provider {provider}'."
            )
        safe = {
            key: value for key, value in state.items() if key not in {"access_token", "refresh_token", "client_secret"}
        }
        if provider == "aws":
            identity = safe.get("identity", {})
            if isinstance(identity, dict):
                safe["principal"] = identity.get("Arn") or safe.get("role_name", "unknown")
                safe["account"] = identity.get("Account") or safe.get("account_id", "unknown")
            else:
                safe["principal"] = safe.get("role_name", "unknown")
                safe["account"] = safe.get("account_id", "unknown")
            safe["expiry"] = safe.get("access_expires_at", "managed by AWS SDK")
        else:
            from azure.core.exceptions import ClientAuthenticationError

            try:
                token = azure_credential(os.environ).get_token("https://management.azure.com/.default")
            except ClientAuthenticationError as exc:
                # Covers azure-identity's CredentialUnavailableError and
                # AuthenticationRequiredError (an expired/unavailable cache,
                # or a browser session saved with disable_automatic_
                # authentication that needs a fresh interactive login) - the
                # common re-login case, not just a genuinely unknown source.
                raise AuthenticationError(
                    "Azure authentication is present but the SDK could not obtain a token "
                    f"(likely expired or unavailable): {exc}. Run 'olf infra auth login --provider azure'."
                ) from exc
            safe["principal"] = safe.get("principal", "managed by Azure SDK")
            safe["subscription"] = safe.get("subscription_id", "unknown")
            safe["expiry"] = datetime.fromtimestamp(token.expires_on, UTC).isoformat()
        typer.echo(json.dumps(safe, indent=2, sort_keys=True))
    except AuthenticationError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc


@app.command()
def logout(provider: str = typer.Option(..., "--provider", help=_PROVIDER_HELP)) -> None:
    """Remove OLF-owned authentication state without touching vendor caches."""
    if provider not in CLOUD_PROVIDER_NAMES:
        raise typer.Exit(code=fail(_PROVIDER_HELP))
    if provider == "scaleway":
        typer.echo("Nothing stored for Scaleway: unset the SCW_* variables in your shell.")
        return
    clear_state(provider)
    typer.echo(f"Removed OLF-managed {provider} authentication state.")
