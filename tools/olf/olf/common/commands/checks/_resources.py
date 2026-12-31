"""`olf check resources`: every Terraform-defined container sets requests and a memory limit."""

from __future__ import annotations

import re
from pathlib import Path

import typer
import yaml

from olf.common.commands.checks._shared import _root
from olf.common.log import fail

# Containers the rule cannot or should not hold. Key: "<path>:<container name>", value: the reason.
# Empty today; add an entry only with a reason a reviewer can accept.
EXEMPT: dict[str, str] = {}

# A line scan, not a parser. python-hcl2 rejects several modules' files (a comment after a
# ternary, `:` in a string key), and `terraform fmt -check` (olf check infra) guarantees the
# indentation this relies on. The rule does not see a `dynamic "container"` block; `workload_requests` does.
_OPEN = re.compile(r"^(\s*)(container|init_container) \{$")
_NAME = re.compile(r'^\s*name\s*=\s*"([^"]*)"')


def _body(lines: list[str], start: int) -> list[str]:
    """Lines inside the block opened at `start`, up to the closing brace at the same indent."""
    indent = len(lines[start]) - len(lines[start].lstrip())
    closing = " " * indent + "}"
    end = next((i for i in range(start + 1, len(lines)) if lines[i].rstrip() == closing), len(lines))
    return lines[start + 1 : end]


def _field(body: list[str], key: str) -> list[str] | str | None:
    """Lines of `key = { ... }` or `key { ... }` among the body; "expression" for `key = <expression>`
    (only literals are verified); None when absent."""
    for i, line in enumerate(body):
        if re.match(rf"^\s*{key}( = \{{| \{{)$", line):
            return _body(body, i)
        if re.match(rf"^\s*{key} = ", line):
            return "expression"
    return None


def _keys(lines: list[str]) -> set[str]:
    return {m.group(1) for line in lines if (m := re.match(r"^\s*(\w+)\s*=", line))}


def _missing(container: list[str]) -> list[str]:
    resources = _field(container, "resources")
    if resources is None:
        return ["resources"]
    if isinstance(resources, str):
        return []
    requests, limits = _field(resources, "requests"), _field(resources, "limits")
    missing: list[str] = []
    if requests is None:
        missing += ["requests.cpu", "requests.memory"]
    elif not isinstance(requests, str):
        missing += [f"requests.{key}" for key in ("cpu", "memory") if key not in _keys(requests)]
    if limits is None or (not isinstance(limits, str) and "memory" not in _keys(limits)):
        missing.append("limits.memory")
    return missing


def resource_errors(root: Path) -> list[str]:
    """One message per container under `infra/terraform/modules` lacking requests or a memory limit."""
    errors: list[str] = []
    for path in sorted((root / "infra/terraform/modules").rglob("*.tf")):
        where = path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if not _OPEN.match(line):
                continue
            body = _body(lines, i)
            name = next((m.group(1) for x in body if (m := _NAME.match(x))), "<unnamed>")
            missing = _missing(body)
            if missing and f"{where}:{name}" not in EXEMPT:
                errors.append(f"{where}:{i + 1}: container {name!r} lacks {', '.join(missing)}")
    return errors


_WORKLOAD = re.compile(r'^resource "kubernetes_(?:deployment|stateful_set|daemon_set)(?:_v1)?" "[^"]+" \{$')
_RUNNING = re.compile(r'^\s*(?:container|dynamic "container") \{$')
_QUANTITY = re.compile(r'^\s*(cpu|memory)\s*=\s*"([^"]*)"')
# Values keys whose requests belong to no long-running pod: init containers, one-off Jobs and on-demand ingestion.
_NOT_LONG_RUNNING = frozenset({"initContainers", "init", "startupapicheck", "pipelineServiceClientConfig"})


def _terraform_requests(root: Path) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for path in sorted((root / "infra/terraform/modules").rglob("*.tf")):
        where = path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8").splitlines()
        for start, line in enumerate(lines):
            if not _WORKLOAD.match(line):
                continue
            workload = _body(lines, start)
            for i, inner in enumerate(workload):
                if not _RUNNING.match(inner):
                    continue
                body = _body(workload, i)
                name = next((m.group(1) for x in body if (m := _NAME.match(x))), "<unnamed>")
                block = _field(body, "resources")
                requests = _field(block, "requests") if isinstance(block, list) else None
                pairs = [m for x in requests if (m := _QUANTITY.match(x))] if isinstance(requests, list) else []
                found[f"{where}#{name}"] = {m.group(1): m.group(2) for m in pairs}
    return found


def _values_requests(node: object, where: str, path: tuple[str, ...] = ()) -> dict[str, dict[str, str]]:
    if not isinstance(node, dict):
        return {}
    replicas = node.get("replicas")
    if node.get("replicaCount") == 0 or (isinstance(replicas, dict) and replicas.get("replicaCount") == 0):
        return {}
    found: dict[str, dict[str, str]] = {}
    for key, value in node.items():
        if key == "resources" and isinstance(value, dict) and "requests" in value:
            found[f"{where}#{'.'.join(path)}"] = {name: str(amount) for name, amount in value["requests"].items()}
        elif key not in _NOT_LONG_RUNNING:
            found |= _values_requests(value, where, (*path, str(key)))
    return found


def workload_requests(root: Path) -> dict[str, dict[str, str]]:
    """The literal requests of every Deployment, StatefulSet and DaemonSet container in the Terraform modules and of
    every long-running pod in the local Helm values, keyed `<file>#<container name or values path>`."""
    found = _terraform_requests(root)
    for file in sorted((root / "infra/helm/values/local").glob("*.yaml")):
        values = yaml.safe_load(file.read_text(encoding="utf-8"))
        found |= _values_requests(values, file.relative_to(root).as_posix())
    return found


def resources(repo_root: str = typer.Option("", "--repo-root", help="Checkout root to validate.")) -> None:
    """Require requests (cpu, memory) and a memory limit on every Terraform container."""
    errors = resource_errors(_root(repo_root))
    if errors:
        raise typer.Exit(code=fail("\n".join(errors)))
    typer.echo("Container resource checks passed.")
