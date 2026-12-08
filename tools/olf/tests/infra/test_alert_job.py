"""The one-off alert Job runs in a stage namespace, so it must keep the evaluator CronJob's restricted contexts (#1727)."""

from __future__ import annotations

from olf.infra.deployment.alert_job import EVALUATOR, evaluator_job

_CONTAINER_CONTEXT = {
    "runAsNonRoot": True,
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "seccompProfile": {"type": "RuntimeDefault"},
}


def test_job_keeps_the_cronjobs_container_security_context() -> None:
    cronjob = {
        "metadata": {"name": EVALUATOR, "namespace": "olf-dev"},
        "spec": {
            "jobTemplate": {
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [{"name": "evaluator", "securityContext": _CONTAINER_CONTEXT}],
                        }
                    }
                }
            }
        },
    }

    pod = evaluator_job(cronjob, "alert-test", ["--once"])["spec"]["template"]["spec"]

    assert pod["containers"][0]["securityContext"] == _CONTAINER_CONTEXT
    assert pod["containers"][0]["args"] == ["--once"]
