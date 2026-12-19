from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from olf.common.project import ProjectSpec
from olf.common.runtime_contract import RuntimeContract
from olf.infra import project_revision
from olf.infra.artifact_store import FilesystemRevisionStore

_DISTRIBUTION_ROOT = Path(__file__).resolve().parents[4]
_DIGEST_IMAGE = "ghcr.io/openlakeforge/openlakeforge-project-code@sha256:" + "a" * 64
_DISTRIBUTION_VERSION = "0.2.0-alpha.1"


def _spec(root: Path) -> ProjectSpec:
    return ProjectSpec(root=root, distribution_root=_DISTRIBUTION_ROOT)


def _build(root: Path) -> project_revision.ProjectRevisionManifest:
    return project_revision.build_project_revision(
        _spec(root), image=_DIGEST_IMAGE, distribution_version=_DISTRIBUTION_VERSION
    )


def test_revision_is_stable_across_repeated_builds(external_project: Path) -> None:
    first = _build(external_project)
    second = _build(external_project)

    assert first.revision == second.revision
    assert first.to_json() == second.to_json()


def test_alerts_yml_is_part_of_the_descriptors_component_only_when_the_project_has_one(external_project: Path) -> None:
    alerts = external_project / "lakehouse_code" / "alerts.yml"
    alerts.unlink(missing_ok=True)
    without = _build(external_project)
    alerts.write_text("apiVersion: openlakeforge.io/v1alpha1\n")
    with_alerts = _build(external_project)

    descriptors_without = without.component("descriptors")
    descriptors_with = with_alerts.component("descriptors")
    assert descriptors_without is not None and descriptors_with is not None
    assert "lakehouse_code/alerts.yml" not in descriptors_without.entries
    assert "lakehouse_code/alerts.yml" in descriptors_with.entries
    assert without.revision != with_alerts.revision


def test_the_demo_teams_file_is_frozen_with_the_revision_only_when_the_project_has_one(external_project: Path) -> None:
    demo = external_project / "lakehouse_code" / "local-demo-teams.yml"
    demo.unlink(missing_ok=True)
    without = _build(external_project)
    demo.write_text("kind: LocalDemoTeams\n")
    with_demo = _build(external_project)

    descriptors_without = without.component("descriptors")
    descriptors_with = with_demo.component("descriptors")
    assert descriptors_without is not None and descriptors_with is not None
    assert "lakehouse_code/local-demo-teams.yml" not in descriptors_without.entries
    assert "lakehouse_code/local-demo-teams.yml" in descriptors_with.entries


def test_semantic_models_are_frozen_and_a_project_without_them_adds_no_entry(
    external_project: Path, tmp_path: Path
) -> None:
    semantic = external_project / "lakehouse_code" / "semantic"
    with_models = _build(external_project)
    descriptors = with_models.component("descriptors")
    assert descriptors is not None
    frozen = {key for key in descriptors.entries if key.startswith("lakehouse_code/semantic/")}
    assert frozen == {
        "lakehouse_code/semantic/customer_health/health.ossie.yaml",
        "lakehouse_code/semantic/sales_core/sales.ossie.yaml",
    }

    shutil.rmtree(semantic)
    without = _build(external_project)
    bare = without.component("descriptors")
    assert bare is not None
    # Same entries as before semantic files were frozen, so the descriptors digest and the revision are unchanged.
    assert set(bare.entries) == set(descriptors.entries) - frozen
    assert without.revision != with_models.revision


def test_a_semantic_folder_that_names_no_product_is_not_frozen(external_project: Path) -> None:
    stray = external_project / "lakehouse_code" / "semantic" / "not_a_product"
    stray.mkdir()
    (stray / "x.ossie.yaml").write_text("version: 0.1.1\n")

    descriptors = _build(external_project).component("descriptors")
    assert descriptors is not None
    assert not any("not_a_product" in key for key in descriptors.entries)


def test_the_published_example_image_is_frozen_into_the_revision_without_docker(external_project: Path) -> None:
    pin = "ghcr.io/openlakeforge/openlakeforge/project-code:0.5.0@sha256:" + "c" * 64

    def no_docker(_image: str) -> str:
        raise AssertionError("a digest-pinned reference needs no Docker")

    manifest = project_revision.build_project_revision(
        _spec(external_project),
        image=pin,
        distribution_version=_DISTRIBUTION_VERSION,
        resolve_image_digest_with=no_docker,
    )

    assert manifest.project_code_image == pin


def test_revision_is_stable_across_a_copy_at_a_different_path(external_project: Path, tmp_path: Path) -> None:
    import shutil

    copy_root = tmp_path / "copy-of-project"
    shutil.copytree(external_project, copy_root)

    assert _build(external_project).revision == _build(copy_root).revision


def test_editing_the_lakehouse_descriptor_changes_the_revision(external_project: Path) -> None:
    before = _build(external_project)

    descriptor = external_project / "lakehouse_code/governance.yml"
    descriptor.write_text(descriptor.read_text() + "\n# a harmless trailing comment\n")

    after = _build(external_project)

    assert before.revision != after.revision


def test_editing_the_deployment_profile_does_not_change_the_revision(external_project: Path) -> None:
    before = _build(external_project)

    profile = external_project / "openlakeforge.yaml"
    profile.write_text(profile.read_text() + "\n# deployment intent is not project content\n")

    after = _build(external_project)

    assert before.revision == after.revision


def test_build_refuses_an_invalid_project(external_project: Path) -> None:
    (external_project / "lakehouse_code" / "governance.yml").unlink()

    with pytest.raises(project_revision.ProjectRevisionError, match="is not valid"):
        _build(external_project)


def test_build_rejects_a_bare_mutable_image_tag(external_project: Path) -> None:
    with pytest.raises(project_revision.ProjectRevisionError):
        project_revision.build_project_revision(
            _spec(external_project),
            image="ghcr.io/openlakeforge/openlakeforge-project-code:local",
            distribution_version=_DISTRIBUTION_VERSION,
        )


def test_build_resolves_a_mutable_tag_through_the_injected_resolver(external_project: Path) -> None:
    resolved = "ghcr.io/openlakeforge/openlakeforge-project-code@sha256:" + "b" * 64
    manifest = project_revision.build_project_revision(
        _spec(external_project),
        image="ghcr.io/openlakeforge/openlakeforge-project-code:local",
        distribution_version=_DISTRIBUTION_VERSION,
        resolve_image_digest_with=lambda image: resolved,
    )

    assert manifest.project_code_image == resolved


def test_manifest_contains_no_stage_bound_values(external_project: Path) -> None:
    manifest = _build(external_project)

    rendered = manifest.to_json()
    for forbidden in ("s3://", "http://", "https://"):
        assert forbidden not in rendered


def test_manifest_json_round_trips(external_project: Path) -> None:
    manifest = _build(external_project)

    restored = project_revision.ProjectRevisionManifest.from_json(manifest.to_json())

    assert restored == manifest


def test_publish_and_verify_a_revision(external_project: Path, tmp_path: Path) -> None:
    manifest = _build(external_project)
    store = FilesystemRevisionStore(tmp_path / "store")

    project_revision.publish(store, manifest, _spec(external_project))
    verified = project_revision.verify(store, manifest.revision, running_distribution_version=_DISTRIBUTION_VERSION)

    assert verified == manifest


def test_publish_is_idempotent(external_project: Path, tmp_path: Path) -> None:
    manifest = _build(external_project)
    store = FilesystemRevisionStore(tmp_path / "store")

    project_revision.publish(store, manifest, _spec(external_project))
    project_revision.publish(store, manifest, _spec(external_project))  # no error on repeat

    assert project_revision.inspect(store, manifest.revision) == manifest


def test_verify_detects_a_tampered_object(external_project: Path, tmp_path: Path) -> None:
    manifest = _build(external_project)
    store = FilesystemRevisionStore(tmp_path / "store")
    project_revision.publish(store, manifest, _spec(external_project))

    descriptors = manifest.component("descriptors")
    assert descriptors is not None
    tampered_key = next(iter(descriptors.entries))
    prefix = project_revision.revision_prefix(manifest.revision)
    (tmp_path / "store" / f"{prefix}/descriptors/{tampered_key}").write_bytes(b"tampered")

    with pytest.raises(project_revision.ProjectRevisionError, match="hashes to"):
        project_revision.verify(store, manifest.revision)


def test_verify_detects_partial_publication(external_project: Path, tmp_path: Path) -> None:
    manifest = _build(external_project)
    store = FilesystemRevisionStore(tmp_path / "store")
    project_revision.publish(store, manifest, _spec(external_project))

    descriptors = manifest.component("descriptors")
    assert descriptors is not None
    missing_key = next(iter(descriptors.entries))
    prefix = project_revision.revision_prefix(manifest.revision)
    (tmp_path / "store" / f"{prefix}/descriptors/{missing_key}").unlink()

    with pytest.raises(project_revision.ProjectRevisionError, match="missing"):
        project_revision.verify(store, manifest.revision)


def test_verify_fails_closed_on_an_incompatible_distribution(external_project: Path, tmp_path: Path) -> None:
    manifest = _build(external_project)
    store = FilesystemRevisionStore(tmp_path / "store")
    project_revision.publish(store, manifest, _spec(external_project))

    with pytest.raises(project_revision.ProjectRevisionError, match="incompatible"):
        project_revision.verify(store, manifest.revision, running_distribution_version="9.9.9-alpha.1")


def _contract_revision(root: Path, tmp_path: Path, *, contract: int) -> tuple[FilesystemRevisionStore, str]:
    manifest = project_revision.build_project_revision(
        _spec(root), image=_DIGEST_IMAGE, distribution_version=_DISTRIBUTION_VERSION, runtime_contract_version=contract
    )
    store = FilesystemRevisionStore(tmp_path / "store")
    project_revision.publish(store, manifest, _spec(root))
    return store, manifest.revision


def test_a_revision_runs_on_a_patch_release_that_accepts_its_contract(external_project: Path, tmp_path: Path) -> None:
    store, revision = _contract_revision(external_project, tmp_path, contract=1)

    verified = project_revision.verify(
        store,
        revision,
        running_distribution_version="0.2.1-alpha.1",
        running_contract=RuntimeContract(version=2, accepts=(1, 2)),
    )

    assert verified.runtime_contract_version == 1
    assert verified.distribution_version == _DISTRIBUTION_VERSION


def test_a_revision_built_before_the_trino_tls_and_password_reads_were_dropped_still_activates(
    external_project: Path, tmp_path: Path
) -> None:
    """Optional reads nothing sets were removed, so contract 1 is still accepted, unchanged.

    The shipped catalog is the authority: a revision built at contract 1 verifies against it, and its old
    runtime package finds every variable it reads either still supplied or defaulted (plain HTTP, no password).
    """
    from olf.common.runtime_contract import runtime_contract_at

    shipped = runtime_contract_at(_DISTRIBUTION_ROOT)
    assert shipped is not None
    store, revision = _contract_revision(external_project, tmp_path, contract=1)

    verified = project_revision.verify(
        store, revision, running_distribution_version="0.5.1-alpha.9", running_contract=shipped
    )

    assert verified.runtime_contract_version == 1
    assert shipped.accepts_version(1)


def test_a_revision_for_a_contract_outside_the_accepted_range_is_refused_with_the_remedy(
    external_project: Path, tmp_path: Path
) -> None:
    store, revision = _contract_revision(external_project, tmp_path, contract=1)

    with pytest.raises(project_revision.ProjectRevisionError) as raised:
        project_revision.verify(
            store,
            revision,
            running_distribution_version="0.4.0-alpha.1",
            running_contract=RuntimeContract(version=3, accepts=(2, 3)),
        )

    message = str(raised.value)
    assert "contract 1" in message and "2, 3" in message and "0.4.0-alpha.1" in message
    assert "Rebuild" in message


def test_a_revision_without_a_contract_version_still_needs_the_exact_distribution(
    external_project: Path, tmp_path: Path
) -> None:
    manifest = _build(external_project)
    store = FilesystemRevisionStore(tmp_path / "store")
    project_revision.publish(store, manifest, _spec(external_project))
    contract = RuntimeContract(version=1, accepts=(1,))

    project_revision.verify(
        store, manifest.revision, running_distribution_version=_DISTRIBUTION_VERSION, running_contract=contract
    )
    with pytest.raises(project_revision.ProjectRevisionError, match="incompatible"):
        project_revision.verify(
            store, manifest.revision, running_distribution_version="0.2.1-alpha.1", running_contract=contract
        )


def test_the_contract_version_is_bound_into_the_revision_digest(external_project: Path, tmp_path: Path) -> None:
    first = _contract_revision(external_project, tmp_path / "a", contract=1)[1]
    second = _contract_revision(external_project, tmp_path / "b", contract=2)[1]

    assert first != second


def test_a_sidecar_edited_to_claim_another_contract_version_is_rejected(external_project: Path, tmp_path: Path) -> None:
    store, revision = _contract_revision(external_project, tmp_path, contract=1)
    sidecar = project_revision.sidecar_key(revision)
    payload = json.loads(store.read(sidecar))
    payload["runtime_contract_version"] = 2
    store.write(sidecar, json.dumps(payload).encode(), content_type="application/json")

    with pytest.raises(project_revision.ProjectRevisionError, match="runtime_contract_version"):
        project_revision.inspect(store, revision)


def test_inspect_rejects_a_sidecar_declaring_a_different_revision(external_project: Path, tmp_path: Path) -> None:
    manifest = _build(external_project)
    store = FilesystemRevisionStore(tmp_path / "store")
    other_revision = "sha256:" + ("1" if manifest.revision[-1] != "1" else "2") * 64
    store.write(
        project_revision.sidecar_key(other_revision),
        manifest.to_json().encode("utf-8"),
        content_type="application/json",
    )

    with pytest.raises(project_revision.ProjectRevisionError, match="not requested"):
        project_revision.inspect(store, other_revision)


def test_validate_rejects_a_top_level_image_field_that_drifted_from_its_component(
    external_project: Path,
) -> None:
    manifest = _build(external_project)
    tampered = project_revision.ProjectRevisionManifest(
        project_name=manifest.project_name,
        distribution_version=manifest.distribution_version,
        project_code_image="ghcr.io/openlakeforge/openlakeforge-project-code@sha256:" + "9" * 64,
        components=manifest.components,
        revision=manifest.revision,
    )

    with pytest.raises(project_revision.ProjectRevisionError, match="does not match the manifest's image"):
        project_revision.ProjectRevisionManifest.from_json(tampered.to_json())


def test_validate_rejects_a_top_level_distribution_field_that_drifted_from_its_component(
    external_project: Path,
) -> None:
    manifest = _build(external_project)
    tampered = project_revision.ProjectRevisionManifest(
        project_name=manifest.project_name,
        distribution_version="9.9.9-alpha.1",
        project_code_image=manifest.project_code_image,
        components=manifest.components,
        revision=manifest.revision,
    )

    with pytest.raises(project_revision.ProjectRevisionError, match="does not match the manifest's distribution"):
        project_revision.ProjectRevisionManifest.from_json(tampered.to_json())


def test_build_rejects_a_component_file_containing_a_stage_bound_value(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    descriptor.write_text(descriptor.read_text() + "\n# s3://leaked-ops-bucket/floe/reports\n")

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_publish_fails_closed_when_a_source_file_changes_after_build(external_project: Path, tmp_path: Path) -> None:
    manifest = _build(external_project)
    store = FilesystemRevisionStore(tmp_path / "store")

    descriptor = external_project / "lakehouse_code/governance.yml"
    descriptor.write_text(descriptor.read_text() + "\n# drifted after build, before publish\n")

    with pytest.raises(project_revision.ProjectRevisionError, match="changed on disk since the revision was built"):
        project_revision.publish(store, manifest, _spec(external_project))

    # Nothing under this revision's prefix should be readable -- publish must
    # not have written the drifted bytes under a sidecar that still claims
    # the original digest.
    assert store.read(project_revision.sidecar_key(manifest.revision)) is None


def test_resolve_image_digest_rejects_a_local_config_id_without_a_repo_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from olf.common.tooling import toolkit as toolkit_module
    from olf.common.tooling.process import CommandResult

    class _FakeDocker:
        def image_inspect(self, image: str, *, check: bool = False) -> CommandResult:
            import json as _json

            payload = _json.dumps([{"Id": "sha256:" + "0" * 64, "RepoDigests": []}])
            return CommandResult(argv=("docker",), returncode=0, stdout=payload, stderr="", duration_seconds=0.0)

    class _FakeToolkit:
        docker = _FakeDocker()

    monkeypatch.setattr(toolkit_module.Toolkit, "default", classmethod(lambda cls: _FakeToolkit()))

    with pytest.raises(project_revision.ProjectRevisionError, match="no registry digest"):
        project_revision.resolve_image_digest("ghcr.io/openlakeforge/openlakeforge-project-code:local")


def test_validate_rejects_duplicate_component_names(external_project: Path) -> None:
    manifest = _build(external_project)
    image_component = manifest.component("image")
    assert image_component is not None
    forged_image = "ghcr.io/openlakeforge/openlakeforge-project-code@sha256:" + "5" * 64
    tampered = project_revision.ProjectRevisionManifest(
        project_name=manifest.project_name,
        distribution_version=manifest.distribution_version,
        project_code_image=forged_image,
        # Two "image" components: a forged one matching the top-level field
        # (first, read by component()) and the original (last, read by the
        # digest aggregation) -- this must be rejected outright rather than
        # silently picking one or the other.
        components=(
            project_revision.ComponentEntries("image", {"project-code": forged_image}),
            *manifest.components,
        ),
        revision=manifest.revision,
    )

    with pytest.raises(project_revision.ProjectRevisionError, match="duplicate component name"):
        project_revision.ProjectRevisionManifest.from_json(tampered.to_json())


def test_build_does_not_reject_a_referenced_secret_name_or_env_var_name(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(
        original
        + "\n# references only, not values: AWS_REGION, AWS_SECRET_ACCESS_KEY, secret_name: seaweedfs-s3-creds\n"
    )

    manifest = _build(external_project)  # must not raise

    assert manifest.revision.startswith("sha256:")


def test_build_does_not_reject_a_legitimate_external_https_reference(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + "\n# see https://example.com/docs for background\n")

    manifest = _build(external_project)  # must not raise

    assert manifest.revision.startswith("sha256:")


def test_build_rejects_an_in_cluster_http_endpoint(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + "\n# http://seaweedfs-s3:8333\n")

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_build_rejects_a_concrete_aws_access_key_id(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + "\n# AKIAABCDEFGHIJKLMNOP\n")

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_build_rejects_a_concrete_credential_assignment(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + "\n# password: production-password\n")

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_build_rejects_a_concrete_api_token_assignment(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + '\n# api_token = "sk-abc123XYZ456"\n')

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_build_still_allows_secret_and_client_secret_key_references(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(
        original + "\n# references, not assignments: secret_name: seaweedfs-s3-creds, "
        "secretRef: polaris-floe-creds, client_secret_key: POLARIS_FLOE_CLIENT_SECRET\n"
    )

    manifest = _build(external_project)  # must not raise

    assert manifest.revision.startswith("sha256:")


def test_validate_rejects_a_self_consistent_sidecar_with_a_mutable_image(external_project: Path) -> None:
    manifest = _build(external_project)
    mutable_image = "ghcr.io/openlakeforge/openlakeforge-project-code:latest"
    image_entries = dict(manifest.component("image").entries)
    image_entries["project-code"] = mutable_image
    components = tuple(
        project_revision.ComponentEntries("image", image_entries) if c.name == "image" else c
        for c in manifest.components
    )
    tampered = project_revision.ProjectRevisionManifest(
        project_name=manifest.project_name,
        distribution_version=manifest.distribution_version,
        project_code_image=mutable_image,
        components=components,
        revision=project_revision.aggregate_components(components),
    )

    with pytest.raises(project_revision.ProjectRevisionError, match="not digest-pinned"):
        project_revision.ProjectRevisionManifest.from_json(tampered.to_json())


def test_dbt_component_excludes_local_artifacts(external_project: Path) -> None:
    dbt_root = external_project / "lakehouse_code/gold"
    (dbt_root / "logs").mkdir(parents=True, exist_ok=True)
    (dbt_root / "logs/dbt.log").write_text("http://seaweedfs-s3:8333 would trip the scanner if included\n")
    (dbt_root / ".user.yml").write_text("id: local-only\n")
    (dbt_root / "package-lock.yml").write_text("packages: []\n")
    (dbt_root / "profiles.yml").write_text("demo:\n  outputs:\n    dev:\n      host: http://trino:8080\n")
    (dbt_root / "target").mkdir(exist_ok=True)
    (dbt_root / "target/manifest.json").write_text('{"database": "lakehouse_dev"}\n')

    manifest = _build(external_project)  # must not raise, and must not include the local artifacts

    dbt_keys = manifest.component("dbt").entries
    assert not any("logs/" in key for key in dbt_keys)
    assert not any(key.endswith(".user.yml") for key in dbt_keys)
    assert not any(key.endswith("package-lock.yml") for key in dbt_keys)
    assert not any(key.endswith("profiles.yml") for key in dbt_keys)
    assert not any("target/" in key for key in dbt_keys)


def test_a_stage_profile_does_not_change_the_revision(external_project: Path) -> None:
    dbt_root = external_project / "lakehouse_code/gold"
    before = _build(external_project).revision

    (dbt_root / "profiles.yml").write_text("order_revenue:\n  outputs:\n    prod:\n      database: lakehouse_prod\n")
    with_prod_profile = _build(external_project).revision
    (dbt_root / "profiles.yml").write_text("order_revenue:\n  outputs:\n    dev:\n      database: lakehouse_dev\n")

    assert before == with_prod_profile == _build(external_project).revision


def test_dbt_local_artifacts_do_not_change_the_revision(external_project: Path) -> None:
    before = _build(external_project).revision

    dbt_root = external_project / "lakehouse_code/gold"
    (dbt_root / "logs").mkdir(parents=True, exist_ok=True)
    (dbt_root / "logs/dbt.log").write_text("ran locally\n")
    (dbt_root / "package-lock.yml").write_text("packages: []\n")

    after = _build(external_project).revision

    assert before == after


@pytest.mark.parametrize(
    "relative_path",
    [
        "lakehouse_code/silver/sales/contracts/orders.yml",
        "lakehouse_code/silver/sales/domain.yml",
        "lakehouse_code/silver/sources.yml",
    ],
)
def test_editing_any_file_floe_reads_moves_the_revision(external_project: Path, relative_path: str) -> None:
    """Floe loads the project file, `sources.yml`, each `domain.yml`, and the entities its `entities` glob names."""
    before = _build(external_project).revision
    path = external_project / relative_path
    path.write_text(path.read_text() + "# edited\n")

    assert _build(external_project).revision != before


def test_build_allows_python_environment_lookups(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + '\n# token = os.environ["API_TOKEN"]\n# password = os.getenv("DB_PASSWORD")\n')

    manifest = _build(external_project)  # must not raise

    assert manifest.revision.startswith("sha256:")


def test_build_allows_shell_style_env_substitution(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + "\n# password: ${DB_PASSWORD}\n")

    manifest = _build(external_project)  # must not raise

    assert manifest.revision.startswith("sha256:")


def test_build_rejects_a_quoted_json_style_credential_assignment(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + '\n# "password": "production-password"\n')

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_build_rejects_a_symlinked_component_file(external_project: Path, tmp_path: Path) -> None:
    outside_secret = tmp_path / "outside-the-project" / "host-secret.txt"
    outside_secret.parent.mkdir(parents=True)
    outside_secret.write_text("not part of any tracked project\n")

    descriptor = external_project / "lakehouse_code/bronze/crm/dlt/crm.py"
    descriptor.unlink()
    descriptor.symlink_to(outside_secret)

    with pytest.raises(project_revision.ProjectRevisionError, match="symlink"):
        _build(external_project)


def test_build_rejects_a_path_escaping_the_project_root_via_a_symlinked_directory(
    external_project: Path, tmp_path: Path
) -> None:
    import shutil

    # rglob does not recurse into a symlink it *encounters while walking* --
    # confirmed separately -- so the leak vector is specifically a component
    # *root itself* being a symlink: `_walk_files`'s `root.is_dir()` follows
    # it, and `root.rglob("*")` then happily enumerates the target's real
    # files. Reproduce that: keep dbt_project.yml etc. present (so
    # validate_project still passes) by copying the real dbt dir out, then
    # replace it with a symlink to the copy.
    outside_dir = tmp_path / "outside-the-project" / "dbt"
    dbt_root = external_project / "lakehouse_code/gold"
    shutil.copytree(dbt_root, outside_dir)
    (outside_dir / "host-file.sql").write_text("select 1\n")
    shutil.rmtree(dbt_root)
    dbt_root.symlink_to(outside_dir)

    with pytest.raises(project_revision.ProjectRevisionError, match="symlink|outside the project root"):
        _build(external_project)


def test_inspect_rejects_a_sidecar_with_a_null_components_field(tmp_path: Path) -> None:
    store = FilesystemRevisionStore(tmp_path / "store")
    revision = "sha256:" + "7" * 64
    store.write(
        project_revision.sidecar_key(revision),
        (
            '{"apiVersion": "openlakeforge.io/v1alpha1", "kind": "ProjectRevision", '
            '"schema_version": 1, "project_name": "demo", "distribution_version": "0.0.0", '
            '"project_code_image": "repo@sha256:' + "a" * 64 + '", "components": null, '
            '"revision": "' + revision + '"}'
        ).encode("utf-8"),
        content_type="application/json",
    )

    with pytest.raises(project_revision.ProjectRevisionError, match="must be an array"):
        project_revision.inspect(store, revision)


def test_validate_rejects_a_sidecar_missing_required_components(external_project: Path) -> None:
    manifest = _build(external_project)
    kept = tuple(c for c in manifest.components if c.name in {"image", "distribution"})
    tampered = project_revision.ProjectRevisionManifest(
        project_name=manifest.project_name,
        distribution_version=manifest.distribution_version,
        project_code_image=manifest.project_code_image,
        components=kept,
        revision=project_revision.aggregate_components(kept),
    )

    with pytest.raises(project_revision.ProjectRevisionError, match="missing required component"):
        project_revision.ProjectRevisionManifest.from_json(tampered.to_json())


def test_validate_rejects_a_sidecar_with_an_unknown_component_name(external_project: Path) -> None:
    manifest = _build(external_project)
    components = (*manifest.components, project_revision.ComponentEntries("mystery", {"a": "0" * 64}))
    tampered = project_revision.ProjectRevisionManifest(
        project_name=manifest.project_name,
        distribution_version=manifest.distribution_version,
        project_code_image=manifest.project_code_image,
        components=components,
        revision=project_revision.aggregate_components(components),
    )

    with pytest.raises(project_revision.ProjectRevisionError, match="unknown component"):
        project_revision.ProjectRevisionManifest.from_json(tampered.to_json())


def test_resolve_image_digest_selects_the_repo_digest_matching_the_requested_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from olf.common.tooling import toolkit as toolkit_module
    from olf.common.tooling.process import CommandResult

    wrong_repo_digest = "docker.io/someone-else/project-code@sha256:" + "1" * 64
    right_repo_digest = "ghcr.io/openlakeforge/openlakeforge-project-code@sha256:" + "2" * 64

    class _FakeDocker:
        def image_inspect(self, image: str, *, check: bool = False) -> CommandResult:
            import json as _json

            payload = _json.dumps([{"Id": "sha256:" + "0" * 64, "RepoDigests": [wrong_repo_digest, right_repo_digest]}])
            return CommandResult(argv=("docker",), returncode=0, stdout=payload, stderr="", duration_seconds=0.0)

    class _FakeToolkit:
        docker = _FakeDocker()

    monkeypatch.setattr(toolkit_module.Toolkit, "default", classmethod(lambda cls: _FakeToolkit()))

    resolved = project_revision.resolve_image_digest("ghcr.io/openlakeforge/openlakeforge-project-code:local")

    assert resolved == right_repo_digest


def test_resolve_image_digest_fails_when_no_repo_digest_matches_the_requested_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from olf.common.tooling import toolkit as toolkit_module
    from olf.common.tooling.process import CommandResult

    class _FakeDocker:
        def image_inspect(self, image: str, *, check: bool = False) -> CommandResult:
            import json as _json

            payload = _json.dumps(
                [
                    {
                        "Id": "sha256:" + "0" * 64,
                        "RepoDigests": ["docker.io/someone-else/project-code@sha256:" + "1" * 64],
                    }
                ]
            )
            return CommandResult(argv=("docker",), returncode=0, stdout=payload, stderr="", duration_seconds=0.0)

    class _FakeToolkit:
        docker = _FakeDocker()

    monkeypatch.setattr(toolkit_module.Toolkit, "default", classmethod(lambda cls: _FakeToolkit()))

    with pytest.raises(project_revision.ProjectRevisionError, match="no registry digest"):
        project_revision.resolve_image_digest("ghcr.io/openlakeforge/openlakeforge-project-code:local")


def test_build_rejects_a_default_argument_smuggled_into_an_env_lookup(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + '\n# token: os.getenv("API_TOKEN", "sk-live-abc123XYZ")\n')

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_build_rejects_a_default_argument_smuggled_into_a_dotted_env_lookup(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + '\n# password = os.environ.get("DB_PASSWORD", "changeme123")\n')

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_build_rejects_a_default_smuggled_into_shell_style_substitution(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(original + "\n# password: ${DB_PASSWORD:-hunter2changeme}\n")

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_build_still_allows_a_bare_env_lookup_with_no_default(external_project: Path) -> None:
    descriptor = external_project / "lakehouse_code/governance.yml"
    original = descriptor.read_text()
    descriptor.write_text(
        original
        + '\n# token: os.getenv("API_TOKEN")\n'
        + '# password = os.environ.get("DB_PASSWORD")\n'
        + "# password: ${DB_PASSWORD}\n"
    )

    manifest = _build(external_project)  # must not raise

    assert manifest.revision.startswith("sha256:")


_RNACENTRAL_PASSTHROUGH = """

def _engine(*, host: str, port: int, database: str, username: str, password: str) -> object:
    return dict(username=username, password=password, host=host)


def rnacentral(password: str = dlt.secrets.value, token=None):
    client.token = self.token
    return _engine(host="db", port=5432, database="rna", username="reader", password=password)
"""


def test_build_allows_a_python_secret_passthrough(external_project: Path) -> None:
    """A dlt connector forwards a secret it read through `dlt.secrets.value`; names are not values."""
    connector = external_project / "lakehouse_code/bronze/crm/dlt/crm.py"
    connector.write_text(connector.read_text() + _RNACENTRAL_PASSTHROUGH)

    manifest = _build(external_project)  # must not raise

    assert manifest.revision.startswith("sha256:")


@pytest.mark.parametrize(
    "line",
    [
        'password = "hunter22"',
        "engine(password='hunter22')",
        'token = f"sk-live-{suffix}"',
        'config = {"password": "production-password"}',
        'password = os.getenv("DB_PASSWORD", "changeme123")',
    ],
)
def test_build_still_rejects_a_python_credential_literal(external_project: Path, line: str) -> None:
    connector = external_project / "lakehouse_code/bronze/crm/dlt/crm.py"
    connector.write_text(connector.read_text() + f"\n{line}\n")

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


@pytest.mark.parametrize("line", ["password: hunter22", "token: production-token"])
def test_build_still_rejects_an_unquoted_yaml_credential(external_project: Path, line: str) -> None:
    """Only Python reads an unquoted name as a reference; in YAML it is the literal value."""
    descriptor = external_project / "lakehouse_code/governance.yml"
    descriptor.write_text(descriptor.read_text() + f"\n# {line}\n")

    with pytest.raises(project_revision.ProjectRevisionError, match="stage-bound value"):
        _build(external_project)


def test_registry_host_only_matches_provider_native_registries() -> None:
    """A revision may live outside the provider's registry; logging in there would fail."""
    from olf.infra.deployment.activation import _registry_host

    ecr = "883553345052.dkr.ecr.eu-west-3.amazonaws.com/openlakeforge/project-code"
    assert _registry_host(ecr) == "883553345052.dkr.ecr.eu-west-3.amazonaws.com"
    assert _registry_host("ghcr.io/example/project-code") == "ghcr.io"
    assert _registry_host("localhost:5001/project-code") == "localhost:5001"
    # Docker Hub short form carries no host segment.
    assert _registry_host("openlakeforge/project-code") == ""
    assert _registry_host(ecr) != _registry_host("ghcr.io/example/project-code")


def test_ambient_registry_env_restores_the_callers_docker_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """A private GHCR pull can only use credentials `docker login` wrote to the caller's config."""
    from olf.common.tooling.docker import ambient_registry_env

    scoped = {"DOCKER_CONFIG": "/work/.tmp/docker/local", "AWS_REGION": "eu-west-3"}

    monkeypatch.setenv("DOCKER_CONFIG", "/home/dev/.docker")
    assert ambient_registry_env(scoped)["DOCKER_CONFIG"] == "/home/dev/.docker"

    # With no ambient override, Docker's own default (~/.docker) must apply,
    # which means removing the scoped value rather than keeping it.
    monkeypatch.delenv("DOCKER_CONFIG", raising=False)
    resolved = ambient_registry_env(scoped)
    assert "DOCKER_CONFIG" not in resolved
    assert resolved["AWS_REGION"] == "eu-west-3"


def test_build_rejects_a_report_bundle_with_a_dangling_identity(external_project: Path) -> None:
    chart = next((external_project / "lakehouse_code/dashboards/superset").glob("*/charts/*.yaml"))
    chart.unlink()

    with pytest.raises(project_revision.ProjectRevisionError, match="not promotable"):
        _build(external_project)


_LOCAL_IMAGE = f"{project_revision.LOCAL_IMAGE_REPOSITORY}@sha256:" + "c" * 64


def _local_revision(root: Path) -> project_revision.ProjectRevisionManifest:
    return project_revision.build_project_revision(
        _spec(root), image=_LOCAL_IMAGE, distribution_version=_DISTRIBUTION_VERSION
    )


def test_a_revision_can_pin_a_local_only_image(external_project: Path) -> None:
    manifest = _local_revision(external_project)

    parsed = project_revision.ProjectRevisionManifest.from_json(manifest.to_json())

    assert parsed == manifest
    assert json.loads(manifest.to_json())["schema_version"] == 2
    assert project_revision.is_local_image(parsed.project_code_image)
    assert not project_revision.is_local_image(_DIGEST_IMAGE)


def test_a_schema_1_manifest_may_not_name_a_local_image(external_project: Path) -> None:
    payload = json.loads(_local_revision(external_project).to_json())
    payload["schema_version"] = 1

    with pytest.raises(project_revision.ProjectRevisionError, match="needs schema_version 2"):
        project_revision.ProjectRevisionManifest.from_json(json.dumps(payload))


def test_a_schema_1_manifest_still_loads(external_project: Path) -> None:
    payload = json.loads(_build(external_project).to_json())
    payload["schema_version"] = 1

    parsed = project_revision.ProjectRevisionManifest.from_json(json.dumps(payload))

    assert parsed.schema_version == 1
    assert json.loads(parsed.to_json())["schema_version"] == 1


def test_an_unknown_schema_version_is_refused(external_project: Path) -> None:
    payload = json.loads(_build(external_project).to_json())
    payload["schema_version"] = 4

    with pytest.raises(project_revision.ProjectRevisionError, match="unsupported .* schema_version"):
        project_revision.ProjectRevisionManifest.from_json(json.dumps(payload))


def test_glossaries_are_frozen_with_the_descriptors_and_change_the_revision(external_project: Path) -> None:
    before = _build(external_project)
    glossary = external_project / "lakehouse_code" / "glossaries" / "sales.yml"
    glossary.write_text(glossary.read_text().replace("Shared commercial", "Agreed commercial"), encoding="utf-8")
    after = _build(external_project)

    descriptors = after.component("descriptors")
    assert descriptors is not None
    assert "lakehouse_code/glossaries/sales.yml" in descriptors.entries
    assert before.revision != after.revision


def test_jobs_yml_is_part_of_the_descriptors_component_only_when_the_project_has_one(external_project: Path) -> None:
    jobs = external_project / "lakehouse_code" / "jobs.yml"
    jobs.unlink(missing_ok=True)
    without = _build(external_project)
    jobs.write_text("apiVersion: openlakeforge.io/v1beta1\nkind: JobProfiles\n")
    with_jobs = _build(external_project)

    descriptors_without = without.component("descriptors")
    descriptors_with = with_jobs.component("descriptors")
    assert descriptors_without is not None and descriptors_with is not None
    assert not any(key.endswith("jobs.yml") for key in descriptors_without.entries)
    assert "lakehouse_code/jobs.yml" in descriptors_with.entries
    assert without.revision != with_jobs.revision
