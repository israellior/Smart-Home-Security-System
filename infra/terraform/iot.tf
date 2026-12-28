# ---------------------------------------------------------------------
# The doorbells' link: AWS IoT Core, replacing the WebSocket to the API.
#
# Only what exists once for the whole fleet lives here. Each doorbell's
# thing and certificate are data, not infrastructure - the same as its
# row in the Device collection - so the factory script creates them when
# the doorbell is made. In Terraform, a fleet of thousands would mean
# thousands of resources and a `terraform apply` for every new doorbell.
# ---------------------------------------------------------------------

locals {
  iot_arn = "arn:aws:iot:${var.region}:${data.aws_caller_identity.current.account_id}"
}

# What any doorbell may do, written once for all of them.
#
# IoT Core fills in ${iot:Connection.Thing.ThingName} on every connection
# with the name of the thing the certificate is attached to, so each
# doorbell is held to its own client ID and its own topics. The `$$` is
# for Terraform: a single `$` would make it try to fill the value in
# itself.
resource "aws_iot_policy" "doorbell" {
  name = "porchlight-doorbell"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Only under its own name, and only with a certificate that is
        # attached to that thing.
        Effect    = "Allow"
        Action    = "iot:Connect"
        Resource  = "${local.iot_arn}:client/$${iot:Connection.Thing.ThingName}"
        Condition = { Bool = { "iot:Connection.Thing.IsAttached" = "true" } }
      },
      {
        # Sends only up, and only on its own topics.
        Effect   = "Allow"
        Action   = "iot:Publish"
        Resource = "${local.iot_arn}:topic/porchlight/$${iot:Connection.Thing.ThingName}/up/*"
      },
      {
        # Listens only down, and only to its own commands. Subscribe is
        # checked against the filter it asks for, Receive against every
        # message delivered - so both are needed.
        Effect   = "Allow"
        Action   = "iot:Subscribe"
        Resource = "${local.iot_arn}:topicfilter/porchlight/$${iot:Connection.Thing.ThingName}/down/*"
      },
      {
        Effect   = "Allow"
        Action   = "iot:Receive"
        Resource = "${local.iot_arn}:topic/porchlight/$${iot:Connection.Thing.ThingName}/down/*"
      },
      {
        # Trade the certificate for an hour of the live-video role's
        # credentials (video.tf), and for no other role.
        Effect   = "Allow"
        Action   = "iot:AssumeRoleWithCertificate"
        Resource = aws_iot_role_alias.doorbell_video.arn
      },
    ]
  })
}

# ---------------------------------------------------------------------
# The inbox: everything the doorbells say, waiting for the server that
# reads it - the Python worker (worker.tf), and Node until its
# INBOX_READER says python (config.tf).
#
# A queue between IoT Core and the servers, so neither has to be up when the
# other is: what arrives during a deploy waits here instead of being
# retried by the doorbell. Delivery is at-least-once - a message whose
# handler crashes comes back after the visibility timeout - which the
# handlers already allow for: ingestEvent dedupes by eventId, because the
# doorbell resends an unacknowledged event anyway.
#
# Both queues were created in the console and imported.
# ---------------------------------------------------------------------

resource "aws_sqs_queue" "device_inbox" {
  name                       = "porchlight-device-inbox"
  visibility_timeout_seconds = 30
  message_retention_seconds  = 4 * 24 * 3600
  max_message_size           = 1024 * 1024
  sqs_managed_sse_enabled    = true

  # Long polling for every reader: a receive waits up to 20 seconds for a
  # message rather than coming back empty at once.
  receive_wait_time_seconds = 20

  # A message whose handler fails five times running is broken, not
  # unlucky. It moves aside instead of coming back forever.
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.device_inbox_dlq.arn
    maxReceiveCount     = 5
  })
}

# Kept longer than the inbox: a message keeps its original age when it
# moves here, so a shorter retention could expire it on arrival.
resource "aws_sqs_queue" "device_inbox_dlq" {
  name                      = "porchlight-device-inbox-dlq"
  message_retention_seconds = 14 * 24 * 3600 # the maximum
  max_message_size          = 1024 * 1024
  sqs_managed_sse_enabled   = true
}

# A resource of its own rather than an argument of the queue: the two
# queues name each other, and Terraform cannot create a circle.
resource "aws_sqs_queue_redrive_allow_policy" "device_inbox_dlq" {
  queue_url = aws_sqs_queue.device_inbox_dlq.url
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.device_inbox.arn]
  })
}

# ---------------------------------------------------------------------
# Rules: what IoT Core does with a message, besides passing it to
# subscribers. Both put it in the inbox, wrapped in an envelope IoT Core
# writes itself:
#
#   { topic, receivedAt, clientId (doorbell messages only),
#     payload: <the message as it arrived, base64> }
#
# The doorbell's own JSON is sealed inside `payload`, so nothing it
# writes can land next to - or replace - a field IoT Core wrote. The API
# takes a doorbell's identity from `topic` alone, which the policy above
# has already held to the doorbell's own name.
#
# The role they deliver with is in iam.tf.
# ---------------------------------------------------------------------

resource "aws_iot_topic_rule" "device_up" {
  name        = "porchlight_device_up"
  description = "Doorbell messages (porchlight/<id>/up/<type>) into the device inbox"
  enabled     = true
  sql_version = "2016-03-23"
  sql         = "SELECT encode(*, 'base64') AS payload, topic() AS topic, clientid() AS clientId, timestamp() AS receivedAt FROM 'porchlight/+/up/+'"

  sqs {
    queue_url  = aws_sqs_queue.device_inbox.url
    role_arn   = aws_iam_role.iot_rules.arn
    use_base64 = false
  }

  error_action {
    cloudwatch_logs {
      log_group_name = aws_cloudwatch_log_group.iot_rule_errors.name
      role_arn       = aws_iam_role.iot_rules.arn
    }
  }

  depends_on = [aws_iam_role_policy.iot_rules]
}

# Every client's connects and disconnects, published by IoT Core itself.
# They replace the WebSocket opening and closing as the sign a doorbell
# is online. Each carries a versionNumber that rises per client, so a
# late "connected" cannot undo a newer "disconnected".
resource "aws_iot_topic_rule" "device_presence" {
  name        = "porchlight_device_presence"
  description = "Doorbell connects and disconnects into the device inbox"
  enabled     = true
  sql_version = "2016-03-23"
  sql         = "SELECT encode(*, 'base64') AS payload, topic() AS topic, timestamp() AS receivedAt FROM '$aws/events/presence/+/+'"

  sqs {
    queue_url  = aws_sqs_queue.device_inbox.url
    role_arn   = aws_iam_role.iot_rules.arn
    use_base64 = false
  }

  error_action {
    cloudwatch_logs {
      log_group_name = aws_cloudwatch_log_group.iot_rule_errors.name
      role_arn       = aws_iam_role.iot_rules.arn
    }
  }

  depends_on = [aws_iam_role_policy.iot_rules]
}

# Where a rule writes down why it could not deliver. Without it, a
# message it failed to put in the queue would vanish without a trace.
resource "aws_cloudwatch_log_group" "iot_rule_errors" {
  name              = "${local.log_group}/iot-rule-errors"
  retention_in_days = 30
}
