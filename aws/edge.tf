resource "aws_lb" "wallet" {
  name                       = var.name
  internal                   = false
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.alb.id]
  subnets                    = [for subnet in aws_subnet.public : subnet.id]
  drop_invalid_header_fields = true
  desync_mitigation_mode     = "strictest"
  enable_deletion_protection = true
}

resource "aws_lb_target_group" "wallet" {
  name        = var.name
  vpc_id      = aws_vpc.wallet.id
  port        = 8080
  protocol    = "HTTP"
  target_type = "ip"
  health_check {
    path    = "/healthz"
    matcher = "200"
  }
}

resource "aws_lb_listener" "wallet" {
  load_balancer_arn = aws_lb.wallet.arn
  port              = 443
  protocol          = "HTTPS"
  certificate_arn   = var.acm_certificate_arn
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "application/json"
      message_body = jsonencode({ error = "unknown_host", message = "The API host is not recognized." })
      status_code  = "404"
    }
  }
}

resource "aws_lb_listener_rule" "private_health" {
  listener_arn = aws_lb_listener.wallet.arn
  priority     = 5
  condition {
    path_pattern { values = ["/healthz"] }
  }
  action {
    type = "fixed-response"
    fixed_response {
      content_type = "application/json"
      message_body = jsonencode({ error = "not_found", message = "Not Found" })
      status_code  = "404"
    }
  }
}

resource "aws_lb_listener_rule" "domain" {
  listener_arn = aws_lb_listener.wallet.arn
  priority     = 10
  condition {
    host_header { values = [var.api_domain] }
  }
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.wallet.arn
  }
}

resource "aws_route53_record" "wallet" {
  count   = var.route53_zone_id == null ? 0 : 1
  zone_id = var.route53_zone_id
  name    = var.api_domain
  type    = "A"
  alias {
    name                   = aws_lb.wallet.dns_name
    zone_id                = aws_lb.wallet.zone_id
    evaluate_target_health = true
  }
}

resource "aws_wafv2_web_acl" "wallet" {
  name  = var.name
  scope = "REGIONAL"
  default_action {
    allow {}
  }

  custom_response_body {
    key          = "throttled"
    content_type = "APPLICATION_JSON"
    content      = jsonencode({ error = "rate_limited", message = "Request rate exceeded." })
  }

  rule {
    name     = "client-ip-rate"
    priority = 10
    action {
      block {
        custom_response {
          response_code            = 429
          custom_response_body_key = "throttled"
        }
      }
    }
    statement {
      rate_based_statement {
        limit                 = 9000
        aggregate_key_type    = "IP"
        evaluation_window_sec = 60
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "wallet-client-ip-rate"
      sampled_requests_enabled   = false
    }
  }

  rule {
    name     = "aws-common-rules"
    priority = 20
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        name        = "AWSManagedRulesCommonRuleSet"
        vendor_name = "AWS"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "wallet-common-rules"
      sampled_requests_enabled   = false
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = "wallet-edge"
    sampled_requests_enabled   = false
  }
}

resource "aws_wafv2_web_acl_association" "wallet" {
  resource_arn = aws_lb.wallet.arn
  web_acl_arn  = aws_wafv2_web_acl.wallet.arn
}
