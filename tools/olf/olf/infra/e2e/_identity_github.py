"""The Dex adapter's e2e login: Dex's real GitHub connector against a stub.

CI cannot sign in to github.com. The deployment sets `spec.identity.github.host`
to `STUB_NAME.<shared namespace>.svc`, and this module runs the stub there for
the length of the check: a throwaway pod serving `github_stub.py` over a
cert-manager certificate from the local CA, which Dex trusts as `rootCA`. The
stub's users are fixed at pod start, so no control endpoint exists.

The stub pod carries the label `openlakeforge.io/e2e=github-stub`, which is what
the network policy names to let Dex reach it.

The browser walk is the real one except the hop to GitHub's authorize page: the
stub's name resolves only in the cluster, so the walk answers that redirect
itself, as the stub would, with `code=<login>`.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import requests
import yaml

from olf.common import log
from olf.infra import access
from olf.infra.e2e._shell import E2EConfig, E2EError, kubectl
from olf.infra.pod_security import CONTAINER_SECURITY_CONTEXT, POD_SECURITY_CONTEXT

REQUEST_TIMEOUT = 15
STUB_NAME = "olf-e2e-github"
# What the Dex NetworkPolicy names to allow egress to the stub (port 8443).
LABEL = "openlakeforge.io/e2e=github-stub"
LOCAL_CA_ISSUER = "local-ca"  # modules/access/cert-manager


def stub_host(cfg: E2EConfig) -> str:
    return f"{STUB_NAME}.{cfg.platform_namespace}.svc"


def dex_points_at_stub(cfg: E2EConfig) -> bool:
    jsonpath = "jsonpath={.data.config\\.yaml}"
    out = kubectl(cfg, ["get", "configmap", "dex", "-n", cfg.platform_namespace, "-o", jsonpath], capture=True)
    connectors = json.loads(out)["connectors"]
    return bool(connectors) and connectors[0]["config"].get("hostName") == stub_host(cfg)


def _remove(cfg: E2EConfig) -> None:
    kubectl(
        cfg,
        # Explicit type/name pairs: `delete a,b x y` deletes every name for every
        # type, which would also remove an operator Secret named like the stub.
        ["delete", f"pod/{STUB_NAME}", f"service/{STUB_NAME}", f"certificate/{STUB_NAME}"]
        + [f"secret/{STUB_NAME}-tls", "-n", cfg.platform_namespace, "--ignore-not-found"],
    )


@contextlib.contextmanager
def github_stub(cfg: E2EConfig, users: Mapping[str, list[str]]) -> Iterator[None]:
    """Serve the stub with `users` ({login: [`<org>:<slug>`]}); always removed."""
    namespace = cfg.platform_namespace
    catalog = yaml.safe_load((cfg.distribution_root / "release/component-catalog.yaml").read_text())
    image = catalog["components"]["images"]["k8s_bootstrap"]
    certificate = {
        "apiVersion": "cert-manager.io/v1",
        "kind": "Certificate",
        "metadata": {"name": STUB_NAME, "namespace": namespace},
        "spec": {
            "secretName": f"{STUB_NAME}-tls",
            "dnsNames": [stub_host(cfg)],
            "issuerRef": {"kind": "ClusterIssuer", "name": LOCAL_CA_ISSUER},
        },
    }
    script = (Path(__file__).parent / "github_stub.py").read_text()
    spec = {
        "securityContext": POD_SECURITY_CONTEXT,
        "containers": [
            {
                "name": STUB_NAME,
                "image": image,
                "securityContext": CONTAINER_SECURITY_CONTEXT,
                "command": ["python3", "-c", script],
                # The logins are throwaway test names, not credentials.
                "env": [{"name": "STUB_USERS", "value": json.dumps(users)}],
                "volumeMounts": [{"name": "tls", "mountPath": "/tls"}],
                # Ready only once the server listens: without it the pod is
                # Ready at container start and Dex's first exchange is refused.
                "readinessProbe": {"tcpSocket": {"port": 8443}, "periodSeconds": 1},
            }
        ],
        "volumes": [{"name": "tls", "secret": {"secretName": f"{STUB_NAME}-tls"}}],
    }
    _remove(cfg)
    try:
        with tempfile.TemporaryDirectory() as scratch:
            manifest = Path(scratch) / "certificate.yaml"
            manifest.write_text(yaml.safe_dump(certificate))
            kubectl(cfg, ["apply", "-f", str(manifest)])
        kubectl(cfg, ["wait", "--for=condition=Ready", f"certificate/{STUB_NAME}", "-n", namespace, "--timeout=120s"])
        overrides = json.dumps({"spec": spec})
        run = ["run", STUB_NAME, "-n", namespace, "--restart=Never", f"--image={image}", f"--labels={LABEL}"]
        run.append(f"--overrides={overrides}")
        kubectl(cfg, run)
        kubectl(cfg, ["expose", "pod", STUB_NAME, "-n", namespace, "--port=443", "--target-port=8443"])
        kubectl(cfg, ["wait", "--for=condition=Ready", f"pod/{STUB_NAME}", "-n", namespace, "--timeout=180s"])
        _wait_until_dex_reaches(cfg)
        yield
    finally:
        _remove(cfg)


class StubAuthorize(requests.adapters.BaseAdapter):
    """Answers the redirect to the stub's authorize page as the stub would: straight back with `code=<login>`.

    The stub's name resolves only in the cluster, so the host cannot fetch the
    page. Mounted on the session, it also answers every later sign-in the
    session is sent through, e.g. after the proxy clears its cookie on a denial.
    """

    def __init__(self, login: str) -> None:
        super().__init__()
        self.login = login

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> requests.Response:
        query = parse_qs(urlsplit(str(request.url)).query)
        try:
            back = f"{query['redirect_uri'][0]}?{urlencode({'code': self.login, 'state': query['state'][0]})}"
        except KeyError as exc:
            raise E2EError(f"the authorize redirect to the stub lacks {exc}: {request.url}") from exc
        reply = requests.Response()
        reply.status_code = 302
        reply.headers["Location"] = back
        reply.url = str(request.url)
        reply.request = request
        reply.raw = io.BytesIO(b"")
        return reply

    def close(self) -> None:
        pass


def _wait_until_dex_reaches(cfg: E2EConfig, *, attempts: int = 30, delay: float = 2.0) -> None:
    """A Ready pod is not yet routable: kube-proxy programs the Service a moment
    later and rejects connections until then, which Dex reports as a refused
    token exchange. Wait until Dex itself gets any HTTP answer through it."""
    # The stub answers 401 without a token: busybox wget reports that as
    # "server returned error", which proves the Service routes. A refused or
    # unrouted connection prints neither that nor rc=0.
    probe = f"wget -O /dev/null --no-check-certificate https://{stub_host(cfg)}/api/v3/user 2>&1; echo rc=$?"
    for _ in range(attempts):
        out = kubectl(cfg, ["exec", "-n", cfg.platform_namespace, "deploy/dex", "--", "sh", "-c", probe], capture=True)
        if "rc=0" in out or "server returned error" in out:
            return
        time.sleep(delay)
    raise E2EError(f"Dex could not reach {stub_host(cfg)} within {attempts * delay:.0f}s")


# After a restart, `rollout status` returns once the new pods are Ready, while Traefik can still send a request to an
# old pod that is shutting down; that request hangs until the client gives up (a 499 at the edge). A short per-try
# timeout and a few answers in a row tell a settled edge from one that happened to pick the new pod once.
SETTLE_TIMEOUT = 90.0
SETTLE_PROBE_TIMEOUT = 3.0
SETTLE_SUCCESSES = 3


def wait_until_settled(
    terminating: Callable[[], Sequence[str]],
    answer: Callable[[], str | None],
    *,
    what: str,
    timeout: float = SETTLE_TIMEOUT,
    successes: int = SETTLE_SUCCESSES,
    interval: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
    pause: Callable[[float], None] = time.sleep,
) -> None:
    """Return once no restarted pod is terminating and `answer` has reported no problem `successes` times in a row.

    `terminating` names the restarted deployments' pods still shutting down; `answer` probes `what` once and
    returns None when it answered promptly, or what went wrong.
    """
    deadline = clock() + timeout
    streak = 0
    pending = "nothing probed yet"
    while True:
        pods = terminating()
        if pods:
            streak = 0
            pending = f"pods still terminating: {', '.join(sorted(pods))}"
        else:
            problem = answer()
            if problem is None:
                streak += 1
                if streak >= successes:
                    return
                pending = f"{what} answered {streak} of {successes} times in a row"
            else:
                streak = 0
                pending = f"{what}: {problem}"
        if clock() >= deadline:
            raise E2EError(f"the restarted deployments did not settle within {timeout:.0f}s; {pending}")
        pause(interval)


def terminating_pods(cfg: E2EConfig, namespace: str, restarts: Sequence[tuple[str, str | None]]) -> list[str]:
    """The pods of the `(resource, selector)` deployments that are shutting down."""
    found: list[str] = []
    for resource, selector in restarts:
        args = ["get", resource, "-n", namespace, "-o", "json", *(["-l", selector] if selector else [])]
        document = json.loads(kubectl(cfg, args, capture=True, retry_transient=True))
        for deployment in document["items"] if "items" in document else [document]:
            labels = deployment["spec"]["selector"]["matchLabels"]
            pods_args = [
                "get",
                "pods",
                "-n",
                namespace,
                "-o",
                "json",
                "-l",
                ",".join(f"{k}={v}" for k, v in labels.items()),
            ]
            pods = json.loads(kubectl(cfg, pods_args, capture=True, retry_transient=True))["items"]
            found += [p["metadata"]["name"] for p in pods if p["metadata"].get("deletionTimestamp")]
    return found


def dex_discovery_answer(route: access.Route, issuer_url: str) -> Callable[[], str | None]:
    """Probe Dex's discovery document through `route` (the edge, for an ingress route) with a short timeout."""
    url = f"{issuer_url.rstrip('/')}/.well-known/openid-configuration"
    session = route.session()

    def answer() -> str | None:
        try:
            reply = session.get(url, timeout=SETTLE_PROBE_TIMEOUT, allow_redirects=False)
        except requests.exceptions.SSLError:
            raise  # a broken trust setup is not a slow Dex
        except requests.RequestException as exc:
            return f"{type(exc).__name__} from {url}"
        return None if reply.status_code == 200 else f"HTTP {reply.status_code} from {url}"

    return answer


def sign_in_with_stub(
    route: access.Route, url: str, login: str, stub: str
) -> tuple[requests.Session, requests.Response]:
    """Open `url` and follow redirects to the end, signing in as `login` at the stub.

    The response is the last one: the page `url` serves once signed in, or
    Dex's error page when the connector refused the login.
    """
    browser = route.session()
    browser.mount(f"https://{stub}", StubAuthorize(login))
    return browser, browser.get(url, timeout=REQUEST_TIMEOUT)


def log_skip() -> None:
    log.info(
        f"Skipping the Dex perimeter checks: Dex does not point at {STUB_NAME}; "
        "set spec.identity.github.host to it (see the e2e profile in the PR description)."
    )
