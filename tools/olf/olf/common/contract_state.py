"""Read the Terraform `provider_contracts` output, or the file that stands in for it."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from olf.common.contract_validation import (
    SUPPORTED_SCHEMA_VERSIONS,
    ProviderContractError,
    unsupported_schema_version_message,
)
from olf.common.tooling.process import ProcessRunner
from olf.common.tooling.terraform import external_state_options

if TYPE_CHECKING:
    from olf.common.tooling.resolver import ExecutableResolver

PROVIDER_CONTRACTS_FILE_ENV = "OPENLAKEFORGE_PROVIDER_CONTRACTS_FILE"
CONTRACT_TERRAFORM_DIR_ENV = "OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR"


def contract_terraform_dir(environ: Mapping[str, str], default: Path) -> Path:
    """The contract Terraform root: the override in `environ` when not empty, else `default`, resolved."""
    return Path(environ.get(CONTRACT_TERRAFORM_DIR_ENV) or default).resolve()


def load_provider_contracts(
    terraform_dir: str,
    *,
    environ: Mapping[str, str] | None = None,
    honor_contract_file: bool = True,
    strict_state: bool = False,
    resolver: ExecutableResolver | None = None,
) -> dict[str, Any] | None:
    """Read the Terraform provider_contracts output, or None before apply. The payload is not validated here.

    Only a missing `terraform` executable reads as "not applied": a `ToolchainError` propagates, so callers
    fail closed. OPENLAKEFORGE_PROVIDER_CONTRACTS_FILE, when set, is read instead and must be valid.
    `strict_state` also raises on a state Terraform cannot read; pre-apply callers keep it off, as an
    uninitialised remote backend is what they see first. Without `resolver`, an `environ` lacking
    `OLF_TOOLCHAIN_MODE` selects managed provisioning.
    """
    base_environ = environ if environ is not None else os.environ
    # Scoped provider envs drop ambient variables, so fall back to the process
    # env: this selector is set by the CI job, never by a provider.
    contract_file = honor_contract_file and (
        base_environ.get(PROVIDER_CONTRACTS_FILE_ENV) or os.environ.get(PROVIDER_CONTRACTS_FILE_ENV)
    )
    if contract_file:
        try:
            contracts = json.loads(Path(contract_file).read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ProviderContractError(f"{PROVIDER_CONTRACTS_FILE_ENV}={contract_file}: {exc}") from exc
        if not isinstance(contracts, dict):
            raise ProviderContractError(f"{PROVIDER_CONTRACTS_FILE_ENV}={contract_file}: not a JSON object")
    else:
        contracts = _terraform_provider_contracts(
            terraform_dir, environ=environ, strict_state=strict_state, resolver=resolver
        )
        if contracts is None:
            return None
    schema_version = contracts.get("schema_version")
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise ProviderContractError(unsupported_schema_version_message(schema_version))
    return contracts


def _terraform_provider_contracts(
    terraform_dir: str,
    *,
    environ: Mapping[str, str] | None,
    strict_state: bool = False,
    resolver: ExecutableResolver | None = None,
) -> dict[str, Any] | None:
    from olf.common.deployment.errors import CommandExecutionError, ExecutableNotFoundError
    from olf.common.tooling.resolver import build_resolver

    try:
        if resolver is None:
            resolver = build_resolver(environ=environ) if environ is not None else build_resolver()
        terraform = str(resolver.resolve("terraform"))
    except ExecutableNotFoundError:
        return None
    # An installed distribution's state lives under OLF_HOME, not next to
    # terraform_dir - without this, `terraform output` reads the read-only
    # payload's default (absent) state and this always returns None, even
    # after a successful `terraform apply` (see olf.common.tooling.terraform.
    # external_state_options, which Terraform._run also uses).
    base_environ = environ if environ is not None else os.environ
    overlay, state_path = external_state_options(Path(terraform_dir), base_environ, create=False)
    args = ["output", "-json", "provider_contracts"]
    if state_path is not None:
        args.insert(1, f"-state={state_path}")
    if overlay:
        command_env: dict[str, str] | None = {**dict(base_environ), **overlay}
    elif environ is not None:
        command_env = dict(environ)
    else:
        command_env = None
    try:
        result = ProcessRunner().run([terraform, f"-chdir={terraform_dir}", *args], env=command_env)
    except (ExecutableNotFoundError, OSError):
        return None
    except CommandExecutionError as exc:
        # Terraform answers "not found" both for a state without this output
        # and for no state at all; anything else means it could not read one.
        if not strict_state or 'Output "provider_contracts" not found' in (exc.stderr or ""):
            return None
        raise ProviderContractError(
            f"terraform output provider_contracts failed in {terraform_dir}: {(exc.stderr or '').strip()}"
        ) from exc
    try:
        contracts = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        if strict_state:
            raise ProviderContractError(f"terraform output provider_contracts in {terraform_dir}: {exc}") from exc
        return None
    if not isinstance(contracts, dict):
        if strict_state:
            raise ProviderContractError(f"terraform output provider_contracts in {terraform_dir}: not a JSON object")
        return None
    return contracts
