# Deploy to AWS

How to run your project in your own AWS account: EKS for Kubernetes, ECR for
images, S3 for storage, RDS PostgreSQL for service state and AWS Glue as the
Iceberg catalog. Your `lakehouse_code/` does not change; only the Deployment
Profile does.

> [!WARNING]
> AWS is a preview. It runs a subset of local's platform modules (no network
> policy, identity, ingress or node log collector). It has passed the
> end-to-end suite in a test account but is not production-hardened, and it
> creates billable resources.
> Read [Limitations and costs](#limitations-and-costs) first, and tear it
> down when you are done.

## Prerequisites

- An initialized project (`olf init`) and `olf` installed as in
  [Install and configure a local deployment](../local-installation.md).
- A running Docker engine: the deploy builds and pushes images.
- An AWS identity allowed to create a VPC, an EKS cluster and its node group,
  an ECR repository, a KMS key, IAM roles and EKS Pod Identity associations,
  an RDS instance with its Secrets Manager master-password secret, S3
  buckets and Glue databases. `AdministratorAccess` in a
  dedicated account is the simplest choice.

You do not need the AWS CLI, Terraform, Helm or kubectl: `olf` uses the AWS SDK
and its own pinned tools.

## 1. Authenticate

`olf` reads credentials through the AWS SDK, from the first source it finds:

| Source | How |
| --- | --- |
| Automation credentials | `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`, a web identity token (GitHub Actions OIDC), a container role or an EC2 instance profile |
| An existing AWS profile | `olf infra auth login --provider aws --profile <name>` |
| IAM Identity Center (SSO) | `olf infra auth login --provider aws --start-url <portal URL> --sso-region <region>` |

Automation credentials outrank a session saved by `olf infra auth login`, so
an unattended deploy on a host that also holds a saved session runs as the
host's workload identity. That includes an EC2 instance profile, which sets no
environment variable: `olf` asks the instance metadata service for it before
it uses a saved session.

For IAM Identity Center, the start URL is your AWS access portal URL, and
`--sso-region` is the region of your Identity Center instance, which can
differ from the region you deploy to. The command opens a browser to approve
the device; add `--no-browser` to print the URL and code instead. With no
option at all, `olf infra auth login --provider aws` reuses the `default` profile, or
asks for the start URL.

Check which identity `olf` will use:

```bash
olf infra auth status --provider aws
```

## 2. Point the profile at AWS

Edit `openlakeforge.yaml`:

```yaml
spec:
  provider:
    type: aws
    region: eu-west-1
  stages:
    dev:
      enabled: true
```

- `region` is where everything is created. Without it, `AWS_REGION` applies,
  then `eu-west-1`.
- Delete any `access:` block: the cloud publishes no routes, and an `access:`
  block would require `spec.identity`.
- Leave out `spec.identity`. The cloud deployment publishes no routes, so
  there is nothing to sign in to: you reach the services with `olf infra forward`
  from your machine, and authentication stays off.
- Keep DEV as the only stage: the cloud guides are validated with one stage.

```bash
olf profile validate --project .
```

## 3. Optional configuration

Everything but the API allow-list below has a default. Override with
environment variables in the shell that runs `olf`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `AWS_CLUSTER_NAME` | `eks-openlakeforge`, or the name an existing deployment already uses | EKS cluster name, also the prefix of the IAM roles |

Set the same values for every later command, including `olf infra e2e run` and
`olf infra destroy`: they find the cluster by its name.

The EKS API's public endpoint accepts connections only from the addresses you
list in `spec.cluster.api_access_cidrs`: the machine or CI runner that runs
`olf`. The nodes reach the API through its private endpoint inside the VPC.
There is no default: `olf` refuses to deploy without it. To tag every resource
as well, for cost tracking or because your organization requires it, add
`spec.provider.tags`. To pin the Kubernetes version, set
`spec.cluster.kubernetes_version`. To choose the node type, the node count and the
disk, set [`spec.cluster.nodes`](../../reference/deployment-profile.md#specclusternodes):
without it the group has 3 `m7i.large` nodes, and can be scaled by hand from 1 to 4.

```yaml
spec:
  provider:
    type: aws
    region: eu-west-1
    tags:
      Project: openlakeforge
      Owner: you@example.com
  cluster:
    api_access_cidrs: [203.0.113.10/32]
    nodes:                      # optional
      type: m7i.large
      count: 3
```

Replace `203.0.113.10/32` with your own public address. The fields are defined
in the [profile reference](../../reference/deployment-profile.md#specprovider).
`olf` refuses a Terraform variables file (`AWS_TFVARS_FILE`, a
`sandbox.tfvars` or `--var-file`) and names the profile field for each
variable in it.

## 4. Deploy

```bash
olf infra deploy
```

It runs three phases, which you can also run one at a time with `--phase`:

| Phase | Creates |
| --- | --- |
| `foundation` | VPC with two public subnets, EKS and its node group, a KMS key for Kubernetes Secrets, an ECR repository, IAM roles |
| `platform` | S3 buckets, Glue databases, RDS PostgreSQL, Trino, Dagster; Superset and OpenMetadata with the Full preset |
| `artifacts` | Builds and pushes the project-code image to ECR and deploys your data products |

Creating the EKS cluster takes most of the time. If this shell still exports
`PROJECT_CODE_IMAGE_REPOSITORY` from a local promotion, unset it: the cloud
pushes to its own ECR.

## 5. Open and validate the platform

The cloud deployment has no public endpoint. Port-forward the services to
your machine, on the same ports as locally (Dagster on
`http://localhost:3000`, Trino on `8080`, Superset on `8088`, OpenMetadata on
`8585`), and stop with Ctrl-C:

```bash
olf infra forward
```

Run the end-to-end suite after you stop `olf infra forward`: `olf` runs one command
at a time, and the suite opens its own port-forwards.

```bash
olf infra e2e run --env aws
```

It launches every product's job on EKS, checks the Silver and Gold tables
through Trino and Glue, and on Full also the dashboards and OpenMetadata. It
ends with `... e2e validation passed.`

## 6. Tear down

```bash
olf infra destroy
```

It removes the platform (RDS, buckets, Helm releases), then the foundation
(EKS, ECR with its images, networking). Run it from the same machine and
project as the deploy: Terraform state is local (see below). With `--phase`,
destroy `platform` before `foundation`; the foundation refuses to go first.

## Limitations and costs

| Area | Today |
| --- | --- |
| Access | No ingress, DNS, TLS or sign-in. Services are reached with `olf infra forward` only, by whoever has credentials to the cluster, with no OpenLakeForge sign-in in front of them. |
| Stages | Validated with DEV only. |
| State | Terraform state stays on your machine under `~/.openlakeforge`. There is no remote backend, so losing that directory loses the ability to update or destroy the deployment with `olf`. |
| Secrets | Generated service passwords live in Kubernetes Secrets, encrypted with the foundation's KMS key, and in the local Terraform state. |
| Network | Nodes run in public subnets with public IPs and reach the EKS API through its private endpoint. The public endpoint accepts only `public_access_cidrs`, protected by IAM authentication. |
| Data | RDS is a single `db.t4g.micro` instance with no final snapshot on destroy. There are no backups. |
| `olf infra query` | Not supported on AWS yet. |

The main running costs are the EKS control plane, three `m7i.large` nodes and
the RDS instance, plus S3 storage and data transfer. They accrue until
`olf infra destroy` finishes.

Workload identity uses EKS Pod Identity rather than IRSA, because the
restricted test account the AWS deployment was built in denied creating an
OIDC provider. Deployments created before 0.5 keep their
`limited-eks-openlakeforge-poc` cluster name: `olf` reads it from the
foundation state.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `AWS is not authenticated` | Run `olf infra auth login --provider aws`, then `olf infra auth status --provider aws`. |
| `x509: certificate signed by unknown authority` from the SDK | A proxy intercepts TLS: `export AWS_CA_BUNDLE=/path/to/your-ca-bundle.pem`. |
| An `AccessDenied` or `UnauthorizedOperation` error | Your identity lacks a permission from the prerequisites. Organization policies (SCPs) can also require tags or names; set the tags with `spec.provider.tags` and the name with `AWS_CLUSTER_NAME`. |
| `olf infra e2e run` cannot find the cluster | Export the same `AWS_CLUSTER_NAME` as for the deploy. |

To promote revisions from CI, see
[CI/CD and environment promotion](../promote-dev-to-prod.md).
