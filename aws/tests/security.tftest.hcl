mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws", dns_suffix = "amazonaws.com" }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-1a", "us-east-1b"] }
  }
}

variables {
  aws_region            = "us-east-1"
  aws_account_id        = "000000000000"
  vpc_cidr              = "10.240.0.0/16"
  api_domain            = "wallet.example.invalid"
  acm_certificate_arn   = "arn:aws:acm:us-east-1:000000000000:certificate/test-fixture"
  collector_image       = "registry.example.invalid/collector@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  cognito_domain_prefix = "fixture-wallet-client"
}

run "staging_defaults" {
  command = plan

  assert {
    condition     = aws_ecs_service.api.desired_count == 0 && aws_ecs_service.archive.desired_count == 0
    error_message = "The first infrastructure apply must leave runtime tasks disabled."
  }

  assert {
    condition = aws_scheduler_schedule.reconciliation.state == "DISABLED" && (
      !one(one(one(aws_scheduler_schedule.reconciliation.target).ecs_parameters).network_configuration).assign_public_ip &&
      !aws_cloudwatch_metric_alarm.reconciliation_failed.actions_enabled &&
      !aws_cloudwatch_metric_alarm.reconciliation_missing.actions_enabled
    )
    error_message = "Reconciliation must start disabled with a private network and no alert delivery."
  }

  assert {
    condition = aws_db_instance.wallet.storage_encrypted && aws_db_instance.wallet.multi_az && !aws_db_instance.wallet.publicly_accessible && (
      aws_db_instance.wallet.backup_retention_period >= 7 && aws_db_instance.wallet.deletion_protection && !aws_db_instance.wallet.skip_final_snapshot
    )
    error_message = "The database must be private, encrypted, resilient, and protected by backups."
  }

  assert {
    condition = aws_s3_bucket_public_access_block.archive.block_public_policy && (
      aws_s3_bucket_public_access_block.archive.restrict_public_buckets && aws_s3_bucket_versioning.archive.versioning_configuration[0].status == "Enabled"
    )
    error_message = "The ledger archive must remain private and versioned."
  }

  assert {
    condition = aws_lb_listener_rule.private_health.priority < aws_lb_listener_rule.domain.priority && (
      one(one(aws_lb_listener_rule.private_health.condition).path_pattern).values == toset(["/healthz"]) &&
      one(one(aws_lb_listener_rule.private_health.action).fixed_response).status_code == "404" &&
      aws_lb_target_group.wallet.health_check[0].path == "/healthz"
    )
    error_message = "Readiness must be reachable by target health checks and blocked at the HTTPS listener."
  }
}

run "reject_activation_before_bootstrap" {
  command = plan
  variables { enable_services = true }
  expect_failures = [aws_ecs_service.api]
}
