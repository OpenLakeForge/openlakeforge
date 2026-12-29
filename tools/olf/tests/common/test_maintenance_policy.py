from __future__ import annotations

import json
import re
from pathlib import Path

import jsonschema
import pytest
from openlakeforge_core.maintenance import MaintenancePolicy, load_maintenance_policy

from olf.common.contracts_check._maintenance_policy import _check_maintenance_policy

SCHEMAS = Path(__file__).parents[4] / "docs/schema"
_HEAD = "apiVersion: openlakeforge.io/v1beta1\nkind: MaintenancePolicy\n"


def _check(root: Path, text: str):
    (root / "lakehouse_code").mkdir()
    (root / "lakehouse_code/maintenance.yml").write_text(text, encoding="utf-8")
    return _check_maintenance_policy(root, schema_root=SCHEMAS)


def test_a_project_without_maintenance_yml_keeps_the_defaults(tmp_path: Path) -> None:
    assert _check_maintenance_policy(tmp_path, schema_root=SCHEMAS).ok
    assert load_maintenance_policy(tmp_path / "lakehouse_code") == MaintenancePolicy(schedule="0 4 * * 0", layers={})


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
    assert load_maintenance_policy(tmp_path / "lakehouse_code").schedule == schedule


def test_each_layer_keeps_only_the_settings_the_project_gives_it(tmp_path: Path) -> None:
    gold = "gold:\n  older_than_days: 30\n  retain_last: 20\n  orphan_delay_days: 9\n"
    result = _check(tmp_path, _HEAD + "silver:\n  compact: true\n" + gold)

    assert result.ok, result.detail
    assert load_maintenance_policy(tmp_path / "lakehouse_code").layers == {
        "silver": {"compact": True},
        "gold": {"older_than_days": 30, "retain_last": 20, "orphan_delay_days": 9},
    }


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (_HEAD + "schedule: daily\n", "schedule: not a valid 5-field cron expression .*needs 5 .*got 'daily'"),
        (_HEAD + "schedule: 0 0 4 * * *\n", "needs 5 space-separated fields"),
        (_HEAD + "schedule: 0 24 * * *\n", "hour '24' is outside 0-23"),
        (_HEAD + "schedule:\n", "must be a non-empty string"),
        (_HEAD + "schedule: 4\n", "must be a non-empty string"),
        (_HEAD + "engine: trino\n", r"unknown \['engine'\]"),
        (_HEAD + "silver:\n  older_than_days: 6\n", "silver.older_than_days must be an integer of at least 7"),
        (_HEAD + "gold:\n  retain_last: 9\n", "gold.retain_last must be an integer of at least 10"),
        (_HEAD + "gold:\n  orphan_delay_days: 6\n", "gold.orphan_delay_days must be an integer of at least 7"),
        (_HEAD + "gold:\n  older_than_days: '30'\n", "gold.older_than_days must be an integer"),
        (_HEAD + "gold:\n  older_than_days: true\n", "gold.older_than_days must be an integer"),
        (_HEAD + "gold:\n  compact: 1\n", "gold.compact must be a boolean"),
        (_HEAD + "gold:\n  dry_run: true\n", r"gold: unknown \['dry_run'\]"),
        (_HEAD + "gold: 30\n", "gold must be an object"),
        (_HEAD + "bronze: {}\n", r"unknown \['bronze'\]"),
        ("kind: MaintenancePolicy\n", "apiVersion must be"),
        ("- schedule\n", "must be an object"),
        ("schedule: [\n", "maintenance.yml"),
    ],
)
def test_a_policy_that_could_not_apply_is_refused_with_the_reason(tmp_path: Path, text: str, message: str) -> None:
    result = _check(tmp_path, text)

    assert not result.ok and re.search(message, result.detail), result.detail


@pytest.mark.parametrize(
    "fields", [{"schedule": "daily"}, {"gold": {"older_than_days": 6}}, {"gold": {"retain_last": 9}}, {"bronze": {}}]
)
def test_the_schema_refuses_what_the_loader_refuses(fields: dict) -> None:
    schema = json.loads((SCHEMAS / "maintenance-policy.schema.json").read_text(encoding="utf-8"))
    document = {"apiVersion": "openlakeforge.io/v1beta1", "kind": "MaintenancePolicy", **fields}

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(document, schema)
