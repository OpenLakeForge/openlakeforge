"""The queries of the run-usage read (ADR 0024, decision 14): peak memory and CPU, requests and limits of one run.

Four fixed instant queries, each giving one value per (pod, container) of the pods labelled with the run's ID, joined
from `kube_pod_labels`: a peak over the run's window, or a request or limit. Only the stage and the run ID vary, both
quoted, and nothing a caller sends reaches the text. No series is returned. Nothing here performs I/O.
"""

from __future__ import annotations

# The kubelet is scraped every 30 s (ADR 0024, decision 8); a 2 m rate holds four samples.
RATE_WINDOW = "2m"
SUBQUERY_STEP = "30s"
# A product's dbt Gold step is the op `<product>_dbt_gold_assets`; the runtime names it from this suffix, and it takes
# the `dbt` size. Every other step pod (Bronze, Silver) takes the `run` size.
DBT_OP_SUFFIX = "_dbt_gold_assets"
_BY = "pod, container, label_dagster_op"


def quoted(value: str) -> str:
    """A PromQL string literal: only the quote and the backslash are special in one."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def usage_queries(stage: str, run_id: str, window_seconds: int) -> dict[str, str]:
    """The queries by name (`memory_peak`, `cpu_peak`, `requests`, `limits`), each evaluated at the window's end."""
    window = f"{window_seconds}s"
    stage_matcher = f"stage={quoted(stage)}"
    # `last_over_time` keeps a pod deleted inside the window; `max by` leaves one row per pod, as `group_left` needs.
    pods = (
        "on (namespace, pod) group_left (label_dagster_op) "
        f"max by (namespace, pod, label_dagster_op) (last_over_time(kube_pod_labels{{{stage_matcher},"
        f"label_dagster_run_id={quoted(run_id)}}}[{window}]))"
    )
    containers = f'{stage_matcher},container!=""'
    sized = f'{stage_matcher},resource=~"cpu|memory"'
    memory = f"max_over_time(container_memory_working_set_bytes{{{containers}}}[{window}])"
    rate = f"rate(container_cpu_usage_seconds_total{{{containers}}}[{RATE_WINDOW}])"
    cpu = f"max_over_time({rate}[{window}:{SUBQUERY_STEP}])"
    requests = f"max_over_time(kube_pod_container_resource_requests{{{sized}}}[{window}])"
    limits = f"max_over_time(kube_pod_container_resource_limits{{{sized}}}[{window}])"
    return {
        "memory_peak": f"max by ({_BY}) ({memory} * {pods})",
        "cpu_peak": f"max by ({_BY}) ({cpu} * {pods})",
        "requests": f"max by ({_BY}, resource) ({requests} * {pods})",
        "limits": f"max by ({_BY}, resource) ({limits} * {pods})",
    }
