#!/usr/bin/env python3
"""Chart 1 — Cluster Pod Census. Verified via `helm template` with the
project's own values files and Terraform modules: 35 pods at rest for the
Full preset with DEV and PROD and identity on, on the default two-worker kind
cluster (26 Deployments, 7 StatefulSets, 2 DaemonSet pods).
Dagster, Superset and Trino repeat per stage; the icons show one stage's pods."""

from pathlib import Path
from k8ssvg import Chart

c = Chart(
    1180,
    1780,
    "Cluster Pod Census",
    "Full preset · DEV + PROD · identity on · olf-system + one olf-<stage> per stage · kind cluster openlakeforge-local",
)

# namespace boundary
c.box(28, 92, 1124, 1658, "namespaces: olf-system (shared) + olf-<stage>", color="control", title_size=14)

ROW1, ROW2, ROW_ING, ROW_ID, ROW_OBS, ROW3 = 150, 436, 636, 836, 1040, 1240
IY1, IY2 = 46, 152  # icon y-offsets inside a row-1 card

# --- Row 1 ---
c.box(52, ROW1, 350, 258, "Dagster — 6 pods (3 per stage)", color="platform", fill="#FFFFFF")
c.icon(140, ROW1 + IY1, "deploy", "webserver", label2="dagster chart 1.13.31")
c.icon(316, ROW1 + IY1, "deploy", "daemon", label2="K8sRunLauncher")
c.icon(228, ROW1 + IY2, "deploy", "code server", label2="pipelines.definitions")

c.box(422, ROW1, 350, 258, "SeaweedFS — 4 pods", color="platform", fill="#FFFFFF")
c.icon(510, ROW1 + IY1, "sts", "master", label2=":9333")
c.icon(686, ROW1 + IY1, "sts", "volume", label2="maxVolumes 32")
c.icon(510, ROW1 + IY2, "sts", "filer", label2=":8888")
c.icon(686, ROW1 + IY2, "deploy", "s3 gateway", label2=":8333")

c.box(792, ROW1, 350, 258, "Superset — 6 pods (3 per stage)", color="platform", fill="#FFFFFF")
c.icon(880, ROW1 + IY1, "deploy", "node", label2=":8088")
c.icon(1056, ROW1 + IY1, "deploy", "worker", label2="celery, solo pool")
c.icon(880, ROW1 + IY2, "sts", "redis", label2="cache + queue")

# --- Row 2 ---
c.box(52, ROW2, 350, 180, "OpenMetadata — 2 pods", color="platform", fill="#FFFFFF")
c.icon(140, ROW2 + IY1, "deploy", "server", label2=":8585")
c.icon(316, ROW2 + IY1, "sts", "opensearch", label2="single node")

c.box(422, ROW2, 168, 180, "PostgreSQL — 1", color="platform", fill="#FFFFFF")
c.icon(506, ROW2 + IY1, "sts", "shared db", label2="metadata + catalog")

c.box(606, ROW2, 168, 180, "Polaris — 1", color="platform", fill="#FFFFFF")
c.icon(690, ROW2 + IY1, "deploy", "catalog", label2=":8181 · JDBC")

c.box(790, ROW2, 168, 180, "Trino — 2 (1 per stage)", color="platform", fill="#FFFFFF")
c.icon(874, ROW2 + IY1, "deploy", "coordinator", label2="workers: 0 · 2G heap")

c.badge(
    978,
    ROW2,
    164,
    380,
    ["35 pods", "at steady state", "", "26 Deployments", "7 StatefulSets", "2 DaemonSet pods"],
    color="control",
)

# --- Ingress row: olf-system only; routes are Ingress objects ---
c.box(52, ROW_ING, 906, 180, "Ingress — 5 pods · olf-system", color="platform", fill="#FFFFFF")
ING = [52 + 906 * (i + 0.5) / 5 for i in range(5)]
c.icon(ING[0], ROW_ING + IY1, "deploy", "traefik", label2="hostPort 80/443")
c.icon(ING[1], ROW_ING + IY1, "deploy", "cert-manager", label2="controller · local CA")
c.icon(ING[2], ROW_ING + IY1, "deploy", "cainjector", label2="cert-manager")
c.icon(ING[3], ROW_ING + IY1, "deploy", "webhook", label2="cert-manager")
c.icon(ING[4], ROW_ING + IY1, "deploy", "portal", label2="landing page")

# --- Identity row: olf-system only; present when the profile sets spec.identity ---
c.box(52, ROW_ID, 906, 180, "Identity and API — 4 pods · olf-system", color="platform", fill="#FFFFFF")
IDN = [52 + 906 * (i + 0.5) / 4 for i in range(4)]
c.icon(IDN[0], ROW_ID + IY1, "deploy", "dex", label2="GitHub sign-in")
c.icon(IDN[1], ROW_ID + IY1, "deploy", "oauth2-proxy", label2="viewer floor")
c.icon(IDN[2], ROW_ID + IY1, "deploy", "oauth2-proxy", label2="data-engineer floor")
c.icon(IDN[3], ROW_ID + IY1, "deploy", "platform API", label2="/api")

# --- Observability row: olf-system only; Prometheus and kube-state-metrics need metrics on (Full), the collector runs in Slim too ---
c.box(52, ROW_OBS, 906, 180, "Observability — 4 pods · olf-system", color="platform", fill="#FFFFFF")
OBS = [52 + 906 * (i + 0.5) / 3 for i in range(3)]
c.icon(OBS[0], ROW_OBS + IY1, "deploy", "prometheus", label2="metrics on · ADR 0024")
c.icon(OBS[1], ROW_OBS + IY1, "deploy", "kube-state-metrics", label2="metrics on · ADR 0024")
c.icon(OBS[2], ROW_OBS + IY1, "pod", "fluent-bit", label2="DaemonSet · x2 worker nodes")

# --- Row 3: ephemeral, grouped by what creates each Job ---
c.box(
    52,
    ROW3,
    1090,
    470,
    "Ephemeral workloads — created on demand, never part of the 35",
    color="ephemeral",
    fill="#FAF6FC",
    dashed=True,
)


# each sub-box spaces its own icons evenly, so a label never hangs off the group
# it belongs to (lint_charts.py enforces this)
def cols(x, w, n):
    return [x + w * (i + 0.5) / n for i in range(n)]


PER_RUN = cols(68, 434, 2)
SCHEDULED = cols(518, 608, 3)
BOOTSTRAP = cols(68, 1058, 5)
EY1 = ROW3 + 82  # icon top, upper sub-boxes
EY2 = ROW3 + 240  # icon top, first bootstrap row
EY3 = EY2 + 110  # second bootstrap row

# upper left — the per-run pair, the only Jobs tied to a pipeline run
c.box(68, ROW3 + 44, 434, 148, "Per pipeline run · Dagster creates these", color="ephemeral", title_size=13)
c.icon(PER_RUN[0], EY1, "job", "dagster run pod", variant="ephemeral", label2="TTL 1h")
c.icon(PER_RUN[1], EY1, "job", "floe job", variant="ephemeral", label2="1 per domain · TTL 1h")

# upper right — everything on a clock, whether K8s' or OpenMetadata's
c.box(518, ROW3 + 44, 608, 148, "Scheduled · cluster clock", color="ephemeral", title_size=13)
c.icon(SCHEDULED[0], EY1, "cronjob", "alert evaluator", variant="ephemeral", label2="*/5 min · with a receiver")
c.icon(SCHEDULED[1], EY1, "cronjob", "quality reconciler", variant="ephemeral", label2="*/5 min · per governed stage")
c.icon(SCHEDULED[2], EY1, "job", "OM ingestion", variant="ephemeral", label2="OM scheduler · ttl 3600s")

# lower — one-shot, created by Terraform (or a Helm hook) at platform apply; counted for one stage with
# sign-in on (the access, identity, governance and analytics layers). Superset repeats per stage and
# SeaweedFS adds three buckets per stage.
c.box(
    68,
    ROW3 + 202,
    1058,
    252,
    "Bootstrap · 20 one-shot Jobs per platform apply, one stage (Phase 2)",
    color="ephemeral",
    title_size=13,
)
BOOT = [
    ("postgresql", "2 · credentials, bootstrap"),
    ("seaweedfs", "6 · creds, 4 buckets, retention"),
    ("polaris", "2 · metastore, token key"),
    ("openmetadata", "1 · fernet key"),
    ("superset", "3 · creds, OIDC, init hook"),
    ("dex", "1 · credentials"),
    ("perimeter", "1 · cookie secret"),
    ("platform api", "2 · signing key, users"),
    ("in-cluster resolution", "1 · publishes the local CA"),
    ("cert-manager", "1 · startup check hook"),
]
for k, (name, detail) in enumerate(BOOT):
    c.icon(BOOTSTRAP[k % 5], EY2 if k < 5 else EY3, "job", name, variant="ephemeral", label2=detail)

n = c.write(str(Path(__file__).resolve().parent.parent / "chart1-cluster-pod-census.svg"))
print("chart1 svg:", n, "bytes")
