from __future__ import annotations

import contextlib
import os
from pathlib import Path

import pytest

from olf.infra import k8s, s3


def test_port_forward_client_reads_the_log_prefix_and_kube_env_from_the_given_environ(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    kubectl = bindir / "kubectl"
    kubectl.write_text('#!/bin/sh\necho "kc=$KUBECONFIG"\n')  # exits at once: the forward never binds
    kubectl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OPENLAKEFORGE_PORT_FORWARD_LOG_PREFIX", str(tmp_path / "from-os-environ"))
    monkeypatch.delenv("KUBECONFIG", raising=False)
    environ = {
        "OPENLAKEFORGE_PORT_FORWARD_LOG_PREFIX": str(tmp_path / "from-given"),
        "KUBE_CONTEXT": "ctx",
        "KUBECONFIG": "/given/kubeconfig",
        "OLF_TOOLCHAIN_MODE": "host",
    }

    with pytest.raises(k8s.KubectlError, match="kc=/given/kubeconfig"):
        with s3.port_forward_client(
            "bucket",
            service="svc",
            remote_port=1,
            namespace="ns",
            access_key_id="a",
            secret_access_key="k",
            region="r",
            environ=environ,
        ):
            pass

    assert (tmp_path / "from-given-seaweedfs-port-forward.log").exists()
    assert not (tmp_path / "from-os-environ-seaweedfs-port-forward.log").exists()


def test_port_forward_client_passes_the_fixed_port_context_and_log_path_to_the_forward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    @contextlib.contextmanager
    def fake_forward(service, remote_port, namespace, **kwargs):
        seen.update(kwargs)
        yield kwargs["local_port"]

    class Client:
        def head_bucket(self, Bucket: str) -> None:  # noqa: N803 - boto3's keyword
            raise s3.ClientError({}, "HeadBucket")

    monkeypatch.setattr(k8s, "port_forward", fake_forward)
    monkeypatch.setattr(s3, "s3_client", lambda *_a, **_kw: Client())
    monkeypatch.setattr(s3.time, "sleep", lambda _s: None)

    class Boom(Exception):
        pass

    with pytest.raises(Boom, match="bucket 'b' did not become available through http://127.0.0.1:19000"):
        with s3.port_forward_client(
            "b",
            service="svc",
            remote_port=1,
            namespace="ns",
            access_key_id="a",
            secret_access_key="k",
            region="r",
            local_port=19000,
            kube_context="ctx",
            log_path="/tmp/x.log",
            bucket_error=Boom,
        ):
            pass

    assert (seen["local_port"], seen["kube_context"], seen["log_path"]) == (19000, "ctx", "/tmp/x.log")


def test_the_port_forward_client_asks_only_for_required_checksums() -> None:
    client = s3.s3_client("http://127.0.0.1:1", access_key_id="a", secret_access_key="k", region="us-east-1")

    assert client.meta.config.request_checksum_calculation == "when_required"
    assert client.meta.config.response_checksum_validation == "when_required"
    assert client.meta.config.retries == {"mode": "standard", "total_max_attempts": 9}  # botocore counts the first
