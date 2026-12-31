"""Identity credential exposure scan.

The identity Secrets are generated in-cluster and Terraform never reads them
(docs/architecture/identity/identity-credentials.md), so any copy of their value in
state, a ConfigMap, the diagnostics bundle or a log is a leak. The scan reads
the current values from the cluster and looks for those exact strings. A
failure names the surface and the Secret, never the value.
"""

from __future__ import annotations

import base64
import json
import re
import tempfile
import urllib.parse
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from olf.common import log
from olf.common.tooling.terraform import external_state_options
from olf.infra import k8s
from olf.infra.commands import diagnostics
from olf.infra.e2e._health import health_namespaces
from olf.infra.e2e._shell import E2EConfig, E2EError, cfg_environ, kubectl, load_provider_contracts_or_raise

# Below this a value is likelier to be an ordinary word in the haystack than a
# credential. Generated identity secrets are 32 characters.
MIN_VALUE_LENGTH = 16
# The perimeter module names its cookie Secret from a release name the contract
# does not carry (docs/architecture/identity/identity-credentials.md).
COOKIE_SECRET = ("oauth2-proxy-cookie", "cookie-secret")
# Created in-cluster by the Polaris module: "<release>-token-broker", release "polaris".
POLARIS_TOKEN_KEY_SECRET = ("polaris-token-broker", "symmetric.key")
# Created in-cluster by the OpenMetadata module: "<release>-fernet-key", release "openmetadata".
OPENMETADATA_FERNET_SECRET = ("openmetadata-fernet-key", "fernet-key")
# Generated in-cluster by Jobs, so they are in no Terraform state: (Secret, key) in the platform
# namespace, then in every scanned namespace. The database Secrets are listed because their names carry the stage.
MIGRATED_PLATFORM_SECRETS = (
    ("postgresql-admin-creds", "postgres-password"),
    ("postgresql-polaris-creds", "password"),
    ("polaris-bootstrap-credentials", "ROOT_CLIENT_SECRET"),
    ("openmetadata-admin", "admin-password"),
    ("seaweedfs-s3-creds", "AWS_SECRET_ACCESS_KEY"),
    # Not generated: your own store's key (onprem spec.storage.endpoint), which olf writes into the cluster.
    ("external-s3-creds", "AWS_SECRET_ACCESS_KEY"),
)
MIGRATED_SCANNED_SECRETS = (("superset-credentials", "secret-key"), ("superset-credentials", "admin-password"))
DATABASE_SECRET = re.compile(r"postgresql-.+-creds")
STAGE_S3_SECRET = re.compile(r"seaweedfs-.+-s3-creds")
# One Secret per Polaris principal, written by olf's bootstrap into the namespace that uses it: a stage's
# processing and deployer principals, its coordinator's catalog credential, OpenMetadata's crawler. olf pipes
# the processing one to `kubectl exec` on stdin for every Trino call, so a regression would log it.
POLARIS_PRINCIPAL_SECRET = re.compile(r"polaris-.+-creds")
POLARIS_CLIENT_SECRET_SUFFIX = "_CLIENT_SECRET"
LOG_TAIL_LINES = 2000
# A credential is redacted from an error message wherever this many of its characters appear in a row: short enough to
# catch a value Playwright cut short, long enough that ordinary text is not mistaken for one.
REDACTED_FRAGMENT = 8
REDACTED_LIMIT = 600

Surfaces = Mapping[str, str | None]


def find_exposures(credentials: Mapping[str, str], surfaces: Surfaces) -> list[str]:
    """One message per (surface, credential) pair where the surface holds the value.

    `credentials` maps a Secret label to its current value; `None` marks a
    surface that could not be read, which is skipped out loud rather than passed.
    """
    short = sorted(label for label, value in credentials.items() if len(value) < MIN_VALUE_LENGTH)
    if short:
        raise E2EError(
            f"refusing to scan for {', '.join(short)}: shorter than {MIN_VALUE_LENGTH} characters, "
            "so matches would be noise"
        )
    found: list[str] = []
    for surface, text in surfaces.items():
        if text is None:
            log.info(f"Skipping the exposure scan of {surface}: unavailable.")
            continue
        for label, value in credentials.items():
            if any(form in text for form in _forms(value)):
                found.append(f"{surface} contains the value of Secret {label}")
    return found


def _forms(value: str) -> tuple[str, ...]:
    # Kubernetes carries Secret data base64-encoded, and `-o json` and Terraform state escape quotes, backslashes and
    # newlines: those forms are leaks too. A URL carries it percent-encoded.
    return (
        value,
        base64.b64encode(value.encode()).decode(),
        json.dumps(value)[1:-1],
        urllib.parse.quote(value, safe=""),
    )


def redact(text: str, credentials: Mapping[str, str], limit: int = REDACTED_LIMIT) -> str:
    """`text` on one line, each run of it that holds part of a credential's value replaced by `<redacted:label>`, then
    cut to `limit` characters.

    Parts, not only whole values: an error message may quote a value cut short (Playwright elides long text), and a
    prefix of a credential is a leak too. Any `REDACTED_FRAGMENT` characters of a value in any of its forms mark the
    run they sit in.
    """
    text = " ".join(text.split())
    fragments: dict[str, str] = {}
    for label, value in credentials.items():
        for form in _forms(value):
            for start in range(max(len(form) - REDACTED_FRAGMENT, 0) + 1):
                fragments.setdefault(form[start : start + REDACTED_FRAGMENT], label)
    owner: list[str | None] = [None] * len(text)
    for start in range(len(text) - REDACTED_FRAGMENT + 1):
        if found := fragments.get(text[start : start + REDACTED_FRAGMENT]):
            for at in range(start, start + REDACTED_FRAGMENT):
                owner[at] = owner[at] or found
    out: list[str] = []
    for at, char in enumerate(text):
        if owner[at] is None:
            out.append(char)
        elif at == 0 or owner[at - 1] is None:
            out.append(f"<redacted:{owner[at]}>")
    redacted = "".join(out)
    return redacted if len(redacted) <= limit else redacted[: limit - 1] + "…"


def scan(credentials: Mapping[str, str], surfaces: Surfaces) -> None:
    problems = find_exposures(credentials, surfaces)
    if problems:
        raise E2EError("identity credentials are exposed:\n" + "\n".join(problems))


def check_secret_exposure(cfg: E2EConfig) -> None:
    contracts = load_provider_contracts_or_raise(cfg)
    identity = contracts["shared"]["identity"]
    log.step("Scanning state, ConfigMaps, diagnostics and logs for identity credentials...")
    namespaces = scan_namespaces(cfg, contracts)
    bundles = {f"diagnostics bundle of {ns}": _diagnostics_bundle(cfg, ns) for ns in namespaces}
    configmaps = {
        f"ConfigMaps in {ns}": _kubectl_text(cfg, ["get", "configmap", "-n", ns, "-o", "json"]) for ns in namespaces
    }
    surfaces = {**_state_surfaces(cfg), **configmaps, **bundles, **_log_surfaces(cfg, namespaces)}
    scan({**_credentials(cfg, identity), **migrated_credentials(cfg, namespaces)}, surfaces)


def secret_values(cfg: E2EConfig) -> dict[str, str]:
    """The Secret values a baseline must not hold: the identity set and the credentials moved out of Terraform."""
    contracts = load_provider_contracts_or_raise(cfg)
    return {
        **_credentials(cfg, contracts["shared"]["identity"]),
        **migrated_credentials(cfg, scan_namespaces(cfg, contracts)),
    }


def file_surfaces(paths: Sequence[Path], *, exclude: Collection[str] = ()) -> dict[str, str]:
    """Every file under `paths`, by path, except files named in `exclude`.

    Read as latin-1, which maps each byte to one character, so an ASCII value is found in a binary file such as a
    pg_dump archive exactly where it sits. Each file is read whole; a multi-gigabyte object would want
    chunked reads with an overlap of the longest value.
    """
    return {
        str(file): file.read_bytes().decode("latin-1")
        for path in paths
        for file in sorted(path.rglob("*") if path.is_dir() else [path])
        if file.is_file() and file.name not in exclude
    }


def check_files_for_exposure(
    cfg: E2EConfig, paths: Sequence[Path], *, exclude: Collection[str] = (), extra: Mapping[str, str] | None = None
) -> None:
    """Fail if a file under `paths` holds the current value of a Secret, or of one in `extra` (label to value)."""
    missing = [str(path) for path in paths if not path.exists()]
    if missing:
        raise E2EError(f"cannot scan {', '.join(missing)}: not found")
    log.step("Scanning files for Secret values...")
    scan({**secret_values(cfg), **(extra or {})}, file_surfaces(paths, exclude=exclude))


def scan_namespaces(cfg: E2EConfig, contracts: Mapping[str, Any]) -> tuple[str, ...]:
    """The shared namespace and every stage's, not only the selected one: every stage's credentials are scanned
    for, so a PROD credential leaked in PROD's namespace must be found by a run that selected DEV."""
    stages = (spec.get("namespace") for spec in (contracts.get("stages") or {}).values())
    return tuple(dict.fromkeys((*health_namespaces(cfg), *filter(None, stages))))


def _read_secret(cfg: E2EConfig, namespace: str, name: str, key: str) -> str:
    # secret_value puts the key in a JSONPath, where `.` separates fields.
    return k8s.secret_value(
        name, key.replace(".", "\\."), namespace, kube_context=cfg.kube_context, environ=cfg.environ
    )


def migrated_credentials(cfg: E2EConfig, namespaces: tuple[str, ...]) -> dict[str, str]:
    """The values of the credentials that moved out of Terraform state, by `namespace/Secret/key`.

    One that is absent (a layer that is off) or too short to scan for is left out, as in `_credentials`."""
    refs = [(cfg.platform_namespace, name, key) for name, key in MIGRATED_PLATFORM_SECRETS]
    platform_names = {name for name, _ in MIGRATED_PLATFORM_SECRETS}
    for namespace in namespaces:
        names = _secret_names(cfg, namespace)
        refs += [(namespace, name, key) for name, key in MIGRATED_SCANNED_SECRETS]
        refs += [
            (namespace, name, "postgresql-password")
            for name in names
            if DATABASE_SECRET.fullmatch(name) and name not in platform_names
        ]
        refs += [(namespace, name, "AWS_SECRET_ACCESS_KEY") for name in names if STAGE_S3_SECRET.fullmatch(name)]
        refs += [
            (namespace, name, key)
            for name in names
            if POLARIS_PRINCIPAL_SECRET.fullmatch(name)
            for key in _secret_keys(cfg, namespace, name)
            if key.endswith(POLARIS_CLIENT_SECRET_SUFFIX)
        ]
    found: dict[str, str] = {}
    for namespace, name, key in refs:
        try:
            value = _read_secret(cfg, namespace, name, key)
        except k8s.KubectlError:
            continue
        if len(value) >= MIN_VALUE_LENGTH:
            found[f"{namespace}/{name}/{key}"] = value
    return found


def _credentials(cfg: E2EConfig, identity: Mapping[str, Any]) -> dict[str, str]:
    namespace = cfg.platform_namespace

    def read(name: str, key: str) -> str:
        return _read_secret(cfg, namespace, name, key)

    specs = [spec for spec in identity.get("clients", {}).values() if "secret_ref" in spec]
    clients = [(spec["secret_ref"]["name"], spec["secret_ref"]["key"]) for spec in specs]
    # An external issuer's client Secrets are operator-provided, so they may be absent or short.
    found: dict[str, str] = {}
    known = [COOKIE_SECRET, POLARIS_TOKEN_KEY_SECRET, OPENMETADATA_FERNET_SECRET]
    for name, key in [*known, *clients]:
        try:
            value = read(name, key)
        except k8s.KubectlError:
            log.info(f"Not scanning for Secret {name}/{key}: it is not in {namespace}.")
            continue
        if len(value) < MIN_VALUE_LENGTH:
            # Operator-chosen values can be short; a short needle is noise.
            log.info(f"Not scanning for Secret {name}/{key}: its value is shorter than {MIN_VALUE_LENGTH} characters.")
            continue
        found[f"{name}/{key}"] = value
    return found


def _secret_names(cfg: E2EConfig, namespace: str) -> list[str]:
    text = _kubectl_text(cfg, ["get", "secrets", "-n", namespace, "-o", "name"])
    if text is None:
        raise E2EError(f"cannot list the Secrets in {namespace} to find the credentials to scan for")
    return sorted(line.removeprefix("secret/") for line in text.split())


def _secret_keys(cfg: E2EConfig, namespace: str, name: str) -> list[str]:
    """The Secret's key names; none when it went away after the listing, as an absent credential is left out."""
    text = _kubectl_text(cfg, ["get", "secret", name, "-n", namespace, "-o", "json"])
    return sorted(json.loads(text).get("data") or {}) if text else []


def _state_surfaces(cfg: E2EConfig) -> dict[str, str | None]:
    surfaces: dict[str, str | None] = {}
    for root in (cfg.contract_terraform_dir, cfg.foundation_terraform_dir):
        if root is None:
            continue
        _, state = external_state_options(root, cfg_environ(cfg), create=False)
        path = state or root / "terraform.tfstate"
        surfaces[f"Terraform state of {root.name}"] = path.read_text() if path.is_file() else None
    return surfaces


def _kubectl_text(cfg: E2EConfig, args: list[str]) -> str | None:
    try:
        return kubectl(cfg, args, capture=True)
    except E2EError:
        return None


def _log_surfaces(cfg: E2EConfig, namespaces: tuple[str, ...]) -> dict[str, str | None]:
    # Every pod, not a hand-picked list: a Job's pod, an oauth2-proxy replica and a
    # bootstrap pod are all places a credential could be echoed.
    surfaces: dict[str, str | None] = {}
    for namespace in namespaces:
        names = _kubectl_text(cfg, ["get", "pods", "-n", namespace, "-o", "name"])
        if names is None:
            surfaces[f"pod logs in {namespace}"] = None
        for pod in (names or "").split():
            surfaces[f"logs of {pod} in {namespace}"] = _kubectl_text(
                cfg, ["logs", "-n", namespace, pod, "--all-containers", f"--tail={LOG_TAIL_LINES}"]
            )
    return surfaces


def _diagnostics_bundle(cfg: E2EConfig, namespace: str) -> str | None:
    """What `olf infra diagnostics collect` writes for the namespace, joined into one text."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            diagnostics.collect(Path(tmp), namespace=namespace, kube_context=cfg.kube_context)
        except Exception as exc:  # an unavailable bundle is a skip, not a failure
            log.info(f"olf infra diagnostics collect failed for {namespace}: {type(exc).__name__}")
            return None
        return "\n".join(path.read_text(errors="replace") for path in sorted(Path(tmp).iterdir()))
