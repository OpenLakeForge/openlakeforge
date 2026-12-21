# Beta exit demo

The script for the v0.8 beta exit gate (#339): one demo, run start to finish
with no manual repair on a fresh Scaleway deployment, a fresh OVHcloud
deployment and the self-installed 3-node K3s lab (#804, #1600). The same
script is the sales demo for data teams. Provider credits pay for each cloud
session. Keep each session to the scenes below, and end it with the
[leftover check](#7-tear-down-and-check-for-leftovers).

Describe the clouds as "EU-headquartered providers, EU regions". Name the
known limits instead of claiming full sovereignty: images are pulled from
GHCR, and the default sign-in goes through GitHub, via Dex. Make no
certification claim that was not checked for the products used.

## What runs today

The scenes follow #339. Some of the commands it names do not exist, so the
script uses what the platform has today and names each gap:

| Scene | In #339 | Runs as | Gap |
| --- | --- | --- | --- |
| 1 | Sign-in; an analyst reaches Superset and is refused Dagster | The same | None |
| 2 | `olf bench run --workload tpcds` from Bronze to a dashboard, with the time it took | The example products run through `olf infra product run`; `olf runs list` shows each run's duration | No TPC-DS workload exists in OpenLakeForge or in `openlakeforge-bench`, and `olf` has no `bench` command |
| 3 | Grafana follows the run; an injected Floe rejection fires an alert | The Portal's Monitoring pages follow a failed run; the failure posts an alert to GitHub Discussions | The failure is the [monitoring walkthrough](../guides/operations/monitoring-walkthrough.md)'s: Floe rebuilds Silver, then dbt refuses the run. It is not a Floe rejection |
| 4 | `olf users grant/revoke`; upgrade and restore with no data loss | A GitHub team change; an upgrade checked by `olf infra e2e durability`; backup and restore | There is no `olf users` command: roles come from GitHub teams, and a change takes 4 to 5 minutes. `olf infra e2e durability` refuses `onprem`, so on K3s the check is a row count |
| 5 | The monthly cost of each size | The cost tables of the deploy guides | None |

## Before a session

Do these once, before the first session:

| Need | Where |
| --- | --- |
| A GitHub organization with the four role teams mapped, and two people: one in the `platform-admin` team and one in the `analyst` team | [Map teams to roles](../guides/identity/map-teams-to-roles.md) |
| A domain whose DNS you control, for the published routes | [`spec.access`](../reference/deployment-profile.md#specaccess) |
| A private repository with Discussions turned on and an `Alerts` category, and the OpenLakeForge GitHub App installed on it with `Discussions: write` | [Send alerts to GitHub Discussions](../guides/operations/alerts.md#send-alerts-to-github-discussions) |
| The provider's credentials | [Scaleway](../guides/cloud/deploy-to-scaleway.md#1-authenticate), [OVHcloud](../guides/cloud/deploy-to-ovhcloud.md#1-authenticate), [K3s](../guides/deploy-to-your-cluster.md#prerequisites) |

Each session starts from an empty directory:

```bash
uv tool install "openlakeforge==<previous release>" --python 3.12
olf init --preset full
```

Use the latest release before the candidate, so that scene 4 can upgrade it.
If that release cannot deploy to the provider, install the candidate
instead and skip the upgrade in scene 4. Then add to `openlakeforge.yaml`
the provider block from its guide, published access, the `identity` block
from [Connect GitHub](../guides/identity/connect-github.md#turn-on-sign-in),
and one alert receiver. The sample `alerts.yml` that `olf init` writes routes
to a receiver named `on-call`:

```yaml
spec:
  access:
    base_domain: demo.example.com
    tls: acme                # K3s: see "Expose the platform" in its guide
    acme_email: ops@example.com
  observability:
    alerts:
      receivers:
        - name: on-call
          type: github-discussions
          repository: my-org/olf-alerts
          category: Alerts
```

Deploy as the provider's guide says, including the GitHub App step between
the two deploys on Scaleway and OVHcloud:

| Target | Deploy |
| --- | --- |
| Scaleway | [Deploy to Scaleway](../guides/cloud/deploy-to-scaleway.md#4-deploy) |
| OVHcloud | [Deploy to OVHcloud](../guides/cloud/deploy-to-ovhcloud.md#4-deploy) |
| K3s | [Deploy to your own cluster](../guides/deploy-to-your-cluster.md#2-deploy-and-check) |

Then check the alert route, and run the suite that the rest of the demo
relies on:

```bash
olf infra alerts test on-call -f openlakeforge.yaml
olf infra e2e run
```

The suite ends with `... e2e validation passed.` If it does not, the session
fails the gate: record why, and do not repair it by hand.

## 1. Sign in

1. As the `platform-admin` person, open `https://<base_domain>`. It sends
   you to GitHub, then shows the Portal.
2. In a private window, sign in as the `analyst` person. Open Superset:
   it opens. Open Dagster: the perimeter answers "Access is role-restricted"
   ([roles](../reference/roles-and-permissions.md)).

## 2. From Bronze to a dashboard

A fresh deployment registers the jobs but runs none. Run each example
product, then sign in on the command line and read how long each run took:

```bash
olf infra product run order_revenue --stage dev
olf infra product run customer_health --stage dev
olf infra product run inventory_reliability --stage dev
olf login
olf runs list --stage dev
```

Each `product run` waits for its run and should end in success. In Superset,
open `Sales Order Revenue`: its charts read the Gold mart the run just built.
Show the same table from the command line:

```bash
olf query --stage dev "SELECT count(*) FROM order_revenue_gold.mart_order_revenue_by_day"
```

## 3. Follow a failed run

Make the failed run of the
[monitoring walkthrough](../guides/operations/monitoring-walkthrough.md): in
Dagster, open the `order_revenue_pipeline` job, select its Silver and Gold
assets only, and launch it with the run tags
`openlakeforge/full_refresh: not-a-scope` and `floe/full_refresh: true`. Then follow its steps 1 to 5 in the Portal: the
DEV overview needs attention, the failed run, its logs and its quality
report.

The alert evaluator runs every 5 minutes. Within that time a discussion
opens in the alerts repository, with links to the incident in the Portal and
to the Dagster run. Run the product again, as in scene 2: a later successful
run resolves the failed-run incident, and the discussion closes once every
incident it holds has resolved.

## 4. Access, upgrade and restore

**Access.** Move the `analyst` person into the `data-engineer` team in
GitHub. Within 4 to 5 minutes, at their next request, Dagster opens for them
([how fast a change takes effect](../guides/identity/manage-members.md#how-fast-a-change-takes-effect)).
Move them back.

**Upgrade.** Record what the stage holds, upgrade in place, then check that
nothing was lost:

```bash
olf infra e2e durability capture --output baseline.json --stage dev -f openlakeforge.yaml
uv tool install --force "openlakeforge==<candidate>" --python 3.12
olf infra deploy
olf infra e2e durability verify --baseline baseline.json --stage dev -f openlakeforge.yaml
```

`verify` exits non-zero for any lost table, run, dashboard, entity or object,
for fewer rows, and for a changed snapshot id or a missing activation
pointer. On K3s, where it refuses `onprem`, run the `olf query` of scene 2
before and after the upgrade instead, and compare the counts.

**Restore.** Record what the stage holds and back it up, run the product
again so that the stage holds new data, then restore the backup onto the
running cluster and check it against the record:

```bash
export OLF_BACKUP_PASSPHRASE=<passphrase>
olf infra e2e durability capture --output restore-baseline.json --stage dev -f openlakeforge.yaml
olf infra backup --output ./backup -f openlakeforge.yaml
olf infra product run order_revenue --stage dev
olf infra restore --from ./backup
olf infra e2e durability verify --baseline restore-baseline.json --stage dev -f openlakeforge.yaml
```

The restore stops the stage's workloads, reloads the databases and the
buckets, and starts them again
([what restore does](../guides/backup-and-restore.md#what-restore-does)). On
K3s, compare the `olf query` count with the one before the backup.

## 5. What it costs

Show the monthly cost of each `query.size` from the guide of the provider
the demo runs on:
[Scaleway](../guides/cloud/deploy-to-scaleway.md#limitations-and-costs) and
[OVHcloud](../guides/cloud/deploy-to-ovhcloud.md#limitations-and-costs). On
K3s, the hardware is the customer's own, so there is no list price. The
measured production day of #1303 is the evidence behind those figures.

## 6. Keep the evidence

Post one comment on #339 for each target, with:

- the release and commit that were deployed, and the provider and region;
- the last line of `olf infra e2e run`;
- the `olf runs list` output of scene 2;
- the link to the alert discussion of scene 3;
- the output of `durability verify` after the upgrade and after the restore,
  or the K3s row counts;
- what the session cost, from the provider's bill;
- the leftover check below.

A scene that needed a manual step fails the gate, even if it ended well.
Record the step instead.

## 7. Tear down and check for leftovers

```bash
olf infra destroy
```

On Scaleway and OVHcloud, destroy empties the data and ops buckets once you
confirm, and keeps the state bucket. Delete the state bucket when the
session is over. Then check the console for anything left:

| Provider | Check |
| --- | --- |
| Scaleway | Kubernetes clusters, Load Balancers, Block Storage volumes, Flexible IPs, Object Storage buckets |
| OVHcloud | Managed Kubernetes, Instances (a broken node can outlive its cluster), Load Balancers, Floating IPs, Gateways, Object Storage containers and S3 users |
| K3s | Destroy deletes only `olf`'s namespaces and their PVCs. It keeps the cluster, the Terraform state and your S3 buckets, which belong to the lab |
