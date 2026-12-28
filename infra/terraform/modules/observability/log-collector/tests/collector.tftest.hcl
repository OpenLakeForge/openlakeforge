# ADR 0022 decisions 1 to 3: the DaemonSet is bounded, pinned, credentialed by
# Secret reference and routed by namespace.

mock_provider "kubernetes" {}

variables {
  namespace               = "olf-system"
  bucket                  = "ops"
  s3_endpoint_url         = "http://seaweedfs-s3.olf-system:8333"
  s3_region               = "us-east-1"
  credentials_secret_name = "log-collector-s3-creds"
  routes = {
    dev      = { namespace = "olf-dev", key_prefix = "activations/dev/logs/v2/" }
    prod     = { namespace = "olf-prod", key_prefix = "activations/prod/logs/v2/" }
    platform = { namespace = "olf-system", key_prefix = "platform/logs/v2/" }
  }
}

run "memory_and_disk_are_bounded" {
  command = plan

  assert {
    condition     = kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[0].resources[0].limits["memory"] == "256Mi"
    error_message = "the container needs a memory limit"
  }

  assert {
    condition     = length(regexall("mem_buf_limit: 16MB", kubernetes_config_map_v1.collector.data["fluent-bit.yaml"])) == 3
    error_message = "every tail input needs mem_buf_limit"
  }

  assert {
    condition = (
      length(regexall("store_dir_limit_size: 512M", kubernetes_config_map_v1.collector.data["fluent-bit.yaml"])) == 3
      && length(regexall("storage.total_limit_size: 256M", kubernetes_config_map_v1.collector.data["fluent-bit.yaml"])) == 3
      && !strcontains(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"], "store_dir_limit_size: 0")
      && length(regexall("quarantine_dir_limit_size: 128M", kubernetes_config_map_v1.collector.data["fluent-bit.yaml"])) == 3
      && length(regexall("retry_exhausted_action: quarantine", kubernetes_config_map_v1.collector.data["fluent-bit.yaml"])) == 3
      && length(regexall("retry_limit: 1000000", kubernetes_config_map_v1.collector.data["fluent-bit.yaml"])) == 3
    )
    error_message = "every S3 output needs an explicit spool limit and chunk limit, never the unlimited default"
  }
}

run "an_unbounded_spool_is_refused" {
  command = plan

  variables {
    spool_limit_size = "0"
  }

  expect_failures = [var.spool_limit_size]
}

run "an_unbounded_quarantine_is_refused" {
  command = plan

  variables {
    quarantine_limit_size = "0"
  }

  expect_failures = [var.quarantine_limit_size]
}

run "empty_missing_serializes_as_an_array" {
  command = plan

  assert {
    condition     = strcontains(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"], "type_array_key: missing")
    error_message = "the lua filter must declare missing an array so an empty one is [] not {}"
  }
}

# The test runs on a copy of the module, which cannot read the catalog;
# `olf check components` compares this default with `fluent_bit` there.
run "image_is_pinned_by_digest" {
  command = plan

  assert {
    condition     = can(regex("^fluent/fluent-bit:5\\.2\\.0@sha256:[0-9a-f]{64}$", kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[0].image))
    error_message = "the collector image must be the digest-pinned Fluent Bit 5.2.0 of the catalog"
  }
}

run "credentials_are_secret_references_only" {
  command = plan

  assert {
    condition = alltrue([
      for e in kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[0].env :
      e.value == null && e.value_from[0].secret_key_ref[0].name == "log-collector-s3-creds"
    ])
    error_message = "every credential env var must come from the Secret, never carry a value"
  }

  assert {
    condition     = !strcontains(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"], "access_key")
    error_message = "the configuration must carry no credential"
  }
}

run "each_namespace_routes_to_its_own_prefix" {
  command = plan

  assert {
    condition = (
      strcontains(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"], "path: /var/log/containers/*_olf-dev_*.log")
      && strcontains(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"], "s3_key_format: /activations/dev/logs/v2/namespace=$TAG[0]/date=$TAG[1]/hour=$TAG[2]/dev-$UUID.ndjson.gz")
      && strcontains(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"], "s3_key_format: /platform/logs/v2/namespace=$TAG[0]/date=$TAG[1]/hour=$TAG[2]/platform-$UUID.ndjson.gz")
    )
    error_message = "the input's namespace, not a record field, selects the stage prefix"
  }
}

# As a filter, `rewrite_tag` holds each record in memory after the tail input
# saved its offset, and a killed collector lost it.
run "records_are_re_tagged_inside_the_input" {
  command = plan

  assert {
    condition = alltrue([
      for input in yamldecode(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"]).pipeline.inputs :
      [for unit in input.processors.logs : unit.name] == ["record_modifier", "kubernetes", "lua", "rewrite_tag", "record_modifier"]
    ]) && !can(yamldecode(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"]).pipeline.filters)
    error_message = "every record is built and re-tagged by the input's own processors, never by a filter"
  }
}

# The key's date and hour are the tag's, which the record builder takes from each record's own time; the key holds no
# strftime time, which the plugin takes from the restart for a file left in the spool.
run "objects_are_partitioned_by_the_hour_of_their_records" {
  command = plan

  assert {
    condition = (
      strcontains(kubernetes_config_map_v1.collector.data["record.lua"], "hour = os.date(\"!%H\", ts.sec)")
      && strcontains(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"], "rule: '$date ^(\\d{4}-\\d{2}-\\d{2})$ olf-dev.$date.$hour false'")
      && length(regexall("remove_key:\n +- date\n +- hour\n", kubernetes_config_map_v1.collector.data["fluent-bit.yaml"])) == 3
      && length(regexall("s3_key_format: [^\n%]*/date=\\$TAG\\[1\\]/hour=\\$TAG\\[2\\]/", kubernetes_config_map_v1.collector.data["fluent-bit.yaml"])) == 3
    )
    error_message = "each record is tagged with its own UTC date and hour, and the key is built from that tag alone"
  }

  assert {
    condition     = strcontains(kubernetes_config_map_v1.collector.data["fluent-bit.yaml"], "match_regex: '^olf-dev\\.\\d{4}-\\d{2}-\\d{2}(\\.\\d{2})?$'")
    error_message = "the output still takes the date-only tag of chunks a collector wrote before hours"
  }
}

run "rbac_is_a_read_only_pod_role_per_collected_namespace" {
  command = plan

  assert {
    condition = (
      toset([for r in kubernetes_role_v1.collector : r.metadata[0].namespace]) == toset([for r in var.routes : r.namespace])
      && alltrue([for r in kubernetes_role_v1.collector : (
        length(r.rule) == 1
        && toset(r.rule[0].resources) == toset(["pods"])
        && toset(r.rule[0].verbs) == toset(["get", "list", "watch"])
      )])
      && alltrue([for b in kubernetes_role_binding_v1.collector : b.role_ref[0].kind == "Role" && b.subject[0].name == kubernetes_service_account_v1.collector.metadata[0].name])
    )
    error_message = "one Role per route namespace, get/list/watch on pods only, bound to the collector; no cluster-wide rule"
  }
}

# ADR 0022, decision 2: the spool probe is bounded, read-only on the host
# volume and absent without an image.
run "no_probe_without_an_image" {
  command = plan

  assert {
    condition     = length(kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container) == 1 && length(kubernetes_service_v1.probe) == 0 && output.probe_url == null && output.daemon_set == null
    error_message = "without probe_image the pod holds the collector only"
  }
}

run "the_probe_is_bounded_and_reads_the_spool_read_only" {
  command = plan

  variables {
    probe_image             = "platform-api:test"
    probe_image_pull_policy = "Never"
  }

  assert {
    condition = (
      length(kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container) == 2
      && kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].name == "spool-probe"
      && kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].resources[0].limits["memory"] == "64Mi"
      && kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].resources[0].limits["cpu"] == "100m"
    )
    error_message = "the probe needs requests and limits"
  }

  assert {
    condition = (
      kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].volume_mount[0].name == "state"
      && kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].volume_mount[0].read_only == true
      && length(kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].volume_mount) == 1
    )
    error_message = "the probe mounts the state volume read-only and nothing else"
  }

  assert {
    condition = (
      kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].security_context[0].allow_privilege_escalation == false
      && kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].security_context[0].read_only_root_filesystem == true
      && kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].security_context[0].capabilities[0].drop[0] == "ALL"
      && length(kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].env) == 0
    )
    error_message = "the probe is unprivileged and holds no credential"
  }

  assert {
    condition     = contains(kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].args, "--stage=platform=spool-platform") && contains(kubernetes_daemon_set_v1.collector.spec[0].template[0].spec[0].container[1].args, "--limit=512M")
    error_message = "the probe watches each route's spool against the same limit the outputs use"
  }

  assert {
    condition     = kubernetes_service_v1.probe[0].spec[0].cluster_ip == "None" && kubernetes_service_v1.probe[0].spec[0].publish_not_ready_addresses == true && output.probe_url == "http://log-collector-probe.olf-system.svc:2021" && output.daemon_set == "olf-system/log-collector"
    error_message = "the probe Service is headless and publishes not-ready pods, so every collector pod with an address is asked"
  }
}
