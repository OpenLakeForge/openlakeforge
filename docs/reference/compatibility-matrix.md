<!--
This file is generated from release/component-catalog.yaml. Do not hand-edit
the tables below -- regenerate with:

    olf release compatibility-matrix --output docs/reference/compatibility-matrix.md

(or `uv run --project tools/olf olf release compatibility-matrix --output ...`
from the repo root). The same command produces the copy embedded in every
release bundle by .github/workflows/release.yml, so this file always matches
what a tagged release publishes as of the last catalog update.
`olf check all` fails if this checked-in file drifts from a fresh render;
regenerate it whenever release/component-catalog.yaml changes.
-->

# OpenLakeForge 0.9.0-beta.1 compatibility matrix

Generated from `release/component-catalog.yaml`. Every version below is the exact input pinned for this release; see [docs/reference/component-catalog.md](component-catalog.md) for the update process.

## Platform

| Component | Required version |
| --- | --- |
| Terraform | >= 1.11.0 |

## Project revision runtime contract

A ProjectRevision built for any accepted contract version activates on this distribution without a rebuild, whatever distribution version built it. A revision outside the range must be rebuilt (ADR 0012).

| Current contract | Accepted contracts |
| --- | --- |
| 2 | 1, 2 |

## Terraform providers

The tracked/approved version for each provider. Individual Terraform roots can lock an older compatible version (below) -- consult that table for the exact version actually applied to a given target.

| Provider | Tracked version |
| --- | --- |
| hashicorp/aws | 6.62.0 |
| hashicorp/azurerm | 4.77.0 |
| hashicorp/helm | 3.2.0 |
| hashicorp/kubernetes | 2.38.0 |
| hashicorp/random | 3.9.0 |
| hashicorp/tls | 4.3.0 |
| ovh/ovh | 2.26.0 |
| scaleway/scaleway | 2.94.1 |

### Terraform providers by root

The exact version `.terraform.lock.hcl` pins for each root -- what a consumer of that target actually gets, not the tracked version above.

| Provider | infra/terraform/environments/aws-poc/.terraform.lock.hcl | infra/terraform/environments/azure-poc/.terraform.lock.hcl | infra/terraform/environments/local/.terraform.lock.hcl | infra/terraform/environments/s3-cloud/.terraform.lock.hcl | infra/terraform/foundations/aws-eks/.terraform.lock.hcl | infra/terraform/foundations/azure-aks/.terraform.lock.hcl | infra/terraform/foundations/ovhcloud-mks/.terraform.lock.hcl | infra/terraform/foundations/scaleway-kapsule/.terraform.lock.hcl |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| hashicorp/aws | 6.62.0 |  |  |  | 6.62.0 |  |  |  |
| hashicorp/azurerm |  |  |  |  |  | 4.77.0 |  |  |
| hashicorp/helm | 3.2.0 | 3.2.0 | 3.1.1 | 3.2.0 |  |  |  |  |
| hashicorp/kubernetes | 2.38.0 | 2.38.0 | 2.38.0 | 2.38.0 |  |  |  |  |
| hashicorp/random | 3.9.0 | 3.9.0 | 3.9.0 | 3.9.0 |  | 3.9.0 |  |  |
| hashicorp/tls |  |  |  |  | 4.3.0 |  |  |  |
| ovh/ovh |  |  |  |  |  |  | 2.26.0 |  |
| scaleway/scaleway |  |  |  | 2.94.1 |  |  |  | 2.94.1 |

## Helm charts

| Chart | Version |
| --- | --- |
| cert-manager | v1.21.3 |
| dagster | 1.13.31 |
| openmetadata | 2.1.2 |
| openmetadata-dependencies | 2.1.2 |
| polaris | 1.9.0 |
| seaweedfs | 4.59.0 |
| superset | 0.15.5 |
| traefik | 41.6.1 |
| trino | 1.45.0 |

## Managed toolchain

Terraform, Helm, kubectl, and kind are provisioned by `olf toolchain` rather than installed by the consumer; versions below are what the current release provisions.

| Tool | Version |
| --- | --- |
| helm | 3.18.6 |
| kind | 0.32.0 |
| kubectl | 1.31.4 |
| terraform | 1.16.4 |

## Container images

| Image | Reference |
| --- | --- |
| agent_sandbox_controller | `registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1.0.15@sha256:31481ec7aaa0f41dfa051be08dd1229c33b2e81eb2c5cc6229ede91bd1f3a6f0` |
| bergman | `ghcr.io/hupe1980/bergman:0.8.0@sha256:e0ffa6d79d1764cee20a296e7c6ce3c71693b2d510d54341d5ac3a0d1eb851db` |
| cert_manager_acmesolver | `quay.io/jetstack/cert-manager-acmesolver:v1.21.3@sha256:c8c1225bb2fe8ab37a330b77f0d8c2ee6a41210fcb54fc07ca606ab9a022b8b7` |
| cert_manager_cainjector | `quay.io/jetstack/cert-manager-cainjector:v1.21.3@sha256:083d0e906f8eb44e255fe4ff817ae54e49f9ed82e22f1011bb4e9e4f4b8a641f` |
| cert_manager_controller | `quay.io/jetstack/cert-manager-controller:v1.21.3@sha256:9f4f96a33c7774cef24466fcd85031997531a03a8d117f151126baa8d1290dcc` |
| cert_manager_startupapicheck | `quay.io/jetstack/cert-manager-startupapicheck:v1.21.3@sha256:1c519d4afca1413d1e4ccd78bdc756184418ab55a34569a3b3de39d32f9974e1` |
| cert_manager_webhook | `quay.io/jetstack/cert-manager-webhook:v1.21.3@sha256:055ac8e9de6a0ba6763794838fe38944acc650f68ebe1b01dd8be079e580f458` |
| dagster_busybox | `docker.io/busybox:1.28@sha256:141c253bc4c3fd0a201d32dc1f493bcf3fff003b6df416dea4f41046e0f37d47` |
| dagster_control_plane | `docker.io/dagster/dagster-celery-k8s:1.13.31@sha256:30b8078e9a1a100b5c02e842154c5a3d43e2181452a1578004f77e8ca16a6758` |
| dex | `ghcr.io/dexidp/dex:v2.46.1@sha256:65b72ca0f4b0bf6d4ada84ec21da8851782563404ac7b8f926923d27ceced9ab` |
| fluent_bit | `fluent/fluent-bit:5.2.0@sha256:e2718c47aaab7d99587fdffe78818549bdd09dee5e30a9199d2ff3da6e2c7628` |
| k8s_bootstrap | `alpine/k8s:1.31.13@sha256:7a319b15cfc99c9aaa27ec9891d6b4ca24632b795908591c7b0ba89b03549e0a` |
| kube_state_metrics | `registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.20.0@sha256:42cfe3723a5f058171c627537fb57a3ea0f26e4380fa18555a95cb1a1b4cfc5b` |
| oauth2_proxy | `quay.io/oauth2-proxy/oauth2-proxy:v7.15.6@sha256:c3415e8660af553f5e18f5d90db050614c02493c0ac6260ac59442f6d9b12048` |
| openmetadata_ingestion | `docker.io/openmetadata/ingestion-base:2.1.2@sha256:b89e1eafd0b277dd04e1c7b1b1c5ffc000110a0b5adb0676cbcec5fec45e8fef` |
| openmetadata_server | `docker.io/openmetadata/server:2.1.2@sha256:0a9eebfc52f076373d3e4b2fb7cc9986b638f0ee3d75a2ef532ee3eee2ced515` |
| opensearch | `opensearchproject/opensearch:3.3.2@sha256:798cf28e226a32f5c928dd1ed9478dd3a33d2212176aad3679020088ad3afa1a` |
| platform_api | `ghcr.io/openlakeforge/openlakeforge/platform-api:0.9.0-beta.1@sha256:c86ff08178932b6dda96c7b6f6a311a673cd6dae05ba72a2391f65a18607c421` |
| polaris | `apache/polaris:1.9.0@sha256:bc548500f5ba8e798b7f8e107ad0b8fbd5b5c6d0c5437f56c5ca101219b796d0` |
| polaris_admin_tool | `apache/polaris-admin-tool:1.9.0@sha256:9ec2467615132f6a837b13fcbb8be23d770c0ffa5a8bb90faf8ebdf513ab14a0` |
| portal | `ghcr.io/openlakeforge/openlakeforge-portal:0.7.12@sha256:ba62a2974578c94335831d22c0a1e0af43c5b46afc05e04805f24a8a694f977e` |
| postgres | `postgres:18.7-alpine@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71` |
| project_code_base | `python:3.12.16-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76` |
| prometheus | `prom/prometheus:v3.13.5@sha256:aafa9d694e6a883c02db516d9f6e5b84e14195f49a2a6456a4cca815edda72b9` |
| seaweedfs | `chrislusf/seaweedfs:4.59@sha256:99e4fa17c0e5e449e75faa67957a6216b4c342f9c5ab868474c25d5f028c3aef` |
| superset | `ghcr.io/openlakeforge/openlakeforge/superset:0.5.1-alpha.3@sha256:e884c3ee1c3fa9ad78685a6867b9b809a125661df76b65f19dc17e2057b3698b` |
| superset_base | `apache/superset:7.0.0rc3@sha256:7b1737c55350b1c744879ec99d5faccd472d16d55097ae6d9e8cd43e62bd1c77` |
| superset_init | `apache/superset:dockerize@sha256:afe59523a6c8774c3b16d0f44146b2e52f327a7d26a47b4cc63b904fcdedf057` |
| superset_redis | `docker.io/redis:7.4.12-bookworm@sha256:19f8c410eb398a34e767a57c9fd37cb9fb6e8c7b34439db8e8b856d861c10669` |
| traefik | `docker.io/traefik:v3.7.23@sha256:b6dce0b5902ca369f049d44a97f4932856472682764e2572f760694a9e61c968` |
| trino | `trinodb/trino:484@sha256:2704eb53935af5e582d63d6033e9bf99d20c325e9b0e30b1016ef59a4773979f` |

## Cloud services (deployment targets)

| Target | Kubernetes foundation | Object storage | Catalog | Managed database |
| --- | --- | --- | --- | --- |
| Local | kind | SeaweedFS (in-cluster), STS on | Polaris (in-cluster) | PostgreSQL (in-cluster) |
| Azure POC (preview) | AKS | SeaweedFS (in-cluster), STS on | Polaris (in-cluster) | PostgreSQL (in-cluster) |
| AWS POC (preview) | EKS | S3 | AWS Glue | RDS PostgreSQL |
| Scaleway | Kapsule | Scaleway Object Storage (S3-compatible), STS off | Polaris (in-cluster) | PostgreSQL (in-cluster) |
| OVHcloud | Managed Kubernetes (MKS) | OVHcloud Object Storage (S3-compatible), STS off | Polaris (in-cluster) | PostgreSQL (in-cluster) |
| On-prem | your K3s cluster | SeaweedFS (in-cluster) or your S3-compatible store, STS off | Polaris (in-cluster) | PostgreSQL (in-cluster) |

Trino reaches a Polaris catalog's data files in one of two modes (ADR 0019 D4); the catalog is keyless in both. On a store with STS (SeaweedFS), Trino holds no storage key and Polaris vends table-scoped credentials (provider contract `stages.<stage>.storage.sts_endpoint`). On a store without STS, Trino reads with the stage's key from a Secret; the contract accepts that only for the generic S3-compatible adapter, the local root proves it against SeaweedFS's S3 port (`storage_sts = false`), and no external store is qualified for it. AWS on Polaris (#681) is not qualified yet.

## Supported upgrade paths

OpenLakeForge is in the Beta lifecycle stage (see [releasing.md](../release/releasing.md#lifecycle-stages)): forward migration within the beta line is best effort, with migration notes published in `CHANGELOG.md` for every tag, and the upgrade drill gates each tag. The promise covers the `local`, `onprem`, `scaleway` and `ovhcloud` providers; `aws` and `azure` are preview. Until the stable support window is declared, only the latest release is maintained; there is no supported upgrade path guarantee prior to `v0.1.0-alpha.1`.

Platform state written before v0.3 is not supported: `olf` refuses its schema `2.0.0` provider contract. Upgrade from state written by v0.3 or later. Older state keeps its shared services in the `lakehouse` namespace, which the platform apply refuses to replace: migrate the SeaweedFS, PostgreSQL and Polaris data into the current shared namespace by hand, then run `olf infra deploy --phase platform`, or run it with `--allow-stage-removal` to start over and lose that data.
