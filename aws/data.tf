resource "aws_db_subnet_group" "wallet" {
  name       = var.name
  subnet_ids = [for subnet in aws_subnet.database : subnet.id]
}

resource "aws_db_parameter_group" "wallet" {
  name   = "${var.name}-pg17"
  family = "postgres17"
  parameter {
    name         = "rds.force_ssl"
    value        = "1"
    apply_method = "pending-reboot"
  }
}

resource "aws_db_instance" "wallet" {
  identifier                  = var.name
  engine                      = "postgres"
  engine_version              = "17"
  auto_minor_version_upgrade  = true
  instance_class              = var.db_instance_class
  db_name                     = "wallet"
  username                    = "wallet"
  manage_master_user_password = true
  allocated_storage           = 25
  max_allocated_storage       = 100
  storage_type                = "gp3"
  storage_encrypted           = true
  ca_cert_identifier          = "rds-ca-rsa2048-g1"
  multi_az                    = true
  publicly_accessible         = false
  db_subnet_group_name        = aws_db_subnet_group.wallet.name
  parameter_group_name        = aws_db_parameter_group.wallet.name
  vpc_security_group_ids      = [aws_security_group.database.id]
  backup_retention_period     = var.backup_retention_days
  copy_tags_to_snapshot       = true
  deletion_protection         = true
  delete_automated_backups    = false
  skip_final_snapshot         = false
  final_snapshot_identifier   = "${var.name}-final"
  allow_major_version_upgrade = false
}

resource "aws_secretsmanager_secret" "application" {
  name                    = "${var.name}/database/application"
  recovery_window_in_days = 30
}

resource "aws_secretsmanager_secret" "idempotency_signing" {
  name                    = "${var.name}/idempotency/signing-keys"
  recovery_window_in_days = 30
}

resource "aws_secretsmanager_secret" "archive_worker" {
  name                    = "${var.name}/database/archive-worker"
  recovery_window_in_days = 30
}

resource "aws_secretsmanager_secret" "reconciliation" {
  name                    = "${var.name}/database/reconciliation"
  recovery_window_in_days = 30
}

resource "aws_kms_key" "archive" {
  description             = "Encrypts archived wallet ledger movements"
  enable_key_rotation     = true
  deletion_window_in_days = 30
}

resource "aws_kms_alias" "archive" {
  name          = "alias/${var.name}-archive"
  target_key_id = aws_kms_key.archive.key_id
}

resource "aws_s3_bucket" "archive" {
  bucket        = "${var.name}-${var.aws_account_id}-${var.aws_region}-archive"
  force_destroy = false
}

resource "aws_s3_bucket_public_access_block" "archive" {
  bucket                  = aws_s3_bucket.archive.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "archive" {
  bucket = aws_s3_bucket.archive.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_versioning" "archive" {
  bucket = aws_s3_bucket.archive.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "archive" {
  bucket = aws_s3_bucket.archive.id
  rule {
    bucket_key_enabled = true
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.archive.arn
    }
  }
}

resource "aws_s3_bucket_policy" "archive" {
  bucket = aws_s3_bucket.archive.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "RejectPlaintext"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.archive.arn, "${aws_s3_bucket.archive.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "RequireCreateOnlyWrites"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.archive.arn}/${local.archive_path}*"
        Condition = { StringNotEquals = { "s3:if-none-match" = "*" } }
      },
      {
        Sid       = "RequireRegionalArchiveKey"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.archive.arn}/${local.archive_path}*"
        Condition = { StringNotEquals = { "s3:x-amz-server-side-encryption-aws-kms-key-id" = aws_kms_key.archive.arn } }
      }
    ]
  })
}

resource "aws_cognito_user_pool" "clients" {
  name                = "${var.name}-clients"
  deletion_protection = "ACTIVE"
  admin_create_user_config { allow_admin_create_user_only = true }
}

resource "aws_cognito_user_pool_domain" "clients" {
  domain       = var.cognito_domain_prefix
  user_pool_id = aws_cognito_user_pool.clients.id
}

resource "aws_cognito_resource_server" "wallet" {
  identifier   = "wallet-api"
  name         = "Wallet API"
  user_pool_id = aws_cognito_user_pool.clients.id
  scope {
    scope_name        = "use"
    scope_description = "Read and operate wallets owned by this client principal"
  }
  scope {
    scope_name        = "fund"
    scope_description = "Credit a wallet after confirmed receipt of funds"
  }
  scope {
    scope_name        = "reverse"
    scope_description = "Reverse a transfer for a verified case"
  }
}
