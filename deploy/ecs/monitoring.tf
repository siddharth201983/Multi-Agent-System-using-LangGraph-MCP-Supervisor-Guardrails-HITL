# Three alarms that matter for this design. With alarm_email set they email
# you (confirm the subscription first); without it they only show in the
# CloudWatch console.

resource "aws_sns_topic" "alarms" {
  count = var.alarm_email != "" ? 1 : 0
  name  = "${local.name}-alarms"
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alarm_email != "" ? 1 : 0
  topic_arn = aws_sns_topic.alarms[0].arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

locals {
  alarm_actions = var.alarm_email != "" ? [aws_sns_topic.alarms[0].arn] : []
}

# The API is failing requests.
resource "aws_cloudwatch_metric_alarm" "api_5xx" {
  alarm_name          = "${local.name}-api-5xx"
  alarm_description   = "TripMate API returned more than 5 server errors in 5 minutes"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_Target_5XX_Count"
  dimensions          = { LoadBalancer = aws_lb.internal.arn_suffix }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
}

# A job failed three times and was parked: something is broken, not flaky.
resource "aws_cloudwatch_metric_alarm" "dead_letters" {
  alarm_name          = "${local.name}-dead-letters"
  alarm_description   = "A TripMate job landed in the dead-letter queue"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.jobs_dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
}

# The LLM gateway refused the worker: its key is unknown (the bootstrap task
# hasn't run) or its budget is spent. Runs fail with that reason; this counts them.
resource "aws_cloudwatch_log_metric_filter" "llm_access_denied" {
  name           = "${local.name}-llm-access-denied"
  log_group_name = aws_cloudwatch_log_group.worker.name
  pattern        = "{ $.msg = \"run_failed_llm_access\" }" # LLM_ACCESS_FAILURE_EVENT in tripmate/execution.py

  metric_transformation {
    name          = "LLMAccessDenied"
    namespace     = "TripMate/${local.name}"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "llm_access_denied" {
  alarm_name          = "${local.name}-llm-access-denied"
  alarm_description   = "A TripMate run failed because the LLM gateway rejected the worker's key or its budget is spent"
  namespace           = "TripMate/${local.name}"
  metric_name         = "LLMAccessDenied"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
}
