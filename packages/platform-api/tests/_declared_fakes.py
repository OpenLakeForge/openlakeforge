"""A published project revision in the fake ops bucket, built from the repository's own `lakehouse_code/`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

from _alerting_fakes import FakeBucket
from openlakeforge_core.project_activation import ProjectActivation, activation_key, active_key, pointer_document
from openlakeforge_core.project_revision import ComponentEntries, aggregate_components, revision_prefix, sidecar_key

PROJECT = Path(__file__).resolve().parents[3]
CODE = PROJECT / "lakehouse_code"


def _project_files() -> dict[str, dict[str, bytes]]:
    """The `descriptors` and `dbt` components as `olf` freezes them, read from the repository's sample project."""
    descriptors = {
        path.relative_to(PROJECT).as_posix(): path.read_bytes()
        for pattern in ("governance.yml", "bronze/*/source.yaml", "glossaries/*.yml", "semantic/*/*.ossie.yaml")
        for path in sorted(CODE.glob(pattern))
    }
    dbt = {
        path.relative_to(PROJECT).as_posix(): path.read_bytes()
        for path in sorted((CODE / "gold").rglob("*"))
        if path.is_file() and path.suffix in (".yml", ".yaml", ".sql") and "target" not in path.parts
    }
    return {"descriptors": descriptors, "dbt": dbt}


def publish_project(
    bucket: FakeBucket,
    *,
    stage: str = "dev",
    edit: Callable[[dict[str, dict[str, bytes]]], None] | None = None,
    seed: str = "a",
) -> ProjectActivation:
    """Publish a revision of the sample project, optionally edited, and make it the stage's active one."""
    files = _project_files()
    if edit is not None:
        edit(files)
    components = [
        ComponentEntries(name, {path: hashlib.sha256(body).hexdigest() for path, body in group.items()})
        for name, group in files.items()
    ]
    components.append(ComponentEntries("image", {"project-code": f"x@sha256:{seed * 64}"}))
    revision = aggregate_components(components)
    sidecar = {
        "apiVersion": "openlakeforge.io/v1alpha1",
        "kind": "ProjectRevision",
        "schema_version": 2,
        "components": [component.to_dict() for component in components],
        "revision": revision,
    }
    bucket.objects[sidecar_key(revision)] = json.dumps(sidecar).encode()
    for name, group in files.items():
        for path, body in group.items():
            bucket.objects[f"{revision_prefix(revision)}/{name}/{path}"] = body
    activation = ProjectActivation(
        deployment_profile="example",
        provider="local",
        stage=stage,  # type: ignore[arg-type]
        project_name="sample",
        project_revision=revision,
        distribution_version="0.3.0",
        project_code_image=f"x@sha256:{seed * 64}",
        provider_binding_digest="sha256:" + "d" * 64,
        capabilities={"analytics": True},
    ).resolved()
    bucket.objects[activation_key(activation.activation_revision, stage=stage)] = activation.to_json().encode()
    bucket.objects[active_key(stage)] = pointer_document(activation.activation_revision)
    return activation


def replaced(component: str, suffix: str, old: str, new: str) -> Callable:
    """An `edit` that rewrites `old` to `new` in the one file of `component` ending in `suffix`."""

    def edit(group: dict[str, dict[str, bytes]]) -> None:
        path = next(key for key in group[component] if key.endswith(suffix))
        text = group[component][path].decode()
        assert old in text
        group[component][path] = text.replace(old, new).encode()

    return edit
