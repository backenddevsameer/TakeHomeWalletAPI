resource "aws_scheduler_schedule_group" "reconciliation" {
  name = "${var.name}-reconciliation"
}

resource "aws_iam_role" "reconciliation_scheduler" {
  name = "${var.name}-reconciliation-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
      Condition = {
        StringEquals = {
          "aws:SourceAccount" = var.aws_account_id
          "aws:SourceArn"     = aws_scheduler_schedule_group.reconciliation.arn
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "reconciliation_scheduler" {
  name = "run-reconciliation-task"
  role = aws_iam_role.reconciliation_scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "ecs:RunTask"
        Resource  = aws_ecs_task_definition.wallet["reconcile"].arn
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.wallet.arn } }
      },
      {
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = aws_iam_role.execution["reconcile"].arn
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      }
    ]
  })
}

resource "aws_scheduler_schedule" "reconciliation" {
  name                = "${var.name}-hourly-reconciliation"
  group_name          = aws_scheduler_schedule_group.reconciliation.name
  schedule_expression = "rate(1 hour)"
  state               = var.enable_services ? "ENABLED" : "DISABLED"
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_ecs_cluster.wallet.arn
    role_arn = aws_iam_role.reconciliation_scheduler.arn
    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.wallet["reconcile"].arn
      launch_type         = "FARGATE"
      platform_version    = "1.4.0"
      network_configuration {
        subnets          = [for subnet in aws_subnet.tasks : subnet.id]
        security_groups  = [aws_security_group.jobs.id]
        assign_public_ip = false
      }
    }
    retry_policy {
      maximum_event_age_in_seconds = 900
      maximum_retry_attempts       = 2
    }
  }
  depends_on = [aws_iam_role_policy.reconciliation_scheduler, aws_iam_role_policy.execution]
}

resource "aws_cloudwatch_log_metric_filter" "reconciliation" {
  name           = "reconciliation-result"
  log_group_name = aws_cloudwatch_log_group.workload["reconcile"].name
  pattern        = "{ $.event = \"wallet_reconciliation_result\" }"
  metric_transformation {
    name      = "ReconciliationCheckFailed"
    namespace = var.name
    value     = "$.check_failed"
  }
}

resource "aws_cloudwatch_metric_alarm" "reconciliation_failed" {
  alarm_name          = "${var.name}-reconciliation-failed"
  alarm_description   = "The wallet reconciliation reported a mismatch or could not complete."
  namespace           = var.name
  metric_name         = "ReconciliationCheckFailed"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  actions_enabled     = var.enable_services
  alarm_actions       = [aws_sns_topic.operations.arn]
}

resource "aws_cloudwatch_metric_alarm" "reconciliation_missing" {
  alarm_name          = "${var.name}-reconciliation-missing"
  alarm_description   = "Hourly wallet reconciliation stopped reporting."
  namespace           = var.name
  metric_name         = "ReconciliationCheckFailed"
  statistic           = "SampleCount"
  period              = 3600
  evaluation_periods  = 2
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  actions_enabled     = var.enable_services
  alarm_actions       = [aws_sns_topic.operations.arn]
}
