from __future__ import annotations

import json

import boto3
import pytest
from botocore.stub import Stubber

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.terraform_state import onprem_state_backend, onprem_state_credentials, state_status

ENDPOINT = "https://s3.infra.example:9000"
SECRET = "super-secret-value"


def _backend():
    return onprem_state_backend("acme", endpoint=ENDPOINT, bucket="terraform-state", region="us-east-1")


def test_the_rendered_backend_config_is_path_style_with_s3_native_locking_and_no_credential(tmp_path) -> None:
    config = _backend().write_backend_config("platform", tmp_path).read_text()

    assert 'key          = "openlakeforge/acme/platform.tfstate"' in config
    assert f'endpoints    = {{ s3 = "{ENDPOINT}" }}' in config
    assert "use_lockfile = true" in config
    assert "use_path_style = true" in config
    assert "skip_credentials_validation = true" in config
    assert "secret" not in config.lower() and "access_key" not in config.lower()


def test_the_state_keys_come_from_olf_state_variables_and_missing_ones_are_named() -> None:
    environ = {"OLF_STATE_ACCESS_KEY_ID": "id", "OLF_STATE_SECRET_ACCESS_KEY": SECRET}

    assert onprem_state_credentials(environ) == {"AWS_ACCESS_KEY_ID": "id", "AWS_SECRET_ACCESS_KEY": SECRET}
    with pytest.raises(DeploymentPreconditionError, match="OLF_STATE_SECRET_ACCESS_KEY") as raised:
        onprem_state_credentials({"OLF_STATE_ACCESS_KEY_ID": "id"})
    assert "OLF_STATE_ACCESS_KEY_ID" not in str(raised.value)
    assert onprem_state_credentials({}, require=False) == {}


def test_status_reports_the_bucket_versioning_state_and_lock_without_state_content() -> None:
    backend = _backend()
    client = boto3.client(
        "s3", region_name="us-east-1", endpoint_url=ENDPOINT, aws_access_key_id="x", aws_secret_access_key=SECRET
    )
    stubber = Stubber(client)
    stubber.add_response("head_bucket", {}, {"Bucket": backend.bucket})
    stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": backend.bucket})
    # The state objects are read first (foundation, platform), then the locks in the same order.
    for key in (None, backend.key("platform"), None, None):
        if key:
            stubber.add_response("head_object", {}, {"Bucket": backend.bucket, "Key": key})
        else:
            stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)

    with stubber:
        report = json.dumps(state_status(backend, client).as_dict())

    status = json.loads(report)
    assert (status["bucket"], status["versioning"], status["policy"]) == ("terraform-state", "Enabled", None)
    assert status["keys"]["platform"] == "openlakeforge/acme/platform.tfstate"
    assert status["states"]["platform"] is True and status["locked"]["platform"] is False
    assert SECRET not in report
