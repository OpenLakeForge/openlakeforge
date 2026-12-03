"""Canonical user-authored lakehouse code for OpenLakeForge.

``lakehouse_code/`` is the provider-neutral, descriptor-driven contract between
data teams and the OpenLakeForge platform:

- ``governance.yml`` — the ``Governance`` descriptor: domains, and the data products nested under them.
- ``bronze/<source>/source.yaml`` — per-source ``Source`` descriptors and the
  dlt extract code that lands each source's resources in Bronze.
- ``silver/floe.yml``, ``silver/sources.yml``, ``silver/<domain>/domain.yml``
  and ``silver/<domain>/contracts/`` — the Floe project, its Bronze sources,
  and each domain's defaults and entity contracts.
- ``gold/`` — the Gold dbt project, with a folder of models per product
  under ``gold/models/<product>/``.
- ``dashboards/superset/<product>/`` — Superset report bundles.
- ``pipelines/definitions.py`` — the Dagster code location, built from the
  descriptors above.
- ``pipelines/products.py`` — per-product overrides (a cadence, say); a
  product needs an entry only to depart from its defaults.

The canonical inventory loader is ``openlakeforge_core.load_lakehouse_inventory``.
"""
