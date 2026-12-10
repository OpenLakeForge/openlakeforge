from __future__ import annotations

import functools
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.infra.deployment.local import network_canary
from olf.infra.deployment.local.network_canary import (
    PolicyNotEnforcedError,
    _namespace,
    verdict,
    wait_for_default_service_account,
)


class _Pair:
    """A pod pair whose reachability depends on which deny policy is applied and which the cluster enforces."""

    def __init__(
        self,
        *,
        enforces: set[str],
        broken: bool = False,
        late: int = 0,
        lingers: int = 0,
        honours_allow: bool = True,
        allow_lingers: bool = False,
        lag: int = 0,
    ) -> None:
        self.enforces, self.broken, self.late, self.lingers = enforces, broken, late, lingers
        self.honours_allow, self.allow_lingers, self.lag = honours_allow, allow_lingers, lag
        self.applied: set[str] = set()
        self.unprogrammed: dict[str, int] = {}
        self.lingering = 0

    def connects(self) -> bool:
        # A policy applied `lag` probes ago is not programmed yet, so it has no effect on this probe.
        programmed = {name for name in self.applied if self.unprogrammed.get(name, 0) == 0}
        self.unprogrammed = {name: count - 1 for name, count in self.unprogrammed.items() if count > 0}
        if self.broken:
            return False
        if self.lingering > 0:
            self.lingering -= 1
            return False
        if "allow" in programmed and self.honours_allow:
            return True
        if programmed & self.enforces:
            if self.late > 0:
                self.late -= 1
                return True
            return False
        return True

    def _policy(self, name: str):
        def remove() -> None:
            if name in self.enforces:
                self.lingering = self.lingers
            if not (name == "allow" and self.allow_lingers):
                self.applied.discard(name)

        def apply() -> None:
            self.applied.add(name)
            self.unprogrammed[name] = self.lag

        return apply, remove

    def deny(self, direction: str):
        return (direction, *self._policy(direction))

    def run(self) -> None:
        verdict(
            self.connects,
            [self.deny("ingress"), self.deny("egress")],
            (self._policy("ingress"), self._policy("allow")),
            sleep=lambda _: None,
        )


def test_both_directions_blocked_passes() -> None:
    _Pair(enforces={"ingress", "egress"}).run()


def test_policy_that_lands_late_still_passes() -> None:
    _Pair(enforces={"ingress", "egress"}, late=2).run()


def test_policy_that_lingers_after_removal_is_not_inconclusive() -> None:
    _Pair(enforces={"ingress", "egress"}, lingers=2).run()


def test_ingress_enforced_but_not_egress_names_egress() -> None:
    with pytest.raises(PolicyNotEnforcedError, match="does not enforce egress"):
        _Pair(enforces={"ingress"}).run()


def test_nothing_enforced_names_ingress() -> None:
    with pytest.raises(PolicyNotEnforcedError, match="does not enforce ingress"):
        _Pair(enforces=set()).run()


def test_pair_that_never_connects_is_inconclusive() -> None:
    with pytest.raises(PolicyNotEnforcedError, match="inconclusive"):
        _Pair(enforces={"ingress", "egress"}, broken=True).run()


def test_policy_is_removed_even_when_it_fails() -> None:
    pair = _Pair(enforces=set())
    with pytest.raises(PolicyNotEnforcedError):
        pair.run()
    assert not pair.applied


def test_deny_enforced_but_allow_ignored_fails() -> None:
    with pytest.raises(PolicyNotEnforcedError, match="blocks traffic a NetworkPolicy allows"):
        _Pair(enforces={"ingress", "egress"}, honours_allow=False).run()


def test_slow_dataplane_that_ignores_the_allow_still_fails() -> None:
    # Every policy takes effect one probe late, so a probe right after deny and allow sees neither.
    with pytest.raises(PolicyNotEnforcedError, match="blocks traffic a NetworkPolicy allows"):
        _Pair(enforces={"ingress", "egress"}, honours_allow=False, lag=1).run()


def test_slow_dataplane_that_honours_the_allow_passes() -> None:
    _Pair(enforces={"ingress", "egress"}, lag=2).run()


def test_allow_that_outlives_its_removal_fails() -> None:
    with pytest.raises(PolicyNotEnforcedError, match="after its NetworkPolicy allow rule was removed"):
        _Pair(enforces={"ingress", "egress"}, allow_lingers=True).run()


def test_allow_check_removes_its_policies_when_it_fails() -> None:
    pair = _Pair(enforces={"ingress", "egress"}, honours_allow=False)
    with pytest.raises(PolicyNotEnforcedError):
        pair.run()
    assert not pair.applied


def test_failure_no_longer_points_at_calico() -> None:
    with pytest.raises(PolicyNotEnforcedError) as raised:
        _Pair(enforces=set()).run()
    assert "Calico" not in str(raised.value)
    assert "not supported" in str(raised.value)


def _namespace_labels(*, baseline: bool) -> dict[str, str]:
    return yaml.safe_load(_namespace(baseline=baseline))["metadata"]["labels"]


def test_canary_namespace_enforces_baseline_only_on_request() -> None:
    assert _namespace_labels(baseline=True)["pod-security.kubernetes.io/enforce"] == "baseline"
    assert "pod-security.kubernetes.io/enforce" not in _namespace_labels(baseline=False)


class _Stop(Exception):
    pass


class _FakeKubectl:
    """A cluster whose `default` ServiceAccount appears on the second read and which refuses earlier pods."""

    def __init__(self) -> None:
        self.sa_reads = 0
        self.pods_created = False

    def get(self, resource, *, name=None, **kwargs):
        if resource == "serviceaccount":
            self.sa_reads += 1
            return SimpleNamespace(ok=self.sa_reads >= 2, stdout="", stderr="NotFound")
        return SimpleNamespace(ok=False, stdout="", stderr="NotFound")

    def create_from_manifest(self, manifest, **kwargs):
        if "kind: Pod" in manifest:
            assert self.sa_reads >= 2, 'pods "server" is forbidden: serviceaccount "default" not found'
            self.pods_created = True

    def delete(self, *args, **kwargs):
        pass

    def wait(self, *args, **kwargs):
        raise _Stop


def test_pods_are_not_created_until_the_default_service_account_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        network_canary,
        "wait_for_default_service_account",
        functools.partial(network_canary.wait_for_default_service_account, sleep=lambda _: None),
    )
    kubectl = _FakeKubectl()
    config = SimpleNamespace(
        kube_context="ctx",
        paths=SimpleNamespace(kubeconfig_path=None),
        context=SimpleNamespace(
            has_foundation=False, paths=SimpleNamespace(distribution_root=Path(__file__).resolve().parents[4])
        ),
    )

    with pytest.raises(_Stop):  # the readiness wait is as far as the fake goes
        network_canary.require_policy_enforcement(config, SimpleNamespace(kubectl=kubectl), env={})  # type: ignore[arg-type]

    assert kubectl.pods_created


def test_missing_default_service_account_names_the_namespace() -> None:
    with pytest.raises(DeploymentPreconditionError, match="olf-netpol-canary"):
        wait_for_default_service_account(lambda: False, attempts=3, sleep=lambda _: None)


def test_unreadable_service_account_is_reported_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    kubectl = _FakeKubectl()
    kubectl.get = lambda resource, **kw: (
        SimpleNamespace(  # type: ignore[method-assign]
            ok=False, stdout="", stderr="Error from server (Forbidden): serviceaccounts is forbidden"
        )
        if resource == "serviceaccount"
        else SimpleNamespace(ok=False, stdout="", stderr="NotFound")
    )
    config = SimpleNamespace(
        kube_context="ctx",
        paths=SimpleNamespace(kubeconfig_path=None),
        context=SimpleNamespace(
            has_foundation=False, paths=SimpleNamespace(distribution_root=Path(__file__).resolve().parents[4])
        ),
    )

    with pytest.raises(DeploymentPreconditionError, match="Forbidden"):
        network_canary.require_policy_enforcement(config, SimpleNamespace(kubectl=kubectl), env={})  # type: ignore[arg-type]
