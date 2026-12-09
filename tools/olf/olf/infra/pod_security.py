"""The Pod Security `restricted` context for pods `olf` creates in the platform and stage namespaces (#1727).

The `k8s_bootstrap` image starts as root, so these pods run as `nobody` by number: runAsNonRoot cannot be proven from a
name. Container level repeats runAsNonRoot because an omitted field is not inherited from the pod by every client.
"""

from typing import Any

NOBODY = 65534

POD_SECURITY_CONTEXT: dict[str, Any] = {
    "runAsNonRoot": True,
    "runAsUser": NOBODY,
    "runAsGroup": NOBODY,
    "seccompProfile": {"type": "RuntimeDefault"},
}
CONTAINER_SECURITY_CONTEXT: dict[str, Any] = {
    "runAsNonRoot": True,
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
}
