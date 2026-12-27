"""The name the `local-ca` chart gives the CA, rendered by Helm against a stand-in API server (for `lookup`)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

CHART = Path(__file__).parents[4] / "infra/terraform/modules/access/cert-manager/local-ca"
_CERTIFICATE = "/apis/cert-manager.io/v1/namespaces/olf-system/certificates/local-ca"
_SECRET = "/api/v1/namespaces/olf-system/secrets/local-ca"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")


def _resources(group_version: str, **kinds: str) -> dict[str, Any]:
    resources = [{"name": name, "kind": kind, "namespaced": True, "verbs": ["get"]} for name, kind in kinds.items()]
    return {"kind": "APIResourceList", "groupVersion": group_version, "resources": resources}


@pytest.fixture
def cluster(tmp_path: Path) -> Iterator[tuple[dict[str, Any], Path]]:
    group = {"groupVersion": "cert-manager.io/v1", "version": "v1"}
    objects: dict[str, Any] = {
        "/version": {"major": "1", "minor": "33", "gitVersion": "v1.33.0"},
        "/api": {"kind": "APIVersions", "versions": ["v1"]},
        "/apis": {
            "kind": "APIGroupList",
            "groups": [{"name": "cert-manager.io", "versions": [group], "preferredVersion": group}],
        },
        "/api/v1": _resources("v1", secrets="Secret"),
        "/apis/cert-manager.io/v1": _resources(
            "cert-manager.io/v1", certificates="Certificate", clusterissuers="ClusterIssuer"
        ),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            found = objects.get(self.path.split("?")[0])
            body = json.dumps(found or {"kind": "Status", "apiVersion": "v1", "reason": "NotFound", "code": 404})
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    kubeconfig = tmp_path / "kubeconfig"
    url = f"http://127.0.0.1:{server.server_port}"
    kubeconfig.write_text(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "clusters": [{"name": "c", "cluster": {"server": url}}],
                "users": [{"name": "u", "user": {}}],
                "contexts": [{"name": "c", "context": {"cluster": "c", "user": "u"}}],
                "current-context": "c",
            }
        )
    )
    yield objects, kubeconfig
    server.shutdown()
    server.server_close()


def _common_name(kubeconfig: Path) -> str:
    rendered = subprocess.run(
        ["helm", "template", "local-ca", str(CHART), "--namespace", "olf-system", "--dry-run=server"]
        + ["--disable-openapi-validation"]
        + ["--set", "issuerName=local-ca,baseDomain=olf.localhost", "--kubeconfig", str(kubeconfig)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    (name,) = re.findall(r'commonName: "(.*)"', rendered)
    return name


def test_each_new_deployment_gets_a_name_of_its_own(cluster: tuple[dict[str, Any], Path]) -> None:
    _objects, kubeconfig = cluster

    names = {_common_name(kubeconfig), _common_name(kubeconfig)}

    assert len(names) == 2
    assert all(re.fullmatch(r"OpenLakeForge local CA [a-z0-9]{8}", name) for name in names)


def test_a_deployed_ca_keeps_its_name(cluster: tuple[dict[str, Any], Path]) -> None:
    objects, kubeconfig = cluster
    objects[_CERTIFICATE] = {
        "apiVersion": "cert-manager.io/v1",
        "kind": "Certificate",
        "metadata": {
            "name": "local-ca",
            "namespace": "olf-system",
            # What Helm needs to see on an object its release already owns.
            "labels": {"app.kubernetes.io/managed-by": "Helm"},
            "annotations": {"meta.helm.sh/release-name": "local-ca", "meta.helm.sh/release-namespace": "olf-system"},
        },
        "spec": {"commonName": "OpenLakeForge local CA"},
    }

    assert _common_name(kubeconfig) == "OpenLakeForge local CA"


def test_a_secret_that_outlived_its_certificate_keeps_its_name(cluster: tuple[dict[str, Any], Path]) -> None:
    objects, kubeconfig = cluster
    annotations = {"cert-manager.io/common-name": "OpenLakeForge local CA kept0ne1"}
    objects[_SECRET] = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "local-ca", "namespace": "olf-system", "annotations": annotations},
    }

    assert _common_name(kubeconfig) == "OpenLakeForge local CA kept0ne1"
