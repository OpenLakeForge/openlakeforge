import pytest
from openlakeforge_services.ownership import marker_of, marker_value, patch_operations, tag_operations


def test_equal_entities_need_no_patch() -> None:
    current = {"description": "d", "domains": [{"id": "1", "name": "sales"}], "extension": {"olfManaged": "git:a"}}
    desired = {"description": "d", "domains": [{"id": "1", "type": "domain"}], "extension": {"olfManaged": "git:a"}}

    assert patch_operations(current, desired) == []


def test_only_named_fields_are_patched_and_extension_keys_merge() -> None:
    current = {"description": "old", "tags": [{"tagFQN": "PII.None"}], "extension": {"reviewer": "ana"}}

    operations = patch_operations(current, {"description": "new", "extension": {"olfManaged": "git:a"}})

    assert operations == [
        {"op": "replace", "path": "/description", "value": "new"},
        {"op": "add", "path": "/extension/olfManaged", "value": "git:a"},
    ]


def test_an_empty_wanted_value_on_an_absent_field_is_no_difference() -> None:
    assert patch_operations({}, {"description": "", "extension": {"olfManaged": "git:a"}}) == [
        {"op": "add", "path": "/extension", "value": {"olfManaged": "git:a"}}
    ]


def test_marker_round_trips_and_ignores_other_extensions() -> None:
    assert marker_of({"extension": {"olfManaged": marker_value("abc")}}) == "git:abc"
    assert marker_of({"extension": {"olfManaged": "someone"}}) is None
    assert marker_of({}) is None
    assert marker_value("") == "git:unknown"


@pytest.mark.parametrize("label", [{}, {"appliedBy": ""}, {"appliedBy": "ana"}])
def test_a_tag_not_recorded_as_the_deploys_stays(label: dict) -> None:
    assert tag_operations({"tags": [{"tagFQN": "Tier.Tier1", **label}]}, [], "olf-automation") == []


def test_only_a_manual_tag_the_deploy_added_is_removed() -> None:
    ours = {"tagFQN": "Tier.Tier1", "appliedBy": "olf-automation"}

    assert tag_operations({"tags": [ours]}, [], "olf-automation") == [{"op": "remove", "path": "/tags/0"}]
    assert tag_operations({"tags": [{**ours, "labelType": "Derived"}]}, [], "olf-automation") == []
    assert tag_operations({"tags": [{**ours, "appliedBy": ""}]}, [], "") == []
