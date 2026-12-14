from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from _tooling_support import RecordedCall, RecordingRunner

from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.profile import Provider, Size, resolve_topology, validate_deployment_profile
from olf.common.tooling.docker import Docker
from olf.common.tooling.helm import Helm
from olf.common.tooling.kind import Kind
from olf.common.tooling.kubectl import Kubectl
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.terraform import Terraform
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.storage_resize import (
    grow_seaweedfs_volumes,
    plan_storage_resize,
    require_storage_class,
)

SIZES_FILE = Path(__file__).parents[4] / "release/storage-sizes.yaml"

# A deployment applied at `small`: the claims the chart names, at the sizes the release file gives that row.
_MASTER = "data-olf-system-seaweedfs-master-0"
_FILER = "data-filer-seaweedfs-filer-0"
_VOLUME = "data1-seaweedfs-volume-0"
_SMALL = {_MASTER: "1Gi", _FILER: "5Gi", _VOLUME: "20Gi"}
_LARGE = {_MASTER: "5Gi", _FILER: "50Gi", _VOLUME: "2Ti"}


class _Cluster(RecordingRunner):
    """The slice of a cluster a resize reads: its PVCs, StorageClasses and SeaweedFS StatefulSets. Everything else
    answers empty. Each StatefulSet's claim template carries its claim's size unless `templates` says otherwise."""

    def __init__(
        self,
        claims: dict[str, str],
        *,
        classes: dict[str, bool],
        claim_class: str | None = "standard",
        template_class: str | None = None,
        templates: dict[str, str] | None = None,
        nodes: int = 1,
        provisioner: str = "rancher.io/local-path",
    ) -> None:
        super().__init__()
        self.nodes = nodes
        self.provisioner = provisioner
        self.claims = claims
        self.classes = classes
        self.claim_class = claim_class
        self.template_class = template_class
        self.templates = (
            templates
            if templates is not None
            else {
                "seaweedfs-" + name.rsplit("-seaweedfs-", 1)[1].rsplit("-", 1)[0]: size for name, size in claims.items()
            }
        )

    def run(self, command, **kwargs):  # type: ignore[no-untyped-def,override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        verb = argv[argv.index("get") + 1] if "get" in argv else ""
        if verb == "pvc":
            items = [
                {
                    "metadata": {"name": name},
                    "spec": {
                        "resources": {"requests": {"storage": size}},
                        **({"storageClassName": self.claim_class} if self.claim_class else {}),
                    },
                }
                for name, size in self.claims.items()
            ]
            other = {
                "metadata": {"name": "data-postgresql-0"},
                "spec": {
                    "resources": {"requests": {"storage": "5G"}},
                    **({"storageClassName": self.claim_class} if self.claim_class else {}),
                },
            }
            items.append(other)
            return _ok(json.dumps({"items": items}))
        if verb == "storageclass":
            default = {"storageclass.kubernetes.io/is-default-class": "true"}
            items = [
                {
                    "metadata": {"name": name, "annotations": default if name == "standard" else {}},
                    "provisioner": self.provisioner,
                    **({"allowVolumeExpansion": True} if expandable else {}),
                }
                for name, expandable in self.classes.items()
            ]
            return _ok(json.dumps({"items": items}))
        if verb == "nodes":
            return _ok(json.dumps({"items": [{"metadata": {"name": f"node-{n}"}} for n in range(self.nodes)]}))
        if verb == "statefulset":
            items = [
                {
                    "metadata": {"name": name},
                    "spec": {"volumeClaimTemplates": [{"spec": self._template(size)}]},
                }
                for name, size in self.templates.items()
            ]
            return _ok(json.dumps({"items": items}))
        return _ok()

    def _template(self, size: str) -> dict:
        return {
            "resources": {"requests": {"storage": size}},
            **({"storageClassName": self.template_class} if self.template_class else {}),
        }

    def mutations(self) -> list[list[str]]:
        return [call.argv for call in self.calls if {"patch", "delete", "apply", "replace"} & set(call.argv)]


def _ok(stdout: str = "") -> CommandResult:
    return CommandResult(argv=(), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)


def _config(tmp_path: Path, size: Size, storage_class: str | None = None) -> LocalDeploymentConfig:
    (tmp_path / "release").mkdir(exist_ok=True)
    shutil.copy(SIZES_FILE, tmp_path / "release/storage-sizes.yaml")
    # The parser takes the field on onprem only; the check reads it from the topology whatever the provider.
    topology = resolve_topology(
        replace(
            validate_deployment_profile(
                {
                    "apiVersion": "openlakeforge.io/v1beta1",
                    "kind": "DeploymentProfile",
                    "metadata": {"name": "acme-data"},
                    "spec": {
                        "provider": {"type": "local"},
                        "preset": "slim",
                        "stages": {"dev": {"enabled": True}},
                        "storage": {"size": size.value},
                    },
                }
            ),
            storage_class=storage_class,
        )
    )
    context = DeploymentContext.local(repo_root=tmp_path, profile=Profile.SLIM, topology=topology)
    return LocalDeploymentConfig.from_environment({}, context=context)


def _toolkit(runner: RecordingRunner) -> Toolkit:
    tools = ("terraform", "docker", "kind", "kubectl", "helm")
    resolver = PathExecutableResolver(overrides={tool: Path(tool) for tool in tools})
    return Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )


def _plan(config: LocalDeploymentConfig, cluster: _Cluster):  # type: ignore[no-untyped-def]
    return plan_storage_resize(config, _toolkit(cluster), kube_context="kind-test", env={})


def test_a_first_install_has_nothing_to_resize(tmp_path: Path) -> None:
    config = _config(tmp_path, Size.LARGE)

    assert _plan(config, _Cluster({}, classes={"standard": False})) == ()


def test_the_size_already_applied_changes_nothing(tmp_path: Path) -> None:
    cluster = _Cluster(_SMALL, classes={"standard": False})

    assert _plan(_config(tmp_path, Size.SMALL), cluster) == ()
    assert cluster.mutations() == []


def test_growing_where_the_storage_class_expands_names_every_volume_that_changes(tmp_path: Path) -> None:
    growth = _plan(_config(tmp_path, Size.MEDIUM), _Cluster(_SMALL, classes={"standard": True}))

    assert {step.pvc: (step.current, step.target) for step in growth} == {
        _MASTER: ("1Gi", "2Gi"),
        _FILER: ("5Gi", "20Gi"),
        _VOLUME: ("20Gi", "300Gi"),
    }


def test_growing_patches_each_claim_and_releases_the_statefulsets_without_deleting_any_volume(tmp_path: Path) -> None:
    cluster = _Cluster(_SMALL, classes={"standard": True})

    grow_seaweedfs_volumes(_config(tmp_path, Size.MEDIUM), _toolkit(cluster), kube_context="kind-test", env={})

    patches = {
        argv[argv.index("patch") + 2]: argv[argv.index("-p") + 1] for argv in cluster.mutations() if "patch" in argv
    }
    assert patches[_VOLUME] == '{"spec": {"resources": {"requests": {"storage": "300Gi"}}}}'
    assert len(patches) == 3
    deletions = [argv for argv in cluster.mutations() if "delete" in argv]
    assert sorted(argv[argv.index("delete") + 2] for argv in deletions) == [
        "seaweedfs-filer",
        "seaweedfs-master",
        "seaweedfs-volume",
    ]
    assert all(argv[argv.index("delete") + 1] == "statefulset" and "--cascade=orphan" in argv for argv in deletions)


def test_a_retry_after_a_partial_run_grows_only_what_is_still_small(tmp_path: Path) -> None:
    claims = {**_SMALL, _VOLUME: "300Gi"}

    growth = _plan(_config(tmp_path, Size.MEDIUM), _Cluster(claims, classes={"standard": True}))

    assert {step.pvc for step in growth} == {_MASTER, _FILER}


def test_a_retry_after_the_claims_grew_still_releases_the_statefulsets_left_behind(tmp_path: Path) -> None:
    """The last run patched every claim and stopped before deleting the StatefulSets: their templates still say
    `small`, and the Helm upgrade cannot change them in place."""
    medium = {_MASTER: "2Gi", _FILER: "20Gi", _VOLUME: "300Gi"}
    stale = {"seaweedfs-master": "1Gi", "seaweedfs-filer": "5Gi", "seaweedfs-volume": "20Gi"}
    cluster = _Cluster(medium, classes={"standard": True}, templates=stale)

    grow_seaweedfs_volumes(_config(tmp_path, Size.MEDIUM), _toolkit(cluster), kube_context="kind-test", env={})

    assert not [argv for argv in cluster.mutations() if "patch" in argv]
    deletions = sorted(argv[argv.index("delete") + 2] for argv in cluster.mutations() if "delete" in argv)
    assert deletions == ["seaweedfs-filer", "seaweedfs-master", "seaweedfs-volume"]


def test_growing_to_the_size_already_applied_touches_nothing(tmp_path: Path) -> None:
    cluster = _Cluster(_SMALL, classes={"standard": False})

    grow_seaweedfs_volumes(_config(tmp_path, Size.SMALL), _toolkit(cluster), kube_context="kind-test", env={})

    assert cluster.mutations() == []


def test_growing_where_the_storage_class_cannot_expand_is_refused_before_any_mutation(tmp_path: Path) -> None:
    cluster = _Cluster(_SMALL, classes={"standard": False})
    config = _config(tmp_path, Size.MEDIUM)

    with pytest.raises(DeploymentPreconditionError, match=r"StorageClass 'standard'.*allowVolumeExpansion") as refused:
        grow_seaweedfs_volumes(config, _toolkit(cluster), kube_context="kind-test", env={})

    assert "docs/reference/deployment-profile.md#changing-the-storage-size" in str(refused.value)
    assert cluster.mutations() == []


def test_a_claim_without_a_class_is_judged_by_the_clusters_default(tmp_path: Path) -> None:
    refusing = _Cluster(_SMALL, classes={"standard": False, "fast": True}, claim_class=None)
    allowed = _Cluster(_SMALL, classes={"standard": True}, claim_class=None)

    with pytest.raises(DeploymentPreconditionError, match="StorageClass 'standard'"):
        _plan(_config(tmp_path, Size.MEDIUM), refusing)
    assert _plan(_config(tmp_path, Size.MEDIUM), allowed)


def test_a_class_that_no_longer_exists_cannot_be_assumed_to_expand(tmp_path: Path) -> None:
    with pytest.raises(DeploymentPreconditionError, match="StorageClass 'gone'"):
        _plan(_config(tmp_path, Size.MEDIUM), _Cluster(_SMALL, classes={"standard": True}, claim_class="gone"))


@pytest.mark.parametrize("expandable", [True, False])
def test_shrinking_is_always_refused_before_any_mutation(tmp_path: Path, expandable: bool) -> None:
    cluster = _Cluster(_LARGE, classes={"standard": expandable})

    with pytest.raises(DeploymentPreconditionError, match="never shrinks"):
        grow_seaweedfs_volumes(_config(tmp_path, Size.MEDIUM), _toolkit(cluster), kube_context="kind-test", env={})

    assert cluster.mutations() == []


def test_one_refusal_does_not_hide_another(tmp_path: Path) -> None:
    claims = {**_SMALL, _VOLUME: "2Ti"}

    with pytest.raises(DeploymentPreconditionError) as refused:
        _plan(_config(tmp_path, Size.MEDIUM), _Cluster(claims, classes={"standard": False}))

    assert _VOLUME in str(refused.value)
    assert _FILER in str(refused.value)


def test_aws_has_no_volume_to_resize(tmp_path: Path) -> None:
    cluster = _Cluster(_LARGE, classes={})
    aws = SimpleNamespace(context=SimpleNamespace(provider=Provider.AWS))

    assert plan_storage_resize(aws, _toolkit(cluster), kube_context="eks", env={}) == ()  # type: ignore[arg-type]
    assert cluster.calls == []


def test_an_unreadable_cluster_is_not_read_as_having_no_volumes(tmp_path: Path) -> None:
    class _Down(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[no-untyped-def,override]
            return CommandResult(argv=(), returncode=1, stdout="", stderr="connection refused", duration_seconds=0.0)

    with pytest.raises(DeploymentPreconditionError, match="connection refused"):
        plan_storage_resize(_config(tmp_path, Size.SMALL), _toolkit(_Down()), kube_context="kind-test", env={})


def _require(config: LocalDeploymentConfig, cluster: _Cluster) -> None:
    require_storage_class(config, _toolkit(cluster), kube_context="kind-test", env={})


def test_a_named_storage_class_that_is_missing_is_refused_naming_it_and_the_classes_there(tmp_path: Path) -> None:
    cluster = _Cluster({}, classes={"standard": False})

    with pytest.raises(DeploymentPreconditionError, match=r"'olf-test'.*standard.*Nothing was changed"):
        _require(_config(tmp_path, Size.SMALL, "olf-test"), cluster)
    assert cluster.mutations() == []


def test_claims_on_another_class_refuse_a_named_class_and_name_them(tmp_path: Path) -> None:
    cluster = _Cluster(_SMALL, classes={"standard": False, "olf-test": False})

    with pytest.raises(DeploymentPreconditionError) as refusal:
        _require(_config(tmp_path, Size.SMALL, "olf-test"), cluster)
    assert _MASTER in str(refusal.value) and "data-postgresql-0" in str(refusal.value)
    assert cluster.mutations() == []


def test_a_named_class_passes_when_no_claim_exists_or_every_claim_is_on_it(tmp_path: Path) -> None:
    config = _config(tmp_path, Size.SMALL, "olf-test")

    _require(config, _Cluster({}, classes={"olf-test": False}, claim_class="olf-test"))
    _require(config, _Cluster(_SMALL, classes={"olf-test": False}, claim_class="olf-test"))


@pytest.mark.parametrize(
    ("nodes", "provisioner", "warns"),
    [(3, "rancher.io/local-path", True), (1, "rancher.io/local-path", False), (3, "driver.longhorn.io", False)],
)
def test_local_path_on_several_nodes_warns_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nodes: int, provisioner: str, warns: bool
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr("olf.infra.deployment.storage_resize.log.warn", warnings.append)
    cluster = _Cluster({}, classes={"standard": False}, nodes=nodes, provisioner=provisioner)

    _require(_config(tmp_path, Size.SMALL), cluster)

    if warns:
        assert len(warnings) == 1 and "'standard'" in warnings[0] and "Longhorn" in warnings[0]
    else:
        assert warnings == []
    assert cluster.mutations() == []


def _onprem(config: LocalDeploymentConfig) -> LocalDeploymentConfig:
    return LocalDeploymentConfig.from_environment({}, context=replace(config.context, provider=Provider.ONPREM))


def _released(cluster: _Cluster) -> list[str]:
    return sorted(argv[argv.index("delete") + 2] for argv in cluster.mutations() if "delete" in argv)


_STATEFULSETS = ["seaweedfs-filer", "seaweedfs-master", "seaweedfs-volume"]


def test_naming_the_default_class_on_a_default_class_deployment_releases_the_templates_without_refusing(
    tmp_path: Path,
) -> None:
    config = _onprem(_config(tmp_path, Size.SMALL, "standard"))
    cluster = _Cluster(_SMALL, classes={"standard": False})

    _require(config, cluster)
    grow_seaweedfs_volumes(config, _toolkit(cluster), kube_context="kind-test", env={})

    assert _released(cluster) == _STATEFULSETS


def test_removing_the_class_releases_the_templates_when_every_claim_is_on_the_default(tmp_path: Path) -> None:
    config = _onprem(_config(tmp_path, Size.SMALL))
    cluster = _Cluster(_SMALL, classes={"standard": False}, template_class="standard")

    _require(config, cluster)
    grow_seaweedfs_volumes(config, _toolkit(cluster), kube_context="kind-test", env={})

    assert _released(cluster) == _STATEFULSETS


def test_removing_the_class_refuses_while_a_claim_is_on_another_class_and_changes_nothing(tmp_path: Path) -> None:
    config = _onprem(_config(tmp_path, Size.SMALL))
    cluster = _Cluster(_SMALL, classes={"standard": False, "olf-test": False}, claim_class="olf-test")
    cluster.template_class = "olf-test"

    with pytest.raises(DeploymentPreconditionError, match=_MASTER):
        _require(config, cluster)
    assert cluster.mutations() == []


def test_templates_already_on_the_named_class_are_left_alone(tmp_path: Path) -> None:
    config = _onprem(_config(tmp_path, Size.SMALL, "olf-test"))
    cluster = _Cluster(_SMALL, classes={"olf-test": False}, claim_class="olf-test", template_class="olf-test")

    grow_seaweedfs_volumes(config, _toolkit(cluster), kube_context="kind-test", env={})

    assert cluster.mutations() == []


def test_without_a_named_class_only_the_node_list_is_read(tmp_path: Path) -> None:
    cluster = _Cluster(_SMALL, classes={"standard": False})

    _require(_config(tmp_path, Size.SMALL), cluster)

    assert [call.argv[call.argv.index("get") + 1] for call in cluster.calls] == ["nodes"]
    assert cluster.mutations() == []
