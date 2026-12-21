from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.terraform_state import (
    S3StateBackend,
    backend_credentials,
    ensure_state_bucket,
    owner_only_policy,
    s3_client,
    s3_state_backend,
    state_status,
    with_account,
)
from olf.common.tooling.terraform import declares_remote_backend

REPO_ROOT = Path(__file__).resolve().parents[4]
PROJECT = "1a2b3c4d-1111-4111-8111-111111111111"
SECRET = "super-secret-value"
ENVIRON = {"SCW_ACCESS_KEY": "SCWXXXXXXXXXXXXXXXXX", "SCW_SECRET_KEY": SECRET, "SCW_DEFAULT_PROJECT_ID": PROJECT}


def _backend() -> S3StateBackend:
    return s3_state_backend("scaleway", deployment="acme", region="fr-par", environ=ENVIRON)


def test_the_state_bucket_client_retries_a_server_error_in_standard_mode() -> None:
    client = s3_client(_backend(), {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "k"})

    assert client.meta.config.retries == {"mode": "standard", "total_max_attempts": 9}  # botocore counts the first


def test_scaleway_state_lives_in_a_project_scoped_bucket_with_one_key_per_scope() -> None:
    backend = _backend()

    assert backend.bucket == "acme-tfstate-1a2b3c4d"
    assert backend.endpoint == "https://s3.fr-par.scw.cloud"
    assert backend.key("foundation") == "openlakeforge/acme/foundation.tfstate"
    assert backend.key("platform") == "openlakeforge/acme/platform.tfstate"


def test_an_explicit_bucket_needs_no_project() -> None:
    backend = s3_state_backend("scaleway", deployment="acme", region="nl-ams", environ={}, bucket="my-state")

    assert backend.bucket == "my-state"
    assert backend.endpoint == "https://s3.nl-ams.scw.cloud"


def test_the_default_bucket_needs_the_project() -> None:
    with pytest.raises(DeploymentPreconditionError, match="SCW_DEFAULT_PROJECT_ID"):
        s3_state_backend("scaleway", deployment="acme", region="fr-par", environ={})


def test_a_provider_without_a_remote_backend_is_refused() -> None:
    with pytest.raises(DeploymentPreconditionError, match="no remote Terraform state backend"):
        s3_state_backend("local", deployment="acme", region="fr-par", environ=ENVIRON)


def test_backend_file_locks_with_a_lockfile_and_holds_no_credential(tmp_path: Path) -> None:
    path = _backend().write_backend_config("foundation", tmp_path)
    body = path.read_text()

    assert 'bucket       = "acme-tfstate-1a2b3c4d"' in body
    assert 'key          = "openlakeforge/acme/foundation.tfstate"' in body
    assert 'endpoints    = { s3 = "https://s3.fr-par.scw.cloud" }' in body
    assert "use_lockfile = true" in body
    assert "skip_requesting_account_id = true" in body
    assert SECRET not in body and ENVIRON["SCW_ACCESS_KEY"] not in body


def test_unknown_scope_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown state scope"):
        _backend().key("stage")


def test_credentials_map_scaleway_keys_to_the_names_the_backend_reads_in_the_named_project() -> None:
    assert backend_credentials("scaleway", ENVIRON) == {
        "AWS_ACCESS_KEY_ID": f"{ENVIRON['SCW_ACCESS_KEY']}@{PROJECT}",
        "AWS_SECRET_ACCESS_KEY": SECRET,
    }


def test_without_a_project_the_key_keeps_its_default_project() -> None:
    environ = {"SCW_ACCESS_KEY": "SCWXXXXXXXXXXXXXXXXX", "SCW_SECRET_KEY": SECRET}

    assert backend_credentials("scaleway", environ)["AWS_ACCESS_KEY_ID"] == "SCWXXXXXXXXXXXXXXXXX"


def test_missing_credentials_name_the_variables_only() -> None:
    with pytest.raises(DeploymentPreconditionError, match="SCW_SECRET_KEY") as error:
        backend_credentials("scaleway", {"SCW_ACCESS_KEY": "SCWXXXXXXXXXXXXXXXXX"})
    assert "SCWXXXXXXXXXXXXXXXXX" not in str(error.value)


OVH_PROJECT = "0123456789abcdef0123456789abcdef"
OVH_ENVIRON = {
    "OVH_S3_ACCESS_KEY": "ovh-access",
    "OVH_S3_SECRET_KEY": SECRET,
    "OVH_CLOUD_PROJECT_SERVICE": OVH_PROJECT,
}


def test_ovhcloud_state_uses_the_object_storage_region_and_a_short_project_suffix(tmp_path: Path) -> None:
    backend = s3_state_backend("ovhcloud", deployment="olf-poc", region="GRA11", environ=OVH_ENVIRON)

    assert backend.region == "gra"
    assert backend.endpoint == "https://s3.gra.io.cloud.ovh.net"
    assert backend.bucket == "olf-poc-tfstate-01234567"
    assert backend.key("foundation") == "openlakeforge/olf-poc/foundation.tfstate"
    assert backend.key("platform") == "openlakeforge/olf-poc/platform.tfstate"
    body = backend.write_backend_config("foundation", tmp_path).read_text()
    assert SECRET not in body and OVH_ENVIRON["OVH_S3_ACCESS_KEY"] not in body


@pytest.mark.parametrize(
    ("kubernetes_region", "state_region"),
    [("GRA9", "gra"), ("DE1", "de"), ("EU-WEST-PAR", "eu-west-par"), ("gra", "gra")],
)
def test_ovhcloud_maps_kubernetes_regions_to_object_storage_regions(kubernetes_region: str, state_region: str) -> None:
    backend = s3_state_backend("ovhcloud", deployment="a", region=kubernetes_region, environ=OVH_ENVIRON)

    assert backend.region == state_region


def test_ovhcloud_credentials_map_the_s3_keys_and_name_both_when_missing() -> None:
    assert backend_credentials("ovhcloud", OVH_ENVIRON) == {
        "AWS_ACCESS_KEY_ID": "ovh-access",
        "AWS_SECRET_ACCESS_KEY": SECRET,
    }
    with pytest.raises(DeploymentPreconditionError, match="OVH_S3_ACCESS_KEY, OVH_S3_SECRET_KEY"):
        backend_credentials("ovhcloud", {})


def _stubbed() -> tuple[Any, Stubber]:
    client = boto3.client(
        "s3",
        region_name="fr-par",
        endpoint_url="https://s3.fr-par.scw.cloud",
        aws_access_key_id="x",
        aws_secret_access_key="y",
    )
    return client, Stubber(client)


def _absent_objects(stubber: Stubber, count: int) -> None:
    for _ in range(count):
        stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)


def _policy_read(stubber: Stubber, backend: S3StateBackend, *, present: bool) -> None:
    if present:
        stubber.add_response("get_bucket_policy", {"Policy": "{}"}, {"Bucket": backend.bucket})
    else:
        stubber.add_client_error("get_bucket_policy", service_error_code="NoSuchBucketPolicy", http_status_code=404)


def _status_reads(stubber: Stubber, backend: S3StateBackend, *, policy: bool) -> None:
    stubber.add_response("head_bucket", {}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": backend.bucket})
    _policy_read(stubber, backend, present=policy)
    _absent_objects(stubber, 4)


def test_init_creates_a_missing_bucket_and_turns_versioning_on() -> None:
    backend = _backend()
    client, stubber = _stubbed()
    stubber.add_client_error("head_bucket", service_error_code="404", http_status_code=404)
    stubber.add_response(
        "create_bucket",
        {},
        {"Bucket": backend.bucket, "CreateBucketConfiguration": {"LocationConstraint": "fr-par"}},
    )
    stubber.add_response("get_bucket_versioning", {}, {"Bucket": backend.bucket})
    stubber.add_response(
        "put_bucket_versioning", {}, {"Bucket": backend.bucket, "VersioningConfiguration": {"Status": "Enabled"}}
    )
    _status_reads(stubber, backend, policy=False)

    with stubber:
        status = ensure_state_bucket(backend, client)

    stubber.assert_no_pending_responses()
    assert status.bucket_exists and status.versioning == "Enabled"
    assert status.states == {"foundation": False, "platform": False}


def test_init_on_a_ready_bucket_changes_nothing() -> None:
    backend = _backend()
    client, stubber = _stubbed()
    stubber.add_response("head_bucket", {}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": backend.bucket})
    _status_reads(stubber, backend, policy=False)

    with stubber:
        ensure_state_bucket(backend, client)

    stubber.assert_no_pending_responses()


def test_init_closes_the_bucket_to_every_principal_but_the_operator() -> None:
    backend = _backend()
    client, stubber = _stubbed()
    owner = "user_id:44444444-4444-4444-8444-444444444444"
    stubber.add_response("head_bucket", {}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": backend.bucket})
    stubber.add_client_error("get_bucket_policy", service_error_code="NoSuchBucketPolicy", http_status_code=404)
    stubber.add_response(
        "put_bucket_policy", {}, {"Bucket": backend.bucket, "Policy": json.dumps(owner_only_policy(backend, owner))}
    )
    _status_reads(stubber, backend, policy=True)

    with stubber:
        status = ensure_state_bucket(backend, client, owner_principal=owner)

    stubber.assert_no_pending_responses()
    assert status.policy
    (statement,) = owner_only_policy(backend, owner)["Statement"]
    assert statement["Principal"] == {"SCW": owner}
    assert statement["Resource"] == [backend.bucket, f"{backend.bucket}/*"]


def test_init_keeps_a_policy_an_operator_already_extended() -> None:
    backend = _backend()
    client, stubber = _stubbed()
    stubber.add_response("head_bucket", {}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_policy", {"Policy": "{}"}, {"Bucket": backend.bucket})
    _status_reads(stubber, backend, policy=True)

    with stubber:
        ensure_state_bucket(backend, client, owner_principal="user_id:44444444-4444-4444-8444-444444444444")

    stubber.assert_no_pending_responses()


def test_long_deployment_names_keep_valid_and_distinct_buckets() -> None:
    first = s3_state_backend("scaleway", deployment="a" * 45 + "-first", region="fr-par", environ=ENVIRON)
    other = s3_state_backend("scaleway", deployment="a" * 45 + "-other", region="fr-par", environ=ENVIRON)

    assert len(first.bucket) <= 63 and len(other.bucket) <= 63
    assert first.bucket != other.bucket
    assert first.bucket.endswith("-tfstate-1a2b3c4d")
    explicit = s3_state_backend(
        "scaleway", deployment="a" * 45 + "-first", region="fr-par", environ=ENVIRON, bucket=first.bucket
    )
    assert first.key("foundation") == explicit.key("foundation") == f"openlakeforge/{'a' * 45}-first/foundation.tfstate"


def test_a_name_that_fits_is_kept_whole() -> None:
    assert _backend().bucket == "acme-tfstate-1a2b3c4d"


def test_status_reports_states_and_held_locks_without_content() -> None:
    backend = _backend()
    client, stubber = _stubbed()
    stubber.add_response("head_bucket", {}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": backend.bucket})
    _policy_read(stubber, backend, present=False)
    stubber.add_response("head_object", {}, {"Bucket": backend.bucket, "Key": backend.key("foundation")})
    stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
    stubber.add_response("head_object", {}, {"Bucket": backend.bucket, "Key": backend.key("foundation") + ".tflock"})
    stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)

    with stubber:
        report = state_status(backend, client).as_dict()

    assert report["states"] == {"foundation": True, "platform": False}
    assert report["locked"] == {"foundation": True, "platform": False}
    assert report["keys"]["platform"] == "openlakeforge/acme/platform.tfstate"
    assert report["policy"] is False
    assert SECRET not in str(report)


def test_a_bucket_owned_by_another_account_is_named_not_created() -> None:
    client, stubber = _stubbed()
    stubber.add_client_error("head_bucket", service_error_code="403", http_status_code=403)

    with stubber, pytest.raises(DeploymentPreconditionError, match="bucket names are global"):
        ensure_state_bucket(_backend(), client)


def test_the_scaleway_foundation_keeps_its_state_remotely() -> None:
    assert declares_remote_backend(REPO_ROOT / "infra/terraform/foundations/scaleway-kapsule")
    assert not declares_remote_backend(REPO_ROOT / "infra/terraform/foundations/local-kind")


_OWNER = {"ID": "owner-id"}
_OWNER_GRANT = {"Grantee": {"Type": "CanonicalUser", "ID": "owner-id"}, "Permission": "FULL_CONTROL"}
_PUBLIC_READ = {
    "Grantee": {"Type": "Group", "URI": "http://acs.amazonaws.com/groups/global/AllUsers"},
    "Permission": "READ",
}


def _ovhcloud_policy(grants: list[dict[str, Any]]) -> bool | None:
    # OVHcloud has no bucket policies, so init and status never read one: they read the bucket ACL instead.
    backend = s3_state_backend("ovhcloud", deployment="olf-poc", region="GRA11", environ=OVH_ENVIRON)
    client, stubber = _stubbed()
    stubber.add_response("head_bucket", {}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": backend.bucket})
    stubber.add_response("head_bucket", {}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_acl", {"Owner": _OWNER, "Grants": grants}, {"Bucket": backend.bucket})
    _absent_objects(stubber, 4)

    with stubber:
        status = ensure_state_bucket(backend, client)

    stubber.assert_no_pending_responses()
    return status.policy


def test_ovhcloud_state_bucket_with_only_the_owners_full_control_is_private() -> None:
    assert _ovhcloud_policy([_OWNER_GRANT]) is True


def test_ovhcloud_state_bucket_with_an_extra_grant_is_not_private() -> None:
    assert _ovhcloud_policy([_OWNER_GRANT, _PUBLIC_READ]) is False


def test_ovhcloud_status_of_a_missing_bucket_reports_no_policy_applies() -> None:
    backend = s3_state_backend("ovhcloud", deployment="olf-poc", region="GRA11", environ=OVH_ENVIRON)
    client, stubber = _stubbed()
    stubber.add_client_error("head_bucket", service_error_code="404", http_status_code=404)

    with stubber:
        status = state_status(backend, client)

    assert not status.bucket_exists and status.policy is None


def test_the_profile_project_fills_an_unset_variable_and_may_repeat_a_set_one() -> None:
    assert with_account("scaleway", PROJECT, {})["SCW_DEFAULT_PROJECT_ID"] == PROJECT
    assert with_account("scaleway", PROJECT, ENVIRON)["SCW_DEFAULT_PROJECT_ID"] == PROJECT
    assert with_account("scaleway", None, {}) == {}


def test_a_shell_project_that_differs_from_the_profile_is_refused_naming_both() -> None:
    with pytest.raises(DeploymentPreconditionError) as excinfo:
        with_account("scaleway", "other-project", ENVIRON)

    assert PROJECT in str(excinfo.value)
    assert "other-project" in str(excinfo.value)
