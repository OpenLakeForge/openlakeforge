"""The workflow that publishes `platform-api:src-<hash>` runs for main only and never moves an existing tag."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from olf.cli import app
from olf.common import registry

_WORKFLOW = Path(__file__).resolve().parents[4] / ".github/workflows/platform-api-image.yml"


def _workflow() -> dict[Any, Any]:
    workflow: dict[Any, Any] = yaml.safe_load(_WORKFLOW.read_text())
    return workflow


def test_it_runs_on_pushes_to_main_alone_and_only_the_publish_job_may_write_packages() -> None:
    workflow = _workflow()

    # YAML 1.1 reads the bare `on:` key as boolean true.
    assert workflow[True] == {"push": {"branches": ["main"]}}
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["tag"]
    assert workflow["jobs"]["publish"]["permissions"] == {"contents": "read", "packages": "write"}


def test_nothing_is_built_or_tagged_once_the_tag_exists_and_the_scan_comes_before_the_tag() -> None:
    publish = _workflow()["jobs"]["publish"]
    assert publish["if"] == "needs.tag.outputs.published == 'false'"
    assert publish["concurrency"]["group"].endswith("${{ needs.tag.outputs.reference }}")

    names = [step["name"] for step in publish["steps"]]
    recheck = names.index("Check the tag is still unpublished")
    # Every step after the second look at the registry depends on its answer.
    assert all(step["if"] == "steps.image.outputs.published == 'false'" for step in publish["steps"][recheck + 1 :])
    assert names.index("Scan the built image (vulnerabilities, secrets)") < names.index("Tag the scanned digest")
    assert names[-1] == "Tag the scanned digest"


@pytest.mark.parametrize(("status", "published"), [(200, "true"), (404, "false")])
def test_the_command_says_whether_the_tag_exists(monkeypatch: pytest.MonkeyPatch, status: int, published: str) -> None:
    monkeypatch.setattr(registry, "anonymous_manifest_status", lambda image, **_: status)

    result = CliRunner().invoke(app, ["release", "workflow", "platform-api-image"])

    assert result.exit_code == 0, result.output
    outputs = dict(line.split("=", 1) for line in result.output.splitlines())
    assert outputs["published"] == published
    assert outputs["reference"].startswith("ghcr.io/openlakeforge/openlakeforge/platform-api:src-")
    assert "@sha256:" in outputs["base_image"]


def test_the_command_fails_rather_than_guess_that_a_tag_is_free(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "anonymous_manifest_status", lambda image, **_: 503)

    result = CliRunner().invoke(app, ["release", "workflow", "platform-api-image"])

    assert result.exit_code != 0
    assert "published=" not in result.output
