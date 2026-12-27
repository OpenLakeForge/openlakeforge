"""`olf check infra`: Terraform roots and pinned local Helm chart renders."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import typer

from olf.common.commands.checks._shared import _root
from olf.common.log import fail
from olf.common.tooling.process import CommandResult
from olf.common.tooling.retry import RetryPolicy
from olf.common.tooling.toolkit import Toolkit

# Chart hosts (archive.apache.org in particular) reset connections often; waits are 5s then 15s.
_PULL_RETRY = RetryPolicy(max_attempts=3, delay_seconds=5, backoff_multiplier=3)


def infra(repo_root: str = typer.Option("", "--repo-root", help="Checkout root to validate.")) -> None:
    """Format/validate Terraform roots and render pinned local Helm charts."""
    root = _root(repo_root)
    tools = Toolkit.default()
    env = {
        "HELM_REPOSITORY_CONFIG": str(root / ".tmp/check-helm/repositories.yaml"),
        "HELM_REPOSITORY_CACHE": str(root / ".tmp/check-helm/cache"),
    }
    roots = (
        "infra/terraform/foundations/local-kind",
        "infra/terraform/foundations/azure-aks",
        "infra/terraform/foundations/aws-eks",
        "infra/terraform/foundations/scaleway-kapsule",
        "infra/terraform/foundations/ovhcloud-mks",
        "infra/terraform/environments/local",
        "infra/terraform/environments/azure-poc",
        "infra/terraform/environments/aws-poc",
        "infra/terraform/environments/s3-cloud",
    )
    terraform = str(tools.resolver.resolve("terraform"))
    tools.runner.run([terraform, "fmt", "-check", "-recursive", str(root / "infra/terraform")], stream_output=True)
    for relative in roots:
        directory = root / relative
        tools.terraform.init(
            directory,
            extra_args=("-backend=false", "-input=false", "-lockfile=readonly"),
            env=env,
        )
        tools.runner.run([terraform, f"-chdir={directory}", "validate"], env=env, stream_output=True)
        # A root's own tests plan it with mocked providers (no cluster); the init above is the one they use.
        if (directory / "tests").is_dir():
            tools.runner.run([terraform, f"-chdir={directory}", "test"], env=env, stream_output=True)
    module_tests = (root / "infra/terraform/modules").glob("**/tests/*.tftest.hcl")
    for module in sorted({test.parent.parent for test in module_tests}):
        _test_module(root, module, terraform=terraform, tools=tools, env=env)
    charts = (
        ("seaweedfs", "seaweedfs/seaweedfs", "4.54.0", "infra/helm/values/local/seaweedfs.yaml"),
        ("polaris", "polaris/polaris", "1.9.0", "infra/helm/values/local/polaris.yaml"),
        ("trino", "trino/trino", "1.45.0", "infra/helm/values/local/trino.yaml"),
        ("dagster", "dagster/dagster", "1.13.31", "infra/helm/values/local/dagster.yaml"),
        ("superset", "superset/superset", "0.15.5", "infra/helm/values/local/superset.yaml"),
        ("traefik", "traefik/traefik", "41.6.1", "infra/helm/values/local/traefik.yaml"),
        ("cert-manager", "jetstack/cert-manager", "v1.21.3", "infra/helm/values/local/cert-manager.yaml"),
    )
    repos = (
        ("seaweedfs", "https://seaweedfs.github.io/seaweedfs/helm"),
        ("polaris", "https://downloads.apache.org/polaris/helm-chart"),
        ("trino", "https://trinodb.github.io/charts"),
        ("dagster", "https://dagster-io.github.io/helm"),
        ("superset", "http://apache.github.io/superset/"),
        ("traefik", "https://traefik.github.io/charts"),
        ("jetstack", "https://charts.jetstack.io"),
    )
    cache = root / ".tmp/check-helm/charts"
    cache.mkdir(parents=True, exist_ok=True)
    if any(not _chart_tarball(cache, chart, version).exists() for _, chart, version, _ in charts):
        for name, url in repos:
            tools.helm.repo_add(name, url, env=env)
        tools.helm.repo_update(env=env)
    helm = str(tools.resolver.resolve("helm"))
    for release_name, chart, version, values in charts:
        tarball = _pull_chart(tools, cache, chart, version, env=env)
        args = [
            helm,
            "template",
            release_name,
            str(tarball),
            "--namespace",
            "olf-system",
            "--values",
            str(root / values),
        ]
        if release_name == "superset":
            args.extend(_superset_template_overrides())
        result = _render_chart(tools, args, env=env)
        if release_name == "polaris" and "polaris.persistence.type=relational-jdbc" not in result.stdout:
            raise typer.Exit(code=fail("rendered Polaris chart is not configured for relational JDBC persistence"))
    typer.echo("Infrastructure checks passed.")


def _chart_tarball(cache: Path, chart: str, version: str) -> Path:
    """Where `helm pull` writes the chart: `<chart>-<version>.tgz`, the version keeping any leading `v`."""
    return cache / f"{chart.rsplit('/', 1)[-1]}-{version}.tgz"


def _pull_chart(tools: Toolkit, cache: Path, chart: str, version: str, *, env: dict[str, str]) -> Path:
    """The pinned chart's local tarball, pulled (with retries) only when the cache lacks it."""
    tarball = _chart_tarball(cache, chart, version)
    if not tarball.exists():
        tools.helm.pull(chart, version=version, destination=cache, env=env, retry_policy=_PULL_RETRY)
    return tarball


def _render_chart(tools: Toolkit, args: list[str], *, env: dict[str, str]) -> CommandResult:
    """`helm template`, retried only when a chart's remote values schema did not load: a wrong value fails at once."""
    return tools.runner.run(
        args, env=env, retry_policy=_PULL_RETRY, retry_if=lambda exc, _attempt: "failing loading" in exc.stderr
    )


# The local root's lock file pins no Scaleway provider, so a module that requires it takes the pin from the
# foundation that applies it; `terraform test` would otherwise resolve the newest release at init.
_SCALEWAY_LOCK = "infra/terraform/foundations/scaleway-kapsule/.terraform.lock.hcl"


def _module_lock(root: Path, module: Path) -> str:
    lock = (root / "infra/terraform/environments/local/.terraform.lock.hcl").read_text()
    if any("scaleway/scaleway" in source.read_text() for source in module.glob("*.tf")):
        lock += "\n" + (root / _SCALEWAY_LOCK).read_text()
    return lock


_COPY_IGNORE = shutil.ignore_patterns(".terraform", ".terraform.lock.hcl")


def _test_module(root: Path, module: Path, *, terraform: str, tools: Toolkit, env: dict[str, str]) -> None:
    """`terraform test` on a copy of the module carrying the local root's lock file.

    Modules declare no provider version, so a bare init would test against the
    newest release rather than the pin the stack applies with; the copy keeps
    the init's `.terraform` and pruned lock out of the tree.
    """
    work = root / ".tmp/check-terraform-test" / module.relative_to(root / "infra/terraform/modules")
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(module, work, ignore=_COPY_IGNORE)
    # A module that sources another (`source = "../identities"`) must find it at the same relative path from the copy.
    sources = (tf.read_text() for tf in module.glob("*.tf"))
    for source in {path for text in sources for path in re.findall(r'source\s*=\s*"(\.\./[^"]+)"', text)}:
        shutil.copytree(module / source, work / source, dirs_exist_ok=True, ignore=_COPY_IGNORE)
    (work / ".terraform.lock.hcl").write_text(_module_lock(root, module))
    tools.terraform.init(work, extra_args=("-backend=false", "-input=false"), env=env)
    tools.runner.run(
        [terraform, f"-chdir={work}", "test", *_module_test_vars(root, module)], env=env, stream_output=True
    )


# A module test that checks itself against the NetworkPolicy flow table declares this variable. Its default is the
# table's path relative to the module in the tree, which the copy above does not keep, so the check passes it in.
FLOWS_TEST_VARIABLE = "network_flows_file"


def _module_test_vars(root: Path, module: Path) -> list[str]:
    """`-var` arguments for the variables a module's tests declare and only the repository can supply."""
    declaration = f'variable "{FLOWS_TEST_VARIABLE}"'
    if any(declaration in test.read_text() for test in (module / "tests").glob("*.tftest.hcl")):
        return [f"-var={FLOWS_TEST_VARIABLE}={root / 'release/network-flows.yaml'}"]
    return []


def _superset_template_overrides() -> list[str]:
    """Mirror the Terraform Helm release inputs for local Superset rendering."""
    return [
        "--set",
        "image.repository=ghcr.io/openlakeforge/superset",
        "--set",
        "image.tag=local",
        "--set",
        "image.pullPolicy=Never",
        "--set",
        "supersetNode.connections.db_host=postgresql",
        "--set",
        "supersetNode.connections.db_port=5432",
        "--set",
        "supersetNode.connections.db_user=superset",
        "--set",
        "supersetNode.connections.db_pass=check",
        "--set",
        "supersetNode.connections.db_name=superset",
    ]
