"""Anonymous registry requests: what a cluster with no credentials gets back for an image."""

from __future__ import annotations

import re

import requests

MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
ANONYMOUS_PROBE_TIMEOUT_SECONDS = 20


def _challenge(header: str) -> dict[str, str]:
    return dict(re.findall(r'(\w+)="([^"]*)"', header))


def anonymous_manifest_status(image: str, *, session: requests.Session | None = None, method: str = "get") -> int:
    """HTTP status of an anonymous manifest request for `image` (`repository@digest` or `repository:tag`); 200 means
    anyone can pull it. Raises `requests.RequestException` or `ValueError` when the registry cannot be asked."""
    if "@" in image:
        repository, reference = image.split("@", 1)
    else:
        repository, _, reference = image.rpartition(":")
    head, _, rest = repository.partition("/")
    if "." in head or ":" in head or head == "localhost":
        host, name = head, rest
    else:  # Docker Hub
        host, name = "registry-1.docker.io", repository if "/" in repository else f"library/{repository}"
    http = session or requests.Session()
    request = getattr(http, method)
    url = f"https://{host}/v2/{name}/manifests/{reference}"
    headers = {"Accept": MANIFEST_ACCEPT}
    response = request(url, headers=headers, timeout=ANONYMOUS_PROBE_TIMEOUT_SECONDS)
    if response.status_code == 401:
        challenge = _challenge(response.headers.get("WWW-Authenticate", ""))
        if "realm" not in challenge:
            return response.status_code
        token = http.get(
            challenge["realm"],
            params={"service": challenge.get("service", ""), "scope": f"repository:{name}:pull"},
            timeout=ANONYMOUS_PROBE_TIMEOUT_SECONDS,
        )
        token_value = token.json().get("token") or token.json().get("access_token") if token.ok else None
        if not token_value:
            return token.status_code
        response = request(
            url,
            headers={**headers, "Authorization": f"Bearer {token_value}"},
            timeout=ANONYMOUS_PROBE_TIMEOUT_SECONDS,
        )
    return response.status_code
