# The lifecycle rules of each bucket. Nothing here reaches AWS.

mock_provider "aws" {}
mock_provider "random" {}

variables {
  region = "eu-west-1"
  stage_buckets = {
    dev = { bronze_bucket_name = "acme-dev-bronze", silver_bucket_name = "acme-dev-silver", gold_bucket_name = "acme-dev-gold" }
  }
  ops_retention = { "activations/dev/logs/k8s/" = 90 }
}

run "every_bucket_drops_unfinished_uploads_and_old_versions_and_only_the_ops_logs_expire" {
  command = apply

  assert {
    condition     = toset(keys(aws_s3_bucket_lifecycle_configuration.this)) == toset(["dev-bronze", "dev-silver", "dev-gold", "ops"])
    error_message = "every bucket has a lifecycle configuration"
  }

  assert {
    condition = alltrue([
      for configuration in aws_s3_bucket_lifecycle_configuration.this : length([
        for rule in configuration.rule : rule
        if rule.status == "Enabled" && try(rule.abort_incomplete_multipart_upload[0].days_after_initiation, 0) == 7 && length(rule.expiration) == 0
      ]) == 1
    ])
    error_message = "every bucket aborts uploads left unfinished for 7 days"
  }

  assert {
    condition = alltrue([
      for configuration in aws_s3_bucket_lifecycle_configuration.this : length([
        for rule in configuration.rule : rule
        if rule.status == "Enabled" && try(rule.noncurrent_version_expiration[0].noncurrent_days, 0) == 30 && try(rule.expiration[0].expired_object_delete_marker, false)
      ]) == 1
    ])
    error_message = "every bucket deletes noncurrent versions after 30 days, and expired delete markers"
  }

  assert {
    condition = { for rule in aws_s3_bucket_lifecycle_configuration.this["ops"].rule : rule.filter[0].prefix => rule.expiration[0].days if startswith(rule.id, "expire-activations/") } == {
      "activations/dev/logs/k8s/" = 90
    }
    error_message = "the ops bucket expires the prefixes it is given"
  }

  # Exactly the two static rules elsewhere, and one more on ops: nothing else expires anything, alerts/state/ included.
  assert {
    condition     = { for name, configuration in aws_s3_bucket_lifecycle_configuration.this : name => length(configuration.rule) } == { "dev-bronze" = 2, "dev-silver" = 2, "dev-gold" = 2, ops = 3 }
    error_message = "no bucket holds a rule beyond the ones above"
  }
}

run "a_prefix_that_is_not_a_directory_is_refused" {
  command = plan

  variables {
    ops_retention = { "" = 30 }
  }

  expect_failures = [var.ops_retention]
}
