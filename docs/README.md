# OpenLakeForge documentation

OpenLakeForge is an open-source lakehouse you run entirely in your own
infrastructure, small enough for one data team to operate.
These pages show how to install it, build data products on it, and deploy it
to AWS, Azure, Scaleway, OVHcloud or your own K3s cluster.

New to OpenLakeForge? Read the [Introduction](get-started/introduction.md),
run the [Quickstart](get-started/quickstart.md), then follow the
[Tutorial](tutorial/01-tour-the-platform.md) from lesson 1.

| I want to | Go to |
| --- | --- |
| Know what OpenLakeForge is and whether it fits | [Introduction](get-started/introduction.md) |
| Run it on my machine | [Quickstart](get-started/quickstart.md) |
| Learn the vocabulary | [Concepts](get-started/concepts.md) |
| Build my first data product | [Tutorial](tutorial/01-tour-the-platform.md) |
| Add sources, domains and products | [Build and manage data products](guides/data-products.md) |
| Load an API or a database incrementally | [Load an external source incrementally](guides/incremental-sources.md) |
| Configure a local install | [Install and configure a local deployment](guides/local-installation.md) |
| Deploy to a cloud | [AWS](guides/cloud/deploy-to-aws.md), [Azure](guides/cloud/deploy-to-azure.md), [Scaleway](guides/cloud/deploy-to-scaleway.md) or [OVHcloud](guides/cloud/deploy-to-ovhcloud.md) |
| Deploy to my own Kubernetes cluster | [Deploy to your own cluster](guides/deploy-to-your-cluster.md) |
| Control who can sign in | [Connect GitHub](guides/identity/connect-github.md) |
| Promote from DEV to PROD in CI | [CI/CD and environment promotion](guides/promote-dev-to-prod.md) |
| Fix a failing deployment | [Troubleshooting](guides/troubleshooting.md) |
| Look up a command or field | [CLI](reference/cli.md), [Deployment Profile](reference/deployment-profile.md), [Descriptors](reference/descriptors.md), [Runtime API](reference/runtime-api.md) |
| Understand how it works | [Architecture](architecture/overview.md) |

To change OpenLakeForge itself, start with the contributor guide,
[AGENTS.md](../AGENTS.md). Maintainer material such as the
[architecture decision records](adr/README.md) stays in the repository.
