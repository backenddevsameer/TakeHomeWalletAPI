resource "aws_ecr_repository" "wallet" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecs_cluster" "wallet" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "workload" {
  for_each          = toset(["api", "archive", "migrate", "reconcile"])
  name              = "/wallet/${var.name}/${each.key}"
  retention_in_days = 30
}

locals {
  image = var.image_digest == null ? "${aws_ecr_repository.wallet.repository_url}:bootstrap" : "${aws_ecr_repository.wallet.repository_url}@${var.image_digest}"
  database_environment = [
    { name = "PGHOST", value = coalesce(var.recovery_db_host, aws_db_instance.wallet.address) },
    { name = "PGDATABASE", value = "wallet" },
    { name = "PGSSLMODE", value = "verify-full" },
    { name = "PGSSLROOTCERT", value = "/app/rds-ca-bundle.pem" },
    { name = "PGCONNECT_TIMEOUT", value = "5" },
  ]
  identity_environment = [
    { name = "WALLET_AUTH_MODE", value = "cognito" },
    { name = "WALLET_OIDC_ISSUER", value = local.issuer },
    { name = "WALLET_OIDC_CLIENTS", value = jsonencode(var.cognito_clients) },
  ]
  log_options = { for name, group in aws_cloudwatch_log_group.workload : name => {
    logDriver = "awslogs"
    options   = { awslogs-group = group.name, awslogs-region = var.aws_region, awslogs-stream-prefix = "wallet" }
  } }
  api_container = {
    name                   = "api"
    image                  = local.image
    essential              = true
    readonlyRootFilesystem = true
    portMappings           = [{ containerPort = 8080, protocol = "tcp" }]
    environment = concat(local.database_environment, local.identity_environment, [
      { name = "PGUSER", value = "wallet_api" },
      { name = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", value = "http://127.0.0.1:4318/v1/traces" },
      { name = "WALLET_REQUIRE_IDEMPOTENCY_CUTOVER", value = var.require_idempotency_cutover ? "1" : "0" },
    ])
    secrets = [
      { name = "PGPASSWORD", valueFrom = aws_secretsmanager_secret.application.arn },
      { name = "WALLET_IDEMPOTENCY_SIGNING_KEYS", valueFrom = aws_secretsmanager_secret.idempotency_signing.arn },
    ]
    logConfiguration = local.log_options.api
  }
  collector_container = {
    name             = "collector"
    image            = var.collector_image
    essential        = false
    memory           = 256
    command          = ["--config=env:WALLET_COLLECTOR_CONFIG"]
    environment      = [{ name = "WALLET_COLLECTOR_CONFIG", value = file("${path.module}/otel-collector.yaml") }]
    logConfiguration = local.log_options.api
  }
  archive_container = {
    name                   = "archive"
    image                  = local.image
    essential              = true
    readonlyRootFilesystem = true
    command                = ["python", "-m", "WalletAPI.archive"]
    stopTimeout            = 60
    environment = concat(local.database_environment, [
      { name = "PGUSER", value = "wallet_archive" },
      { name = "WALLET_ARCHIVE_BUCKET", value = aws_s3_bucket.archive.bucket },
      { name = "WALLET_ARCHIVE_KMS_KEY", value = aws_kms_key.archive.arn },
      { name = "WALLET_AWS_ACCOUNT_ID", value = var.aws_account_id },
    ])
    secrets          = [{ name = "PGPASSWORD", valueFrom = aws_secretsmanager_secret.archive_worker.arn }]
    logConfiguration = local.log_options.archive
  }
  migrate_container = {
    name                   = "migrate"
    image                  = local.image
    essential              = true
    readonlyRootFilesystem = true
    command                = ["python", "-m", "WalletAPI.admin", "migrate"]
    environment            = concat(local.database_environment, local.identity_environment, [{ name = "PGUSER", value = "wallet" }])
    secrets = [
      { name = "PGPASSWORD", valueFrom = "${local.admin_secret_arn}:password::" },
      { name = "WALLET_API_DB_PASSWORD", valueFrom = aws_secretsmanager_secret.application.arn },
      { name = "WALLET_ARCHIVE_DB_PASSWORD", valueFrom = aws_secretsmanager_secret.archive_worker.arn },
      { name = "WALLET_RECONCILE_DB_PASSWORD", valueFrom = aws_secretsmanager_secret.reconciliation.arn },
    ]
    logConfiguration = local.log_options.migrate
  }
  reconcile_container = {
    name                   = "reconcile"
    image                  = local.image
    essential              = true
    readonlyRootFilesystem = true
    command                = ["python", "-m", "WalletAPI.admin", "reconcile", "--monitor"]
    environment            = concat(local.database_environment, [{ name = "PGUSER", value = "wallet_reconcile" }])
    secrets                = [{ name = "PGPASSWORD", valueFrom = aws_secretsmanager_secret.reconciliation.arn }]
    logConfiguration       = local.log_options.reconcile
  }
  tasks = {
    api       = [local.api_container, local.collector_container]
    archive   = [local.archive_container]
    migrate   = [local.migrate_container]
    reconcile = [local.reconcile_container]
  }
  task_roles = { api = aws_iam_role.application.arn, archive = aws_iam_role.archive.arn, migrate = null, reconcile = null }
}

resource "aws_ecs_task_definition" "wallet" {
  for_each                 = local.tasks
  family                   = "${var.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.key == "api" ? "512" : "256"
  memory                   = each.key == "api" ? "1024" : "512"
  execution_role_arn       = aws_iam_role.execution[each.key].arn
  task_role_arn            = local.task_roles[each.key]
  container_definitions    = jsonencode(each.value)
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  lifecycle {
    precondition {
      condition     = (var.recovery_db_host == null) == (var.recovery_admin_secret_arn == null)
      error_message = "A recovery endpoint and its administrator secret reference must be supplied together."
    }
  }
}

resource "aws_ecs_service" "api" {
  name                              = "${var.name}-api"
  cluster                           = aws_ecs_cluster.wallet.id
  task_definition                   = aws_ecs_task_definition.wallet["api"].arn
  launch_type                       = "FARGATE"
  platform_version                  = "1.4.0"
  desired_count                     = var.enable_services ? 2 : 0
  health_check_grace_period_seconds = 45
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  network_configuration {
    subnets          = [for subnet in aws_subnet.tasks : subnet.id]
    security_groups  = [aws_security_group.api.id]
    assign_public_ip = false
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.wallet.arn
    container_name   = "api"
    container_port   = 8080
  }
  lifecycle {
    precondition {
      condition     = !var.enable_services || (var.image_digest != null && length(var.client_cidrs) > 0 && length(var.cognito_clients) > 0)
      error_message = "Enable client ingress only when a reviewed image, client allowlist, and Cognito client mapping are configured."
    }
  }
  depends_on = [aws_lb_listener_rule.domain, aws_wafv2_web_acl_association.wallet, aws_iam_role_policy.execution]
}

resource "aws_ecs_service" "archive" {
  name             = "${var.name}-archive"
  cluster          = aws_ecs_cluster.wallet.id
  task_definition  = aws_ecs_task_definition.wallet["archive"].arn
  launch_type      = "FARGATE"
  platform_version = "1.4.0"
  desired_count    = var.enable_services ? 1 : 0
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  network_configuration {
    subnets          = [for subnet in aws_subnet.tasks : subnet.id]
    security_groups  = [aws_security_group.jobs.id]
    assign_public_ip = false
  }
  depends_on = [aws_s3_bucket_policy.archive, aws_s3_bucket_versioning.archive, aws_s3_bucket_server_side_encryption_configuration.archive, aws_iam_role_policy.archive, aws_iam_role_policy.execution]
}
