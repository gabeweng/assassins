# Alarms on ALB metrics and JSON log lines. The class account denies SNS:CreateTopic,
# so notifications go to an existing topic if one is given (alarm_topic_arn); otherwise
# alarms only show state in the CloudWatch console.

locals {
  alarm_actions = var.alarm_topic_arn == "" ? [] : [var.alarm_topic_arn]
}

# tick logs {"event": "tick_done", "auto_confirmed": N, "duration_ms": N}
resource "aws_cloudwatch_log_metric_filter" "tick_runs" {
  name           = "${var.name}-tick-runs"
  log_group_name = aws_cloudwatch_log_group.role["tick"].name
  pattern        = "{ $.event = \"tick_done\" }"
  metric_transformation {
    name      = "TickRuns"
    namespace = "Assassins"
    value     = "1"
    unit      = "Count"
  }
}

resource "aws_cloudwatch_log_metric_filter" "auto_confirmed" {
  name           = "${var.name}-auto-confirmed"
  log_group_name = aws_cloudwatch_log_group.role["tick"].name
  pattern        = "{ $.event = \"tick_done\" }"
  metric_transformation {
    name      = "KillsAutoConfirmed"
    namespace = "Assassins"
    value     = "$.auto_confirmed"
    unit      = "Count"
  }
}

resource "aws_cloudwatch_metric_alarm" "tick_stalled" {
  alarm_name          = "${var.name}-tick-stalled"
  alarm_description   = "Fewer than 3 successful tick runs in 5 minutes."
  namespace           = "Assassins"
  metric_name         = "TickRuns"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 3
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}

resource "aws_cloudwatch_metric_alarm" "alb_5xx" {
  alarm_name          = "${var.name}-5xx"
  alarm_description   = "Web returned more than 5 server errors in 5 minutes."
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_Target_5XX_Count"
  dimensions          = { LoadBalancer = aws_lb.main.arn_suffix }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
}

resource "aws_cloudwatch_metric_alarm" "unhealthy" {
  alarm_name          = "${var.name}-no-healthy-web"
  alarm_description   = "No healthy web task behind the ALB for 3 minutes."
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HealthyHostCount"
  dimensions          = { LoadBalancer = aws_lb.main.arn_suffix, TargetGroup = aws_lb_target_group.web.arn_suffix }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}

resource "aws_budgets_budget" "monthly" {
  count        = var.enable_budget ? 1 : 0
  name         = "${var.name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  cost_filter {
    name   = "TagKeyValue"
    values = ["user:Project$${var.name}"]
  }
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }
}
