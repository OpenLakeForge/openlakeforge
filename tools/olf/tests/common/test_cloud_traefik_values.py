"""#1620: the cloud Traefik values publish a LoadBalancer on 80/443 and redirect HTTP below the ACME solver."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_VALUES = Path(__file__).parents[4] / "infra/helm/values/scaleway/traefik.yaml"


def _load() -> dict[str, Any]:
    return yaml.safe_load(_VALUES.read_text(encoding="utf-8"))


def test_traefik_is_behind_a_load_balancer_on_80_and_443() -> None:
    values = _load()
    assert values["service"]["spec"]["type"] == "LoadBalancer"
    assert values["ports"]["web"]["exposedPort"] == 80
    assert values["ports"]["websecure"]["exposedPort"] == 443
    # The LoadBalancer carries the ports; a hostPort is the kind-only mechanism.
    assert all("hostPort" not in port for port in values["ports"].values())


def test_http_redirects_to_https_below_the_acme_solver_route() -> None:
    redirect = _load()["ports"]["web"]["http"]["redirections"]["entryPoint"]
    assert (redirect["to"], redirect["scheme"]) == ("websecure", "https")
    # The redirect is a router of its own; the solver's temporary Ingress router has a longer rule, so it
    # outranks priority 1 and /.well-known/acme-challenge/ stays answerable over plain HTTP.
    assert redirect["priority"] == 1
