# Terraform

Terraform owns environment assembly and reusable platform modules.

Implemented structure:

```text
infra/terraform/
├── foundations/     local-kind, aws-eks, azure-aks, scaleway-kapsule, ovhcloud-mks
├── environments/    local (also on-prem), aws-poc, azure-poc,
│                    s3-cloud (Scaleway and OVHcloud)
└── modules/         access, analytics, catalog, contracts, governance, identity,
                     observability, orchestration, query, security, storage
```

The local foundation root creates the kind cluster. The Azure foundation root
creates the AKS cluster and ACR registry. The AWS foundation root creates the
VPC, EKS cluster, node group, ECR registries, and EKS Pod Identity readiness.
The Scaleway and OVHcloud foundation roots create a managed Kubernetes cluster.
On-prem has no foundation: you bring the cluster.
Environment roots then deploy OpenLakeForge into the selected cluster through
the Kubernetes and Helm providers. Static, non-secret Helm chart values live in
`../helm/values/local`; Terraform modules overlay the dynamic contract values
and Secret references. Azure reuses the in-cluster service implementations while
AWS swaps storage, metadata PostgreSQL, and catalog dependencies for managed
services. Scaleway and OVHcloud also keep the services in-cluster, with the
provider's object storage ([Scaleway](../../docs/guides/cloud/deploy-to-scaleway.md),
[OVHcloud](../../docs/guides/cloud/deploy-to-ovhcloud.md)).

Each environment root normalizes its provider contracts in `contracts.tf`.
Those typed contract objects are the source of truth for storage, catalog,
metadata database, artifacts, secrets, identity, access, observability, query,
orchestration, reporting, and governance boundaries.

## Local workflow

```bash
uv run --project tools/olf --locked olf infra deploy --provider local --phase foundation
uv run --project tools/olf --locked olf infra deploy --provider local
uv run --project tools/olf --locked olf infra destroy --provider local
uv run --project tools/olf --locked olf infra destroy --provider local --phase foundation
```

`olf infra deploy --provider local --phase foundation` runs `terraform init` and
`terraform apply` in `infra/terraform/foundations/local-kind`. Terraform owns
the local kind cluster lifecycle while the cluster definition remains in
`infra/kind/local`.

`olf infra deploy --provider local` runs two platform phases:

```bash
uv run --project tools/olf --locked olf infra deploy --provider local --phase platform
uv run --project tools/olf --locked olf infra deploy --provider local --phase artifacts
```

`olf infra deploy --provider local --phase platform` runs `terraform init` and a
normal `terraform apply` in `infra/terraform/environments/local`. Terraform
owns:

- Kubernetes namespace creation
- SeaweedFS, Polaris, Trino, and Superset Helm releases
- Dagster Helm release
- dynamic Helm values passed to those releases
- local generated credentials
- Kubernetes Secrets used as service contracts
- SeaweedFS bucket creation jobs
- Polaris catalog and Trino principal bootstrap jobs
- Polaris Floe principal bootstrap credentials for the per-domain Floe Jobs
- shared local PostgreSQL for Dagster, OpenMetadata, and Superset metadata
- Dagster webserver, daemon, domain product code servers, and Kubernetes run launcher
- Superset webserver and worker
- OpenMetadata, Polaris service metadata, and catalog ingestion plumbing
- SeaweedFS S3, Filer, and Master services for local object storage and inspection

`olf infra deploy --provider local --phase artifacts` owns the local/CD artifacts:

- catalog namespace reconciliation
- project-code image build/load
- product Superset report import
- OpenMetadata domain, data-product, Bronze, Silver, and Gold metadata from domain YAML files
- Dagster rollout after dynamic artifacts are available

Terraform state is local and contains generated development credentials. Treat
state files as sensitive; they are gitignored.

No Vault, Lake Formation or cloud secret manager integration is implemented.
Ingress and TLS come from
[`spec.access`](../../docs/reference/deployment-profile.md#specaccess). `olf`
keeps state remotely for Scaleway and OVHcloud, and for on-prem when the profile
asks ([CLI reference](../../docs/reference/cli.md)).

## Azure AKS POC workflow

```bash
uv run --project tools/olf --locked olf infra deploy --provider azure --phase foundation
uv run --project tools/olf --locked olf infra deploy --provider azure
uv run --project tools/olf --locked olf infra e2e run --env azure
uv run --project tools/olf --locked olf infra destroy --provider azure
uv run --project tools/olf --locked olf infra destroy --provider azure --phase foundation
```

`olf infra deploy --provider azure --phase foundation` runs Terraform in
`infra/terraform/foundations/azure-aks` to create the AKS cluster, ACR registry,
AKS-to-ACR `AcrPull` role assignment, and AKS OIDC / Workload Identity
readiness. The wrapper then runs `az aks get-credentials`.

The resource group, region and API allow-list come from the profile, and the
node VM size from `AZURE_NODE_VM_SIZE`; see the
[Azure guide](../../docs/guides/cloud/deploy-to-azure.md#3-configure-the-resource-group-and-nodes).
`olf` passes them to Terraform as variables and does not read a tfvars file.
With `create_resource_group: false`, Terraform reads the resource group as
data, creates AKS and ACR inside it, and leaves the group untouched during
foundation destroy.

`olf infra deploy --provider azure` runs:

```bash
uv run --project tools/olf --locked olf infra deploy --provider azure --phase platform
uv run --project tools/olf --locked olf infra deploy --provider azure --phase artifacts
```

`olf infra deploy --provider azure --phase platform` deploys the Superset image pinned
in `release/component-catalog.yaml` from GHCR; nothing is built or pushed for it.
`olf infra deploy --provider azure --phase artifacts` reconciles catalog namespaces, builds and
pushes the project-code image, imports Superset reports, deploys OpenMetadata metadata,
and restarts Dagster.

The Azure POC keeps SeaweedFS, PostgreSQL, Polaris, and Kubernetes Secrets
in-cluster. Azure Blob/ADLS, Azure PostgreSQL Flexible Server, Key Vault,
managed identity-backed runtime auth, ingress, DNS, and TLS are future phases,
not active POC implementations.

## AWS EKS POC workflow

```bash
uv run --project tools/olf --locked olf infra deploy --provider aws --phase foundation
uv run --project tools/olf --locked olf infra deploy --provider aws
uv run --project tools/olf --locked olf infra e2e run --env aws
uv run --project tools/olf --locked olf infra destroy --provider aws
uv run --project tools/olf --locked olf infra destroy --provider aws --phase foundation
```

`olf infra deploy --provider aws --phase foundation` runs Terraform in
`infra/terraform/foundations/aws-eks` to create the VPC, EKS cluster, managed
node group, EKS add-ons, ECR repositories, and EKS Pod Identity add-on/roles.
The wrapper then runs `aws eks update-kubeconfig`.

`olf infra deploy --provider aws` runs:

```bash
uv run --project tools/olf --locked olf infra deploy --provider aws --phase platform
uv run --project tools/olf --locked olf infra deploy --provider aws --phase artifacts
```

`olf infra deploy --provider aws --phase platform` deploys the Superset image pinned
in `release/component-catalog.yaml` from GHCR; nothing is built or pushed for
it. The AWS platform root creates S3
medallion and ops buckets, RDS PostgreSQL, product-layer Glue
databases/namespaces, Pod Identity workload access, and the shared Helm
services on EKS.

`olf infra deploy --provider aws --phase artifacts` reconciles catalog namespaces, builds and
pushes the project-code image, imports Superset reports, deploys OpenMetadata metadata,
patches Dagster images, and restarts Dagster workloads.

The AWS POC keeps Trino as the query path. Athena, Secrets Manager, External
Secrets, Lake Formation, ingress, DNS, TLS, and remote state are not
implemented on AWS.
