locals {
  admin_secret_arn = coalesce(var.recovery_admin_secret_arn, aws_db_instance.wallet.master_user_secret[0].secret_arn)
  execution_secrets = {
    api       = [aws_secretsmanager_secret.application.arn, aws_secretsmanager_secret.idempotency_signing.arn]
    archive   = [aws_secretsmanager_secret.archive_worker.arn]
    reconcile = [aws_secretsmanager_secret.reconciliation.arn]
    migrate = [
      local.admin_secret_arn, aws_secretsmanager_secret.application.arn,
      aws_secretsmanager_secret.archive_worker.arn, aws_secretsmanager_secret.reconciliation.arn
    ]
  }
}

locals {
  task_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.aws_account_id }
        ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:ecs:${var.aws_region}:${var.aws_account_id}:*" }
      }
    }]
  })
}

resource "aws_iam_role" "execution" {
  for_each           = local.execution_secrets
  name               = "${var.name}-${each.key}-execution"
  assume_role_policy = local.task_trust
}

resource "aws_iam_role_policy" "execution" {
  for_each = local.execution_secrets
  name     = "pull-logs-and-inject-own-secrets"
  role     = aws_iam_role.execution[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Effect   = "Allow"
        Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
        Resource = aws_ecr_repository.wallet.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.workload[each.key].arn}:*"
      },
      { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = each.value },
    ]
  })
}

resource "aws_iam_role" "application" {
  name               = "${var.name}-application"
  assume_role_policy = local.task_trust
}

resource "aws_iam_role_policy" "application_traces" {
  name = "emit-xray-spans"
  role = aws_iam_role.application.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"], Resource = "*" }]
  })
}

resource "aws_iam_role" "archive" {
  name               = "${var.name}-archive"
  assume_role_policy = local.task_trust
}

resource "aws_iam_role_policy" "archive" {
  name = "write-and-verify-ledger-objects"
  role = aws_iam_role.archive.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject"]
        Resource = "${aws_s3_bucket.archive.arn}/${local.archive_path}*"
      },
      {
        Effect   = "Allow"
        Action   = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource = aws_kms_key.archive.arn
        Condition = {
          StringEquals = {
            "kms:ViaService"                   = "s3.${var.aws_region}.${data.aws_partition.current.dns_suffix}"
            "kms:EncryptionContext:aws:s3:arn" = aws_s3_bucket.archive.arn
          }
        }
      }
    ]
  })
}
