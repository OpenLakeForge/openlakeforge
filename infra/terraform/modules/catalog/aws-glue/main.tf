locals {
  rest_uri = "https://glue.${var.region}.amazonaws.com/iceberg"
  # tomap(...): see modules/catalog/polaris/main.tf's stage_catalogs comment -
  # a bare object literal here does not reliably unify with
  # var.stage_catalogs's map(object(...)) type at apply time.
  stage_catalogs = length(var.stage_catalogs) > 0 ? var.stage_catalogs : tomap({
    dev = { catalog_name = var.catalog_name }
  })
}

# No per-stage Glue catalog: this account's Glue refuses CreateCatalog for a native one, so stages share the
# default catalog and are isolated by a per-stage database name prefix (resolve_physical_names).

# Databases are reconciled in Phase 2 (ADR 0002). `removed` forgets them from state without deleting them,
# so tables survive the upgrade; drop the block once every environment has applied past this change.
removed {
  from = aws_glue_catalog_database.namespace

  lifecycle {
    destroy = false
  }
}

# A previous revision of this module created a custom aws_glue_catalog per
# stage before discovering the account rejects it (see above); this hands
# any already-applied instances back to Terraform's ordinary destroy path
# without erroring on an address that no longer exists in configuration.
removed {
  from = aws_glue_catalog.stage

  lifecycle {
    destroy = true
  }
}

removed {
  from = aws_iam_role_policy.glue_data_transfer

  lifecycle {
    destroy = true
  }
}

removed {
  from = aws_iam_role.glue_data_transfer

  lifecycle {
    destroy = true
  }
}
