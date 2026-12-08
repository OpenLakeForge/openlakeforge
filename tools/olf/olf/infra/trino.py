"""Running the Trino CLI inside the coordinator pod, shared by `olf infra query` and `olf e2e`.

Both callers go through `kubectl exec` on the coordinator because that is the
only path to Trino that needs nothing on the workstation: no port-forward, no
trust store, no client. Everything that decides *how* the CLI is invoked -
which catalog, which user, which listener - lives here once, so a fix to one
caller cannot leave the other behind.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from olf.common.deployment.errors import ExecutableNotFoundError
from olf.common.tooling.process import CommandResult, ProcessRunner, unsets_of

LEGACY_CATALOG = "iceberg"
STAGE_CATALOG_PREFIX = "lakehouse_"

# Where the chart writes the coordinator's catalog properties; the Polaris token endpoint and scope are read from them.
TRINO_CATALOG_DIR = "/etc/trino/catalog"

# Mints the stage processing principal's Polaris token inside the coordinator with nothing but the shell and curl:
# from Trino 484 the image is built on Red Hat's hardened core runtime, which has no sed, grep or awk (nor python, jq
# or wget), so the properties file and the token response are parsed with shell builtins. The coordinator holds no
# credential with a grant (ADR 0019 D9), so the caller sends the principal's client id and secret as the first
# two lines of stdin; they go on to curl as a config on stdin, and the token lands only in the pod's shell and the
# CLI's argv there, never in a `kubectl` argument or a log. A catalog with no token endpoint, or a caller with no
# credential, sends no token; a mint that fails fails the query. Braces are doubled for str.format.
_MINT_TOKEN = (
    r"""U=; S=; while IFS= read -r L || [ -n "$L" ]; do case "$L" in """
    r"""iceberg.rest-catalog.oauth2.server-uri=*) U=${{L#*=}};; iceberg.rest-catalog.oauth2.scope=*) S=${{L#*=}};; """
    r"""esac; done < {props}; unset L; if [ -n "$U" ] && [ -n "$I" ]; then """
    r"""R=$(printf 'url = "%s"\ndata-urlencode = "grant_type=client_credentials"\ndata-urlencode = "client_id=%s"\n"""
    r"""data-urlencode = "client_secret=%s"\ndata-urlencode = "scope=%s"\n' "$U" """
    r""""$I" "$K" "$S" """
    r"""| curl -sf -m 30 -K - 2>/dev/null); """
    r"""T=${{R#*\"access_token\"}}; if [ "$T" = "$R" ]; then T=; else T=${{T#*\"}}; T=${{T%%\"*}}; fi; unset R; """
    r"""if [ -z "$T" ]; then echo "olf: cannot mint the Polaris token for catalog {catalog} from $U: """
    r"""the endpoint is unreachable or refused the stage's credential" >&2; exit 1; fi; """
    r"""set -- --extra-credential "token=$T" "$@"; unset T; fi; """
)

# Called with the argv and the text for the process's stdin.
Runner = Callable[[Sequence[str], str], CommandResult]


class TrinoQueryError(RuntimeError):
    """A Trino query could not be run or was rejected; the message is user-facing."""


@dataclass(frozen=True)
class TrinoTarget:
    """Where and as whom to run Trino for one stage."""

    provider: str
    kube_context: str
    namespace: str
    catalog: str
    stage: str
    service: str = "trino"  # the coordinator Deployment is `<service>-coordinator`

    @property
    def user(self) -> str:
        # Only a Glue coordinator still decides by this name: its file-based
        # access control (modules/query/trino/main.tf) grants catalog access to
        # "olf-<stage>-runtime", not to the Kubernetes namespace, which every
        # stage shares on AWS. Behind Polaris the name only labels the session,
        # and the token the caller sends decides (ADR 0016).
        return f"olf-{self.stage}-runtime"


def stage_catalog_name(environ: Mapping[str, str] | None = None) -> str:
    """The Iceberg catalog the applied contract serves the stage under.

    Reads the already-resolved `OPENLAKEFORGE_QUERY_TRINO_CATALOG`, which
    `applied_contract_environment` exports before any caller runs. The local
    root provisions one Polaris catalog per stage, named `lakehouse_<stage>`;
    the AWS/Azure roots are not yet stage-aware and still resolve the
    single legacy `iceberg` catalog, which is the default here.
    """
    source = os.environ if environ is None else environ
    return source.get("OPENLAKEFORGE_QUERY_TRINO_CATALOG") or LEGACY_CATALOG


def service_namespace(environ: Mapping[str, str] | None, fallback: str) -> str:
    """Namespace of the stage's Trino Service, read from its contract endpoint host.

    The host is `<service>.<namespace>[.svc...]`. `fallback` covers a contract
    that was never applied (no `OPENLAKEFORGE_QUERY_TRINO_HOST`) or a bare
    in-namespace name; callers pass the namespace the old shared topology used.
    """
    host = (os.environ if environ is None else environ).get("OPENLAKEFORGE_QUERY_TRINO_HOST", "")
    parts = host.split(".")
    return parts[1] if len(parts) > 1 and parts[1] else fallback


def service_name(environ: Mapping[str, str] | None, fallback: str) -> str:
    """Name of the stage's Trino Service, the `<service>` part of the same endpoint host."""
    host = (os.environ if environ is None else environ).get("OPENLAKEFORGE_QUERY_TRINO_HOST", "")
    return host.split(".")[0] or fallback


def contract_service(
    contracts: Mapping[str, Any] | None, stage: str, *, service: str = "trino", namespace: str
) -> tuple[str, str]:
    """(Service, namespace) of `stage`'s Trino, from the raw contracts."""
    endpoint = ((((contracts or {}).get("stages") or {}).get(stage) or {}).get("query") or {}).get("endpoint", "")
    host = {"OPENLAKEFORGE_QUERY_TRINO_HOST": urlsplit(endpoint).hostname or ""}
    return service_name(host, service), service_namespace(host, namespace)


def stage_from_catalog(catalog: str) -> str:
    return catalog.removeprefix(STAGE_CATALOG_PREFIX)


def glue_namespace_prefix(provider: str, catalog: str) -> str:
    """Physical-namespace prefix for AWS's shared default Glue catalog.

    This account cannot create a custom Glue catalog per stage, so every
    stage's databases live in the one default catalog and are kept
    collision-free with a `<stage catalog name>_` prefix (contracts.py,
    catalog.py). Local's Polaris deployment gives each stage its own
    catalog, so descriptor namespace names stay bare there.
    """
    return f"{catalog}_" if provider == "aws" else ""


def cli_script(*, stage: str | None = None, catalog: str | None = None) -> str:
    """The shell the coordinator pod runs: the Trino CLI on its plain HTTP listener (ADR 0016).

    With a `stage` and `catalog`, stdin starts with the stage processing principal's client id and secret, one
    line each, and the CLI carries the token minted from them as the `token` extra credential. Two empty
    lines send no token.
    """
    props = f"{TRINO_CATALOG_DIR}/{catalog}.properties"
    mint = ""
    if stage and catalog:
        code = _MINT_TOKEN.format(props=props, catalog=catalog)
        mint = f"IFS= read -r I; IFS= read -r K; if [ -f {props} ]; then {code}fi; unset I K; "
    return f'{mint}exec trino "$@"'


def processing_credential_args(environ: Mapping[str, str] | None, namespace: str) -> list[str] | None:
    """`kubectl` arguments that print the stage processing principal's base64 client id and secret, one per line.

    The Secret is the applied contract's, in the stage's namespace (`namespace`); None when the contract names none.
    On local each stage runs its own coordinator in that namespace; a cloud root's shared Trino runs in the
    shared namespace while the Secret stays with the stage.
    """
    source = os.environ if environ is None else environ
    secret = source.get("OPENLAKEFORGE_CATALOG_FLOE_CREDENTIALS_SECRET_NAME", "")
    if not secret:
        return None
    keys = [
        source.get(f"OPENLAKEFORGE_CATALOG_FLOE_CLIENT_{field}_KEY") or f"POLARIS_PROCESSING_CLIENT_{field}"
        for field in ("ID", "SECRET")
    ]
    jsonpath = "".join(f'{{.data.{key}}}{{"\\n"}}' for key in keys)
    return ["get", "secret", secret, "-n", namespace, "-o", f"jsonpath={jsonpath}"]


def decode_credential(raw: str) -> str:
    """The two lines `cli_script` reads first: client id and secret, decoded; two empty lines when there is none."""
    lines = [base64.b64decode(line).decode("utf-8") if line.strip() else "" for line in raw.splitlines()]
    return "".join(f"{line}\n" for line in (lines + ["", ""])[:2])


def exec_args(target: TrinoTarget, sql: str, *, output_format: str) -> list[str]:
    """Arguments for `kubectl` (after `--context`) that run `sql` as the stage's runtime user.

    The stage catalog is the session default, so SQL can name `<schema>.<table>`.
    `-i` carries the processing credential on stdin.
    """
    return [
        "exec",
        "-i",
        "-n",
        target.namespace,
        f"deploy/{target.service}-coordinator",
        "--",
        "sh",
        "-c",
        cli_script(stage=target.stage, catalog=target.catalog),
        "trino",
        "--catalog",
        target.catalog,
        "--output-format",
        output_format,
        "--user",
        target.user,
        "--execute",
        sql,
    ]


def explain_failure(target: TrinoTarget, detail: str) -> str:
    """Turn kubectl's or Trino's stderr into a message that says what to do."""
    text = detail.strip()
    lowered = text.lower()
    if "access denied" in lowered:
        return (
            f"Trino denied the query for {target.user}: {text}\n"
            "olf infra query runs as the stage's runtime workload user, which can only reach its own stage's catalog."
        )
    if ("catalog" in lowered and ("does not exist" in lowered or "not found" in lowered)) or (
        "notfound" in lowered and ("namespace" in lowered or "trino-coordinator" in lowered)
    ):
        return (
            f"stage {target.stage!r} does not look deployed ({target.catalog} is not served by Trino): "
            f"deploy it first with `olf infra deploy`.\n{text}"
        )
    if "unable to connect to the server" in lowered or "connection refused" in lowered:
        return f"cannot reach the cluster behind kube context {target.kube_context!r}: {text}"
    return text or "the query failed without any output."


def run_sql(
    target: TrinoTarget,
    sql: str,
    *,
    output_format: str,
    kubectl: str,
    runner: Runner | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Run `sql` once and return Trino's output; raise `TrinoQueryError` with an explanation on failure."""
    base = [kubectl, "--context", target.kube_context]
    run = runner or (lambda command, stdin: _subprocess_runner(command, stdin, environ=environ))
    try:
        stdin = decode_credential("")
        source = os.environ if environ is None else environ
        secret_namespace = source.get("OPENLAKEFORGE_KUBE_NAMESPACE") or target.namespace
        credential = processing_credential_args(environ, secret_namespace)
        if credential is not None:
            lookup = run([*base, *credential], "")
            if lookup.returncode != 0:
                raise TrinoQueryError(
                    f"cannot read the stage's processing credential in namespace {secret_namespace}: "
                    f"{(lookup.stderr or lookup.stdout or '').strip()}\n"
                    "olf infra query needs RBAC permission to get that Secret."
                )
            stdin = decode_credential(lookup.stdout or "")
        result = run([*base, *exec_args(target, sql, output_format=output_format)], stdin)
    except (OSError, ExecutableNotFoundError) as exc:
        raise TrinoQueryError(f"could not run kubectl: {exc}") from exc
    if result.returncode != 0:
        raise TrinoQueryError(explain_failure(target, result.stderr or result.stdout or ""))
    return result.stdout


def _subprocess_runner(
    command: Sequence[str], stdin: str, *, environ: Mapping[str, str] | None = None
) -> CommandResult:
    return ProcessRunner().run(command, input_text=stdin, check=False, env=environ, unset=unsets_of(environ))
