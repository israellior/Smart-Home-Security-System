# ---------------------------------------------------------------------
# Alerts: the things that should reach a person before a user notices.
#
# One topic, emailed to var.alert_email - the address the budget writes
# to. AWS sends that address a confirmation link once, and nothing is
# delivered until it is clicked. Not encrypted: CloudWatch cannot publish
# to a topic under the default SNS key, and an alarm says nothing secret.
# ---------------------------------------------------------------------

resource "aws_sns_topic" "alerts" {
  name = "porchlight-alerts"
}

resource "aws_sns_topic_subscription" "alerts_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# A doorbell message the servers failed to handle five times running, set
# aside in the dead-letter queue (iot.tf). Never weather: always a bug -
# in the rule's envelope, or in a handler - and the message is there to
# be read, fixed for, and redriven.
resource "aws_cloudwatch_metric_alarm" "device_inbox_dead_letters" {
  alarm_name        = "porchlight-device-inbox-dead-letters"
  alarm_description = "A doorbell message failed five times and was set aside. Read it in porchlight-device-inbox-dlq, fix the cause, then redrive it."

  namespace   = "AWS/SQS"
  metric_name = "ApproximateNumberOfMessagesVisible"
  dimensions  = { QueueName = aws_sqs_queue.device_inbox_dlq.name }
  statistic   = "Maximum"
  period      = 300

  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  # An idle queue reports nothing, and nothing is the healthy case.
  treat_missing_data = "notBreaching"

  alarm_actions = [aws_sns_topic.alerts.arn]
  ok_actions    = [aws_sns_topic.alerts.arn]
}

# Messages waiting longer than anything healthy leaves them: nothing is
# reading - the Python worker (worker.tf) and, until its INBOX_READER
# says python, Node. Down, or paused because the database is not
# answering (devicelink/_inbox.py, devicelink/inbox.js) - which keeps
# every message safe, and also quiet. Doorbells' alerts are waiting
# either way.
resource "aws_cloudwatch_metric_alarm" "device_inbox_stuck" {
  alarm_name        = "porchlight-device-inbox-stuck"
  alarm_description = "Doorbell messages have waited over five minutes: nothing is reading porchlight-device-inbox. Check the porchlight-worker service and its logs (stream prefix worker/), Node if its INBOX_READER is node, then the database."

  namespace   = "AWS/SQS"
  metric_name = "ApproximateAgeOfOldestMessage"
  dimensions  = { QueueName = aws_sqs_queue.device_inbox.name }
  statistic   = "Maximum"
  period      = 300

  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 300 # seconds
  treat_missing_data  = "notBreaching"

  alarm_actions = [aws_sns_topic.alerts.arn]
  ok_actions    = [aws_sns_topic.alerts.arn]
}
