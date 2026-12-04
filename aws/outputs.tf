output "api_url" { value = "https://${var.api_domain}" }
output "load_balancer_dns" { value = aws_lb.wallet.dns_name }
output "container_repository" { value = aws_ecr_repository.wallet.repository_url }
output "cognito_user_pool_id" { value = aws_cognito_user_pool.clients.id }
output "cognito_issuer" { value = local.issuer }
output "cognito_token_endpoint" {
  value = "https://${aws_cognito_user_pool_domain.clients.domain}.auth.${var.aws_region}.${data.aws_partition.current.dns_suffix}/oauth2/token"
}
output "archive_bucket" { value = aws_s3_bucket.archive.bucket }
output "database_identifier" { value = aws_db_instance.wallet.identifier }
output "migration_task_definition" { value = aws_ecs_task_definition.wallet["migrate"].arn }
output "ecs_cluster" { value = aws_ecs_cluster.wallet.name }
output "job_network" {
  value = {
    awsvpcConfiguration = {
      subnets        = [for subnet in aws_subnet.tasks : subnet.id]
      securityGroups = [aws_security_group.jobs.id]
      assignPublicIp = "DISABLED"
    }
  }
}
output "application_password_secret" { value = aws_secretsmanager_secret.application.arn }
output "idempotency_signing_secret" { value = aws_secretsmanager_secret.idempotency_signing.arn }
output "archive_password_secret" { value = aws_secretsmanager_secret.archive_worker.arn }
output "reconciliation_password_secret" { value = aws_secretsmanager_secret.reconciliation.arn }
output "reconciliation_task_definition" { value = aws_ecs_task_definition.wallet["reconcile"].arn }
output "operations_alert_topic" { value = aws_sns_topic.operations.arn }
