import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import e2e_cfg

from olf.infra.e2e import _upload_cleanup
from olf.infra.e2e._shell import E2EError

RETRYING = {"failed": 1}
SUCCEEDED = {"failed": 1, "succeeded": 1}
FAILED = {"failed": 4, "conditions": [{"type": "Failed", "status": "True"}]}


class NoSuchUpload(Exception):
    pass


class Stack:
    """A bucket's unfinished uploads and the cleanup Job, whose reads go through `statuses` and stay on the last."""

    exceptions = SimpleNamespace(NoSuchUpload=NoSuchUpload)

    def __init__(self) -> None:
        self.uploads: set[str] = set()
        self.jobs: set[str] = set()
        self.statuses: list[dict[str, Any]] = [SUCCEEDED]
        self.removes_young = False

    def create_multipart_upload(self, **_: Any) -> dict[str, str]:
        self.uploads.add("young")
        return {"UploadId": "young"}

    def upload_part(self, **_: Any) -> None:
        pass

    def list_multipart_uploads(self, **_: Any) -> dict[str, Any]:
        return {"Uploads": [{"UploadId": upload} for upload in self.uploads]} if self.uploads else {}

    def abort_multipart_upload(self, *, UploadId: str, **_: Any) -> None:
        if UploadId not in self.uploads:
            raise NoSuchUpload
        self.uploads.remove(UploadId)

    def kubectl(self, _cfg: Any, args: list[str], **_: Any) -> str:
        if args[0] == "create":
            self.jobs.add(args[2])
            if self.removes_young:
                self.uploads.clear()
        elif args[0] == "delete":
            self.jobs.remove(args[2])
        elif args[0] == "logs":
            return "failed cleanup lakehouse-ops"
        else:
            return json.dumps({"status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]})
        return ""


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> Stack:
    stack = Stack()

    @contextlib.contextmanager
    def ops_bucket_client(_cfg: Any) -> Iterator[tuple[Stack, str]]:
        yield stack, "lakehouse-ops"

    monkeypatch.setattr(_upload_cleanup, "ops_bucket_client", ops_bucket_client)
    monkeypatch.setattr(_upload_cleanup, "kubectl", stack.kubectl)
    monkeypatch.setattr(_upload_cleanup.time, "sleep", lambda _seconds: None)
    return stack


def test_passes_when_a_retried_job_succeeds_and_the_young_upload_survives(stack: Stack, tmp_path: Path) -> None:
    stack.statuses = [{}, RETRYING, SUCCEEDED]

    _upload_cleanup.check_upload_cleanup(e2e_cfg(tmp_path))

    assert (stack.uploads, stack.jobs) == (set(), set())


def test_fails_when_the_cleanup_removed_the_young_upload(stack: Stack, tmp_path: Path) -> None:
    stack.removes_young = True

    with pytest.raises(E2EError, match="only just started"):
        _upload_cleanup.check_upload_cleanup(e2e_cfg(tmp_path))


@pytest.mark.parametrize(("status", "timeout"), [(FAILED, 600.0), (RETRYING, 0.0)])
def test_a_failed_or_unfinished_job_fails_with_its_log_and_leaves_nothing(
    stack: Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: dict[str, Any], timeout: float
) -> None:
    stack.statuses = [status]
    monkeypatch.setattr(_upload_cleanup, "JOB_TIMEOUT_SECONDS", timeout)

    with pytest.raises(E2EError, match="failed cleanup lakehouse-ops"):
        _upload_cleanup.check_upload_cleanup(e2e_cfg(tmp_path))

    assert (stack.uploads, stack.jobs) == (set(), set())
