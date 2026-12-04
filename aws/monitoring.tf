resource "aws_sns_topic" "operations" { name = "${var.name}-operations" }

resource "aws_sns_topic_policy" "operations" {
  arn = aws_sns_topic.operations.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sns:Publish"
      Resource  = aws_sns_topic.operations.arn
      Principal = { Service = "cloudwatch.amazonaws.com" }
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.aws_account_id }
        ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:cloudwatch:${var.aws_region}:${var.aws_account_id}:alarm:${var.name}-*" }
      }
    }]
  })
}

resource "aws_cloudwatch_log_metric_filter" "archive_lag" {
  name           = "archive-lag"
  log_group_name = aws_cloudwatch_log_group.workload["archive"].name
  pattern        = "{ $.event = \"archive_backlog\" }"
  metric_transformation {
    name      = "ArchiveOldestSeconds"
    namespace = var.name
    value     = "$.oldest_seconds"
  }
}

resource "aws_cloudwatch_metric_alarm" "archive_lag" {
  alarm_name          = "${var.name}-archive-lag-or-worker-absent"
  alarm_description   = "Oldest archive pending too long, or the worker stopped reporting."
  namespace           = var.name
  metric_name         = "ArchiveOldestSeconds"
  statistic           = "Maximum"
  period              = 120
  evaluation_periods  = 3
  threshold           = 300
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "breaching"
  actions_enabled     = var.enable_services
  alarm_actions       = [aws_sns_topic.operations.arn]
}

resource "aws_cloudwatch_metric_alarm" "edge_errors" {
  alarm_name          = "${var.name}-load-balancer-5xx"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_ELB_5XX_Count"
  dimensions          = { LoadBalancer = aws_lb.wallet.arn_suffix }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  actions_enabled     = var.enable_services
  alarm_actions       = [aws_sns_topic.operations.arn]
}

resource "aws_cloudwatch_metric_alarm" "api_errors" {
  alarm_name          = "${var.name}-target-5xx"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_Target_5XX_Count"
  dimensions          = { LoadBalancer = aws_lb.wallet.arn_suffix, TargetGroup = aws_lb_target_group.wallet.arn_suffix }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  actions_enabled     = var.enable_services
  alarm_actions       = [aws_sns_topic.operations.arn]
}
