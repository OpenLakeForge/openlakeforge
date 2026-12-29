from __future__ import annotations

import json
import re
from pathlib import Path

import jsonschema
import pytest
from openlakeforge_core.maintenance import load_maintenance_schedule

from olf.common.contracts_check._maintenance_policy import _check_maintenance_policy

SCHEMAS = Path(__file__).parents[4] / "docs/schema"
_HEAD = "apiVersion: openlakeforge.io/v1beta1\nkind: MaintenancePolicy\n"


def _check(root: Path, text: str):
    (root / "lakehouse_code").mkdir()
    (root / "lakehouse_code/maintenance.yml").write_text(text, encoding="utf-8")
    return _check_maintenance_policy(root, schema_root=SCHEMAS)


def test_a_project_without_maintenance_yml_keeps_the_weekly_schedule(tmp_path: Path) -> None:
    assert _check_maintenance_policy(tmp_path, schema_root=SCHEMAS).ok
    assert load_maintenance_schedule(tmp_path / "lakehouse_code") == "0 4 * * 0"


@pytest.mark.parametrize(
    ("text", "schedule"),
    [
        ("schedule: 30 2 * * *\n", "30 2 * * *"),
        ('schedule: "*/30 * * * mon-fri"\n', "*/30 * * * mon-fri"),
        ("", "0 4 * * 0"),
    ],
)
def test_the_project_chooses_when_maintenance_runs(tmp_path: Path, text: str, schedule: str) -> None:
    result = _check(tmp_path, _HEAD + text)

    assert result.ok, result.detail
    assert load_maintenance_schedule(tmp_path / "lakehouse_code") == schedule


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (_HEAD + "schedule: daily\n", "schedule: not a valid 5-field cron expression .*needs 5 .*got 'daily'"),
        (_HEAD + "schedule: 0 0 4 * * *\n", "needs 5 space-separated fields"),
        (_HEAD + "schedule: 0 24 * * *\n", "hour '24' is outside 0-23"),
        (_HEAD + "schedule:\n", "must be a non-empty string"),
        (_HEAD + "schedule: 4\n", "must be a non-empty string"),
        (_HEAD + "engine: trino\n", r"unknown \['engine'\]"),
        ("kind: MaintenancePolicy\n", "apiVersion must be"),
        ("- schedule\n", "must be an object"),
        ("schedule: [\n", "maintenance.yml"),
    ],
)
def test_a_policy_that_could_not_apply_is_refused_with_the_reason(tmp_path: Path, text: str, message: str) -> None:
    result = _check(tmp_path, text)

    assert not result.ok and re.search(message, result.detail), result.detail


def test_the_schema_refuses_a_schedule_without_five_fields() -> None:
    schema = json.loads((SCHEMAS / "maintenance-policy.schema.json").read_text(encoding="utf-8"))
    document = {"apiVersion": "openlakeforge.io/v1beta1", "kind": "MaintenancePolicy", "schedule": "daily"}

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(document, schema)
