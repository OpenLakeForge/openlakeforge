"""Build, publish, and verify the immutable `ProjectRevision`.

A project revision identifies the complete promotable data project by
content: descriptors, Floe contracts, dbt, Dagster orchestration code, report
assets when present, the project-code image digest, and the distribution
version. It intentionally excludes `openlakeforge.yaml` (deployment intent,
not project content). The Floe profile is not project content either: it
binds physical bucket names, namespaces and secret references, so each stage
renders its own on the pod (openlakeforge_runtime/floe_profile.py). See ADR 0012.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openlakeforge_core.project_revision import (
    MANIFEST_API_VERSION,
    MANIFEST_KIND,
    SCHEMA_VERSION,
    SIDECAR_NAME,
    ComponentEntries,
    ProjectRevisionError,
    aggregate_components,
    revision_prefix,
    sidecar_key,
    sidecar_payload,
)
from openlakeforge_core.semantic import discover_semantic_files

from olf.common.project import ProjectSpec, validate_project
from olf.common.runtime_contract import RuntimeContract
from olf.infra.artifact_store import RevisionStore, publish_immutable, read_required

# ADR 0012's complete promotion unit. "reports" is the only optional member
# (present only when the project declares at least one dashboard); every
# other name here must always be present, or a sidecar with, say, only
# "image"+"distribution" would pass every other check while never covering
# any actual project artifact -- `verify()` skips both of those by design.
_REQUIRED_COMPONENT_NAMES = frozenset({"descriptors", "floe", "dbt", "dagster", "image", "distribution"})
_ALL_COMPONENT_NAMES = _REQUIRED_COMPONENT_NAMES | {"reports"}

# Mirrors .gitignore's dbt local artifacts, so a local dbt run does not change the revision.
# `profiles.yml` is the stage's connection: excluding it keeps one revision promotable.
_EXCLUDED_DIR_NAMES = frozenset({"target", "dbt_packages", "logs", "__pycache__", ".venv", ".pytest_cache"})
_EXCLUDED_FILE_NAMES = frozenset({".user.yml", "package-lock.yml", "profiles.yml"})
_DIGEST_TAG_PATTERN = re.compile(r"@sha256:[0-9a-f]{64}$")
# Schema 3 records the runtime contract version the revision was built for. The value also sits in the
# `distribution` component so the revision digest binds it. Older sidecars carry none and stay exact-match only.
_CONTRACT_ENTRY = "runtime-contract"
# Schema 2 lets a revision name an image that was only built and kind-loaded, never pushed. Its digest is the
# image's config Id, which is no registry digest: the reserved host keeps such a reference from ever resolving
# against a registry, and marks it for every consumer without a second manifest field.
LOCAL_IMAGE_REPOSITORY = "olf.local/project-code"
# Deliberately narrow: env var names and Secret references are how credentials reach a pod and are never
# flagged; only concrete physical values are (ADR 0004 for `s3://`). `http://` marks in-cluster endpoints,
# `https://` is allowed. The noun pattern skips runtime lookups (`${VAR}`, `os.getenv(...)`), so the second
# pattern catches a literal passed as their default. In Python only, an unquoted name after the noun is a
# variable or annotation, not a value; in YAML an unquoted scalar is the value.
_CREDENTIAL_NOUN = (
    r"(?:password|passwd|token|secret|api[_-]?key|api[_-]?token|access[_-]?token|"
    r"client[_-]?secret|private[_-]?key)"
)
_CREDENTIAL_ASSIGNMENT = rf"(?i)\b{_CREDENTIAL_NOUN}\b['\"]?\s*[:=]\s*"
_RUNTIME_LOOKUP = r"\$|os\.environ|os\.getenv|[\w.]+\("
_PYTHON_REFERENCE = r"[A-Za-z_][\w.]*(?![\w.'\"])"
_LITERAL_VALUE = r"['\"]?[^\s'\"]{4,}"
_PYTHON_LITERAL_VALUE = r"(?:[bfru]{1,2}(?=['\"]))?" + _LITERAL_VALUE
_SMUGGLED_DEFAULT_PATTERN = re.compile(
    _CREDENTIAL_ASSIGNMENT
    + r"(?:[\w.]+\(\s*['\"][^'\"]+['\"]\s*,\s*['\"][^'\"]{4,}['\"]"  # call with a default argument
    r"|\$\{?\w+\}?:-['\"]?[^\s'\"}]{4,})"  # ${VAR:-default} shell substitution
)
_ENDPOINT_PATTERNS = (
    re.compile(r"s3://", re.IGNORECASE),
    re.compile(r"http://"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_FORBIDDEN_VALUE_PATTERNS = (
    *_ENDPOINT_PATTERNS,
    re.compile(_CREDENTIAL_ASSIGNMENT + rf"(?!{_RUNTIME_LOOKUP})" + _LITERAL_VALUE),
    _SMUGGLED_DEFAULT_PATTERN,
)
_PYTHON_FORBIDDEN_VALUE_PATTERNS = (
    *_ENDPOINT_PATTERNS,
    re.compile(_CREDENTIAL_ASSIGNMENT + rf"(?!{_RUNTIME_LOOKUP}|{_PYTHON_REFERENCE})" + _PYTHON_LITERAL_VALUE),
    _SMUGGLED_DEFAULT_PATTERN,
)


@dataclass(frozen=True)
class ProjectRevisionManifest:
    """The frozen, content-addressed identity of one complete data project."""

    project_name: str
    distribution_version: str
    project_code_image: str
    components: tuple[ComponentEntries, ...]
    revision: str
    # Defaults to the last schema that carries no contract version; a build that records one passes SCHEMA_VERSION.
    schema_version: int = 2
    runtime_contract_version: int | None = None

    def to_json(self) -> str:
        return (
            json.dumps(
                {
                    "apiVersion": MANIFEST_API_VERSION,
                    "kind": MANIFEST_KIND,
                    "schema_version": self.schema_version,
                    "project_name": self.project_name,
                    "distribution_version": self.distribution_version,
                    **(
                        {"runtime_contract_version": self.runtime_contract_version}
                        if self.runtime_contract_version is not None
                        else {}
                    ),
                    "project_code_image": self.project_code_image,
                    "components": [component.to_dict() for component in self.components],
                    "revision": self.revision,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )

    @classmethod
    def from_json(cls, value: str) -> ProjectRevisionManifest:
        payload = sidecar_payload(value)
        schema_version = payload["schema_version"]
        components_payload = payload.get("components")
        if not isinstance(components_payload, list):
            raise ProjectRevisionError(f"malformed {SIDECAR_NAME}: 'components' must be an array")
        contract_version = payload.get("runtime_contract_version")
        if schema_version >= 3:
            if not isinstance(contract_version, int) or isinstance(contract_version, bool) or contract_version < 1:
                raise ProjectRevisionError(
                    f"malformed {SIDECAR_NAME}: schema_version {schema_version} needs a positive integer "
                    "runtime_contract_version."
                )
        elif contract_version is not None:
            raise ProjectRevisionError(
                f"malformed {SIDECAR_NAME}: runtime_contract_version needs schema_version 3 or later."
            )
        try:
            manifest = cls(
                project_name=payload["project_name"],
                distribution_version=payload["distribution_version"],
                project_code_image=payload["project_code_image"],
                components=tuple(ComponentEntries.from_dict(item) for item in components_payload),
                revision=payload["revision"],
                schema_version=schema_version,
                runtime_contract_version=contract_version,
            )
        except KeyError as exc:
            raise ProjectRevisionError(f"malformed {SIDECAR_NAME}: missing {exc}") from exc
        manifest.validate()
        return manifest

    def validate(self) -> None:
        # Duplicate names must be refused: `component()` reads the first match and the digest check the last, so a
        # forged sidecar could pass with a different image than it reports.
        names = [component.name for component in self.components]
        if len(names) != len(set(names)):
            duplicates = sorted({name for name in names if names.count(name) > 1})
            raise ProjectRevisionError(
                f"revision sidecar declares duplicate component name(s): {', '.join(duplicates)}."
            )
        name_set = set(names)
        missing = _REQUIRED_COMPONENT_NAMES - name_set
        if missing:
            raise ProjectRevisionError(
                f"revision sidecar is missing required component(s): {', '.join(sorted(missing))}."
            )
        unknown = name_set - _ALL_COMPONENT_NAMES
        if unknown:
            raise ProjectRevisionError(f"revision sidecar declares unknown component(s): {', '.join(sorted(unknown))}.")
        actual = aggregate_components(self.components)
        if self.revision != actual:
            raise ProjectRevisionError(
                f"revision sidecar declares {self.revision}, but its components aggregate to {actual}."
            )
        # These top-level fields duplicate the `distribution`/`image` components, and the digest covers only the
        # components, so cross-check them or an edited sidecar passes.
        image_component = self.component("image")
        if image_component is None or image_component.entries.get("project-code") != self.project_code_image:
            raise ProjectRevisionError(
                f"project_code_image {self.project_code_image!r} does not match the manifest's image component."
            )
        distribution_component = self.component("distribution")
        if distribution_component is None or distribution_component.entries.get("version") != self.distribution_version:
            raise ProjectRevisionError(
                f"distribution_version {self.distribution_version!r} does not match the manifest's "
                "distribution component."
            )
        recorded = distribution_component.entries.get(_CONTRACT_ENTRY)
        expected = None if self.runtime_contract_version is None else str(self.runtime_contract_version)
        if recorded != expected:
            raise ProjectRevisionError(
                f"runtime_contract_version {self.runtime_contract_version!r} does not match the manifest's "
                "distribution component."
            )
        # The JSON Schema runs only at local build; a sidecar read from the store bypasses it, so check here too.
        if not is_digest_pinned(self.project_code_image):
            raise ProjectRevisionError(f"project_code_image {self.project_code_image!r} is not digest-pinned.")
        if is_local_image(self.project_code_image) and self.schema_version < 2:
            raise ProjectRevisionError(
                f"project_code_image {self.project_code_image!r} is a local-only image, which needs schema_version 2."
            )
        _reject_runtime_values(self.to_json())

    def component(self, name: str) -> ComponentEntries | None:
        return next((component for component in self.components if component.name == name), None)


def manifest_schema_errors(payload: dict[str, Any], *, schema_root: Path) -> list[str]:
    """Validate a rendered manifest against its versioned JSON Schema.

    Mirrors `olf.common.contracts_check.descriptor_schema_errors`/
    `profile_schema_errors`: the hand-rolled model above and this schema
    validate independently, and neither substitutes for the other.
    """
    import jsonschema

    schema_path = schema_root / "project-revision.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(payload), key=lambda error: list(error.absolute_path))
    return [
        f"schema violation at {'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in errors
    ]


def _reject_runtime_values(rendered_json: str) -> None:
    for pattern in _FORBIDDEN_VALUE_PATTERNS:
        match = pattern.search(rendered_json)
        if match:
            raise ProjectRevisionError(
                f"project revision manifest contains a stage-bound value ({match.group(0)!r}); "
                "target-stage endpoints and credentials must never enter a promotable revision."
            )


def _reject_runtime_bytes(relative_key: str, content: bytes) -> None:
    """Scan one component file's actual content, not just the rendered manifest.

    `_reject_runtime_values` only sees paths, digests, and the image/
    distribution fields -- a stage-bound endpoint or credential embedded
    inside a frozen file's own content (a dbt profile, a Floe contract) would
    otherwise publish successfully. Decoded leniently: a non-UTF-8 file (a
    binary asset) cannot contain a matching text pattern either way.
    """
    text = content.decode("utf-8", errors="ignore")
    patterns = _PYTHON_FORBIDDEN_VALUE_PATTERNS if relative_key.endswith(".py") else _FORBIDDEN_VALUE_PATTERNS
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            raise ProjectRevisionError(
                f"{relative_key} contains a stage-bound value ({match.group(0)!r}); "
                "target-stage endpoints and credentials must never enter a promotable revision."
            )


def _content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _hash_and_scan(relative_key: str, path: Path, *, project_root: Path) -> str:
    # A symlink would publish arbitrary host content. This leaf check misses a symlinked component root
    # (`_walk_files` follows it), which the containment check below catches.
    if path.is_symlink():
        raise ProjectRevisionError(f"{relative_key} is a symlink; project revision inputs must be regular files.")
    resolved = path.resolve()
    if not resolved.is_relative_to(project_root.resolve()):
        raise ProjectRevisionError(f"{relative_key} resolves outside the project root ({resolved}).")
    content = path.read_bytes()
    _reject_runtime_bytes(relative_key, content)
    return _content_hash(content)


def _walk_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(
        path
        for path in root.rglob("*")
        if path.is_file()
        and path.name not in _EXCLUDED_FILE_NAMES
        and not any(part in _EXCLUDED_DIR_NAMES for part in path.relative_to(root).parts)
    )


def _relative_key(project: ProjectSpec, path: Path) -> str:
    return path.relative_to(project.root).as_posix()


def _descriptors_component(project: ProjectSpec, inventory: Any) -> ComponentEntries:
    paths = [project.governance_path]
    # Optional: a project without one gets no product alerts. The evaluator reads it from the revision (ADR 0023).
    if project.alerts_path.is_file():
        paths.append(project.alerts_path)
    # Optional: the local deploy seeds its demo owners from the activated revision, which has no working tree either.
    demo_teams = project.code_root / "local-demo-teams.yml"
    if demo_teams.is_file():
        paths.append(demo_teams)
    # Optional: activation checks each job's size against the node pool from the revision.
    jobs = project.code_root / "jobs.yml"
    if jobs.is_file():
        paths.append(jobs)
    for source in inventory.sources:
        paths.append(project.bronze_root / source.name / "source.yaml")
    # The loaded inventory resolves term links against them, so a revision without them cannot be loaded.
    paths.extend(glossary.path for glossary in inventory.glossaries)
    # The platform API serves metrics and join paths from the activated revision, which has no working tree to
    # read them from. A project without `semantic/` adds no entry, so its digest is what it was before this.
    paths.extend(path for _, path in discover_semantic_files(project.code_root, [p.id for p in inventory.products])[0])
    entries = {
        (key := _relative_key(project, path)): _hash_and_scan(key, path, project_root=project.root) for path in paths
    }
    return ComponentEntries("descriptors", entries)


def _floe_component(project: ProjectSpec) -> ComponentEntries:
    # Every file Floe can read: the project file includes `sources.yml` and
    # each domain's `domain.yml`, whose `entities` glob names the entity files
    # under its `contracts/`.
    configs = sorted(
        {
            *project.silver_root.glob("*.yml"),
            *project.silver_root.glob("*/domain.yml"),
            *project.silver_root.glob("*/contracts/*.yml"),
        }
    )
    entries = {
        (key := _relative_key(project, path)): _hash_and_scan(key, path, project_root=project.root) for path in configs
    }
    return ComponentEntries("floe", entries)


def _dbt_component(project: ProjectSpec) -> ComponentEntries:
    # The Gold dbt project is one tree shared by every product (ADR 0004).
    entries = {
        (key := _relative_key(project, path)): _hash_and_scan(key, path, project_root=project.root)
        for path in _walk_files(project.gold_root)
    }
    return ComponentEntries("dbt", entries)


def _dagster_component(project: ProjectSpec, inventory: Any) -> ComponentEntries:
    paths: list[Path] = []
    paths.extend(project.pipelines_root / name for name in ("definitions.py", "products.py"))
    for source in inventory.sources:
        paths.append(project.bronze_root / source.name / "dlt" / f"{source.name}.py")
    entries: dict[str, str] = {}
    for path in paths:
        if not path.is_file():
            continue
        key = _relative_key(project, path)
        entries[key] = _hash_and_scan(key, path, project_root=project.root)
    return ComponentEntries("dagster", entries)


def _reports_component(project: ProjectSpec, inventory: Any) -> ComponentEntries | None:
    if not inventory.dashboards:
        return None
    from olf.common.report_bundles import validate_report_bundles

    # Report bundles are the one component promotion never re-derives: PROD
    # imports what DEV exported, and exporting from PROD to
    # repair it is forbidden. A bundle with a dangling or duplicated identity has to be
    # rejected before it is frozen into a revision, not after it fails to
    # import into the stage that has no other source of truth.
    violations = validate_report_bundles(
        project.root, [dashboard.report_source_dir for dashboard in inventory.dashboards]
    )
    if violations:
        raise ProjectRevisionError("report bundles are not promotable: " + "; ".join(violations))
    entries: dict[str, str] = {}
    for dashboard in inventory.dashboards:
        for path in _walk_files(project.root / dashboard.report_source_dir):
            key = _relative_key(project, path)
            entries[key] = _hash_and_scan(key, path, project_root=project.root)
    return ComponentEntries("reports", entries)


def is_local_image(image: str) -> bool:
    """True for a reference to an image that exists only in the local kind cluster (`LOCAL_IMAGE_REPOSITORY`)."""
    return image.startswith(f"{LOCAL_IMAGE_REPOSITORY}@")


def is_digest_pinned(image: str) -> bool:
    return bool(_DIGEST_TAG_PATTERN.search(image))


def _default_resolve_image_digest(image: str) -> str:
    from olf.common.tooling.toolkit import Toolkit

    tools = Toolkit.default()
    result = tools.docker.image_inspect(image, check=False)
    if not result.ok:
        raise ProjectRevisionError(
            f"cannot inspect image {image!r} (not present locally); "
            "pull/build it first, or pass a digest-pinned reference."
        )
    try:
        payload = json.loads(result.stdout)
        entry = payload[0]
    except (json.JSONDecodeError, IndexError, TypeError) as exc:
        raise ProjectRevisionError(f"cannot inspect image {image!r}: {exc}") from exc
    # An image can have several RepoDigests; only the requested repository's is correct, or the revision may
    # point at an inaccessible registry.
    requested_repository = image.split("@", 1)[0].rsplit(":", 1)[0]
    for repo_digest in entry.get("RepoDigests") or ():
        if is_digest_pinned(repo_digest) and repo_digest.split("@", 1)[0] == requested_repository:
            return repo_digest
    # `Id` is the local config digest, which cannot be pulled; only a RepoDigest (after a push or pull) can.
    raise ProjectRevisionError(
        f"image {image!r} has no registry digest (RepoDigests) for repository {requested_repository!r}; "
        "push it to that repository first, or pass an explicit digest-pinned reference. "
        "A local image config Id is not a pullable digest."
    )


def resolve_image_digest(image: str, *, resolver: Callable[[str], str] | None = None) -> str:
    """Return a digest-pinned image reference, resolving a local/registry tag if needed."""
    if is_digest_pinned(image):
        return image
    resolve = resolver or _default_resolve_image_digest
    resolved = resolve(image)
    if not is_digest_pinned(resolved):
        raise ProjectRevisionError(f"image {image!r} did not resolve to a digest-pinned reference: {resolved!r}")
    return resolved


def build_project_revision(
    project: ProjectSpec,
    *,
    image: str,
    distribution_version: str,
    runtime_contract_version: int | None = None,
    resolve_image_digest_with: Callable[[str], str] | None = None,
) -> ProjectRevisionManifest:
    """Compute the frozen, content-addressed revision for one writable project.

    Refuses to build from an invalid project: a revision that omits a
    declared asset, or that freezes a broken descriptor, is worse than no
    revision at all.
    """
    from openlakeforge_core import load_lakehouse_inventory

    report = validate_project(project)
    if not report.ok:
        failures = "; ".join(f"{check.name}: {check.detail}" for check in report.checks if not check.ok)
        raise ProjectRevisionError(f"project at {project.root} is not valid: {failures}")

    inventory = load_lakehouse_inventory(project.root)
    pinned_image = resolve_image_digest(image, resolver=resolve_image_digest_with)

    components = [
        _descriptors_component(project, inventory),
        _floe_component(project),
        _dbt_component(project),
        _dagster_component(project, inventory),
    ]
    reports = _reports_component(project, inventory)
    if reports is not None:
        components.append(reports)
    components.append(ComponentEntries("image", {"project-code": pinned_image}))
    distribution_entries = {"version": distribution_version}
    if runtime_contract_version is not None:
        distribution_entries[_CONTRACT_ENTRY] = str(runtime_contract_version)
    components.append(ComponentEntries("distribution", distribution_entries))

    manifest = ProjectRevisionManifest(
        project_name=inventory.name,
        distribution_version=distribution_version,
        project_code_image=pinned_image,
        components=tuple(components),
        revision=aggregate_components(components),
        schema_version=SCHEMA_VERSION if runtime_contract_version is not None else 2,
        runtime_contract_version=runtime_contract_version,
    )
    _reject_runtime_values(manifest.to_json())
    schema_root = project.schema_root
    if schema_root.is_dir():
        schema_errors = manifest_schema_errors(json.loads(manifest.to_json()), schema_root=schema_root)
        if schema_errors:
            raise ProjectRevisionError(f"built manifest violates its schema: {'; '.join(schema_errors)}")
    return manifest


def publish(store: RevisionStore, manifest: ProjectRevisionManifest, project: ProjectSpec) -> ProjectRevisionManifest:
    """Publish every entry a manifest declares under its immutable revision prefix.

    Publishes file content, not just digests, so `inspect`/`verify` can run
    against the published revision without a source checkout. Re-reads each
    file from `project.root` rather than reusing `build_project_revision`'s
    in-memory bytes, so every reread is checked against the digest the
    manifest already declared before anything is written: a file changed on
    disk between build and publish must fail closed here, not silently
    publish drifted content under a prefix whose sidecar claims a different
    digest.
    """
    from olf.infra.artifact_store import ArtifactStoreError

    prefix = revision_prefix(manifest.revision)
    try:
        for component in manifest.components:
            if component.name in {"image", "distribution"}:
                continue
            for relative_key, expected_digest in component.entries.items():
                path = project.root / relative_key
                content = path.read_bytes()
                actual_digest = _content_hash(content)
                if actual_digest != expected_digest:
                    raise ProjectRevisionError(
                        f"{relative_key} changed on disk since the revision was built: "
                        f"now hashes to {actual_digest}, but the manifest declares {expected_digest}. "
                        "Rebuild the revision before publishing."
                    )
                publish_immutable(
                    store, f"{prefix}/{component.name}/{relative_key}", content, content_type=_content_type(path)
                )
        publish_immutable(
            store, sidecar_key(manifest.revision), manifest.to_json().encode("utf-8"), content_type="application/json"
        )
    except ArtifactStoreError as exc:
        raise ProjectRevisionError(str(exc)) from exc
    return manifest


def inspect(store: RevisionStore, revision: str) -> ProjectRevisionManifest:
    """Read a published manifest without verifying every referenced object."""
    from olf.infra.artifact_store import ArtifactStoreError

    try:
        content = read_required(store, sidecar_key(revision))
    except ArtifactStoreError as exc:
        raise ProjectRevisionError(str(exc)) from exc
    manifest = ProjectRevisionManifest.from_json(content.decode("utf-8"))
    if manifest.revision != revision:
        raise ProjectRevisionError(
            f"sidecar at {sidecar_key(revision)} declares {manifest.revision}, not requested {revision}."
        )
    return manifest


def _check_compatibility(
    manifest: ProjectRevisionManifest,
    revision: str,
    running_version: str | None,
    running_contract: RuntimeContract | None,
) -> None:
    if manifest.runtime_contract_version is not None and running_contract is not None:
        if not running_contract.accepts_version(manifest.runtime_contract_version):
            accepted = ", ".join(map(str, running_contract.accepts))
            raise ProjectRevisionError(
                f"revision {revision} was built for runtime contract {manifest.runtime_contract_version}, but the "
                f"running distribution {running_version!r} accepts contract(s) {accepted}. "
                "Rebuild the revision with this distribution (olf infra project build) and promote it."
            )
        return
    if running_version is not None and manifest.distribution_version != running_version:
        raise ProjectRevisionError(
            f"revision {revision} was built against distribution {manifest.distribution_version!r}, "
            f"incompatible with the running distribution {running_version!r}."
        )


def verify(
    store: RevisionStore,
    revision: str,
    *,
    running_distribution_version: str | None = None,
    running_contract: RuntimeContract | None = None,
) -> ProjectRevisionManifest:
    """Verify manifest self-consistency, the compatibility gate, and every published object's digest.

    A revision that records a runtime contract version runs on any distribution whose `accepts` range contains it.
    One that does not (schema 1 and 2) is held to the exact distribution it was built against.
    """
    from olf.infra.artifact_store import ArtifactStoreError

    manifest = inspect(store, revision)
    _check_compatibility(manifest, revision, running_distribution_version, running_contract)
    prefix = revision_prefix(revision)
    for component in manifest.components:
        if component.name in {"image", "distribution"}:
            continue
        for relative_key, expected_digest in component.entries.items():
            key = f"{prefix}/{component.name}/{relative_key}"
            try:
                actual_digest = hashlib.sha256(read_required(store, key)).hexdigest()
            except ArtifactStoreError as exc:
                raise ProjectRevisionError(str(exc)) from exc
            if actual_digest != expected_digest:
                raise ProjectRevisionError(
                    f"artifact {relative_key} in component {component.name} of revision {revision} "
                    f"hashes to {actual_digest}, expected {expected_digest}."
                )
    return manifest


def materialize(store: RevisionStore, manifest: ProjectRevisionManifest, destination: Path) -> Path:
    """Restore a verified revision into an empty project root.

    Activation must never fall back to the caller's checkout.  The manifest is
    deliberately the authority here, so reject path shapes that a hand-written
    sidecar could use to escape the temporary root before writing a byte.
    """
    from olf.infra.artifact_store import ArtifactStoreError

    destination = destination.resolve()
    if destination.exists() and any(destination.iterdir()):
        raise ProjectRevisionError(f"materialization destination {destination} must be empty.")
    destination.mkdir(parents=True, exist_ok=True)
    prefix = revision_prefix(manifest.revision)
    seen: set[Path] = set()
    for component in manifest.components:
        if component.name in {"image", "distribution"}:
            continue
        for relative_key, expected_digest in component.entries.items():
            relative_path = _materialization_path(relative_key)
            if relative_path in seen:
                raise ProjectRevisionError(f"revision declares duplicate materialized path {relative_key!r}.")
            seen.add(relative_path)
            target = (destination / relative_path).resolve()
            if not target.is_relative_to(destination):
                raise ProjectRevisionError(f"revision path {relative_key!r} escapes the materialization root.")
            try:
                content = read_required(store, f"{prefix}/{component.name}/{relative_key}")
            except ArtifactStoreError as exc:
                raise ProjectRevisionError(str(exc)) from exc
            digest = _content_hash(content)
            if digest != expected_digest:
                raise ProjectRevisionError(
                    f"artifact {relative_key} in component {component.name} of revision {manifest.revision} "
                    f"hashes to {digest}, expected {expected_digest}."
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    return destination


def _materialization_path(relative_key: str) -> Path:
    path = Path(relative_key)
    if (
        not relative_key
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.name in {"", ".", ".."}
    ):
        raise ProjectRevisionError(f"revision contains unsafe artifact path {relative_key!r}.")
    return path


def _content_type(path: Path) -> str:
    if path.suffix in {".yml", ".yaml"}:
        return "application/x-yaml"
    if path.suffix == ".json":
        return "application/json"
    if path.suffix == ".py":
        return "text/x-python"
    return "application/octet-stream"
