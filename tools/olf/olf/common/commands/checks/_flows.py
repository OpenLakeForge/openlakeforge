"""`olf check flows`: release/network-flows.yaml against the flow table of the network policy page (ADR 0017, D2)."""

from __future__ import annotations

import re
from pathlib import Path

import typer
import yaml

from olf.common.commands.checks._shared import _root
from olf.common.log import fail

FLOWS_PATH = "release/network-flows.yaml"
TABLE_PATH = "docs/architecture/identity/identity-network-policy-and-rbac.md"
SCOPES = {"stage", "shared", "log-collector", "agent-sandbox", "query", "kube-system", "apiserver", "node", "any"}
# A stage source may name pods: user code sets stage labels, so it narrows a grant, it does not isolate (ADR 0017, D10).
UNNARROWABLE = SCOPES - {"shared", "log-collector", "agent-sandbox", "query", "kube-system", "stage"}
PROTOCOLS = {"TCP", "UDP"}
# The ingress routes the whole of Dex (auth.<base_domain>), and the network cannot name a path, so a stage reaches it
# only from the pods a row names: never Dagster or the run pods user code controls (ADR 0017; flow F4).
INGRESS_WORKLOAD = "traefik"


def _endpoint_errors(label: str, endpoint: object) -> list[str]:
    if not isinstance(endpoint, dict) or endpoint.get("scope") not in SCOPES:
        return [f"{label}: scope must be one of {sorted(SCOPES)}"]
    pods = endpoint.get("pods", {})
    if not isinstance(pods, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in pods.items()):
        return [f"{label}: pods must map label names to string values"]
    if pods and endpoint["scope"] in UNNARROWABLE:
        return [f"{label}: pods cannot narrow scope {endpoint['scope']}"]
    return []


def flow_errors(flows_file: Path, table_file: Path) -> list[str]:
    """Every problem in the flow file; an empty list means it is valid."""
    document = yaml.safe_load(flows_file.read_text()) or {}
    flows = document.get("flows")
    if not isinstance(flows, list) or not flows:
        return [f"{flows_file.name}: flows must be a non-empty list"]
    workloads = document.get("workloads")
    if (
        not isinstance(workloads, dict)
        or not workloads
        or not all(
            isinstance(labels, dict) and labels and all(isinstance(v, str) for v in labels.values())
            for labels in workloads.values()
        )
    ):
        return [f"{flows_file.name}: workloads must map names to non-empty label maps"]
    ingress = workloads.get(INGRESS_WORKLOAD)
    table_ids = set(re.findall(r"^\| (F\d+) \|", table_file.read_text(), re.MULTILINE))
    errors: list[str] = []
    for index, row in enumerate(flows):
        if not isinstance(row, dict):
            errors.append(f"flows[{index}]: must be a mapping")
            continue
        label = f"flows[{index}] {row.get('id')}"
        if row.get("id") not in table_ids:
            errors.append(f"{label}: id is not a row of the flow table in {TABLE_PATH}")
        sources = row.get("from")
        for source in sources if isinstance(sources, list) and sources else [sources]:
            errors += _endpoint_errors(f"{label} from", source)
            if (
                isinstance(source, dict)
                and source.get("scope") == "stage"
                and not source.get("pods")
                and ingress
                and isinstance(row.get("to"), dict)
                and row["to"].get("pods") == ingress
            ):
                errors.append(f"{label} from: a whole stage namespace may not reach the ingress; name the pods")
        errors += _endpoint_errors(f"{label} to", row.get("to"))
        ports = row.get("ports")
        if (
            not isinstance(ports, list)
            or not ports
            or not all(isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536 for p in ports)
        ):
            errors.append(f"{label}: ports must be a non-empty list of port numbers")
        if not set(row.get("protocols", ["TCP"])) <= PROTOCOLS:
            errors.append(f"{label}: protocols must be a subset of {sorted(PROTOCOLS)}")
        if row.get("tag") not in {"V", "T"}:
            errors.append(f"{label}: tag must be V or T")
    return errors


def flows(repo_root: str = typer.Option("", "--repo-root", help="Checkout root to validate.")) -> None:
    """Validate the NetworkPolicy flow file."""
    root = _root(repo_root)
    errors = flow_errors(root / FLOWS_PATH, root / TABLE_PATH)
    for error in errors:
        typer.echo(error)
    if errors:
        raise typer.Exit(code=fail(f"{FLOWS_PATH} is invalid"))
    typer.echo(f"{FLOWS_PATH}: ok")
