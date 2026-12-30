# The Python server's worker (`porchlight worker`): step 4, module 8 of
# the backend rewrite. It reads what the doorbells say (the inbox,
# iot.tf) and runs the update round every five minutes. Nothing calls it:
# no port, no load balancer, no inbound rule. The api's image
# (server.tf), another command.
#
# Who owns what, as for the api (server.tf, "Who owns what"):
# - Terraform: everything here, the task definition's settings included,
#   and how many copies run (worker_copies). No autoscaling: one copy
#   takes ten messages at a time, far above today's few a minute, and the
#   update round is done by whichever copy holds its lease in Redis.
# - The deploy workflow (.github/workflows/deploy-server.yml): the image,
#   released with the api's.
#
# Node reads the inbox and runs the round too, until its INBOX_READER
# says python (config.tf). With both reading, each message is still
# handled once: SQS hands it to one of them.
#
# About $11 a month for one copy: 0.25 vCPU and 0.5 GB on Graviton
# ($7.21) and its public IPv4 address ($3.65). Nothing at 0 copies.

locals {
  worker_name    = "porchlight-worker"
  worker_svc_arn = "arn:aws:ecs:${var.region}:${local.account_id}:service/${local.server_cluster}/${local.worker_name}"
  # The api's (server.tf) less what only requests use (the release token,
  # the claim codes' key): the database; the VAPID pair, for a ring's
  # alerts; and the storage user's key, for the two-hour links in the
  # faces' list and the update offer.
  worker_secrets = [
    "MONGODB_URI", "VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY",
    "STORAGE_ACCESS_KEY_ID", "STORAGE_SECRET_ACCESS_KEY",
  ]
}

# ---------------------------------------------------------------------
# Identity. ECS starts a copy with the api's execution role (server.tf),
# which may read these secrets already. The worker's own code gets a role
# of its own, apart from the api's.
# ---------------------------------------------------------------------

# Reading the inbox and answering the doorbell, and nothing the api may
# do: no certificates, no video but joining viewers to a call (live-view,
# below), no Cognito, nothing in the bucket (its links are signed with the
# storage user's key). DocumentDB maps it to a
# database user of its own (infra/README.md, step 5); its Redis user is
# in redis.tf.
resource "aws_iam_role" "worker_task" {
  name               = "porchlight-worker-task"
  description        = "The Python worker itself; DocumentDB maps it to a database user"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

resource "aws_iam_role_policy" "worker_task" {
  name = "doorbell-messages"
  role = aws_iam_role.worker_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # As Node's (iam.tf): take a message, delete it once handled, or
        # change how long it stays hidden - zero to hand it back, the rest
        # of a disconnect's settling time to put it off. Not SendMessage:
        # only IoT Core puts messages in.
        Sid      = "ReadDeviceInbox"
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"]
        Resource = aws_sqs_queue.device_inbox.arn
      },
      {
        # Its three answers: an alert received (event-ack), the faces' list
        # after the doorbell's hello (faces-sync), and the round's offer
        # (update). Down topics only: it can never publish on a doorbell's
        # up topics and pass for one.
        Sid    = "AnswerTheDoorbell"
        Effect = "Allow"
        Action = "iot:Publish"
        Resource = [
          for topic in ["event-ack", "faces-sync", "update"] :
          "${local.iot_arn}:topic/porchlight/*/down/${topic}"
        ]
      }
    ]
  })
}

# The live view's part of the doorbell's messages (step 4, module 9): its
# call's state (`call-status`) joins the viewers waiting for it once it is
# live, and asks for the call again when it ended with viewers waiting.
# Joining only, as the api joins (server.tf, live-view): no URL signed, no
# channel or stream made, never ConnectAsMaster or PutMedia.
resource "aws_iam_role_policy" "worker_task_live_view" {
  name = "live-view"
  role = aws_iam_role.worker_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "JoinViewers"
        Effect   = "Allow"
        Action   = ["kinesisvideo:GetSignalingChannelEndpoint", "kinesisvideo:JoinStorageSessionAsViewer"]
        Resource = "${local.kvs_arn}:channel/porchlight-*/*"
      },
      {
        Sid      = "JoinCheckedAgainstTheStream"
        Effect   = "Allow"
        Action   = ["kinesisvideo:DescribeStream", "kinesisvideo:GetDataEndpoint"]
        Resource = "${local.kvs_arn}:stream/porchlight-*/*"
      },
      {
        Sid      = "AskForTheCallAgain"
        Effect   = "Allow"
        Action   = "iot:Publish"
        Resource = "${local.iot_arn}:topic/porchlight/*/down/viewer-requested"
      }
    ]
  })
}

# ---------------------------------------------------------------------
# Network: nothing reaches it; it reaches out freely (the inbox,
# DocumentDB, Redis, IoT Core, the push services, ECR, CloudWatch, SSM).
# ---------------------------------------------------------------------

resource "aws_security_group" "worker" {
  name        = local.worker_name
  description = "Python worker: nothing in, everything out"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = local.worker_name }
}

resource "aws_vpc_security_group_egress_rule" "worker_all" {
  security_group_id = aws_security_group.worker.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# The database's third rule, beside the two servers' (database.tf,
# server.tf).
resource "aws_vpc_security_group_ingress_rule" "docdb_from_worker" {
  security_group_id            = aws_security_group.docdb.id
  referenced_security_group_id = aws_security_group.worker.id
  ip_protocol                  = "tcp"
  from_port                    = 27017
  to_port                      = 27017
}

# ---------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------

resource "aws_ecs_task_definition" "worker" {
  family                   = local.worker_name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.server_execution.arn
  task_role_arn            = aws_iam_role.worker_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name      = "worker"
    image     = "${aws_ecr_repository.server.repository_url}:${var.server_image_tag}"
    command   = ["worker"]
    essential = true

    # Read-only, as the api's: nothing in the image writes to its own files.
    readonlyRootFilesystem = true
    # On a stop the worker takes no more messages and finishes those in
    # hand; a long poll already waiting may take 20 seconds to come back.
    stopTimeout = 60

    environment = [
      # Who the push services may contact about a ring's alerts, as the
      # api's VAPID subject.
      { name = "CLIENT_ORIGIN", value = local.app_origin },
      { name = "STORAGE_BUCKET", value = aws_s3_bucket.storage.bucket },
      { name = "AWS_REGION", value = var.region },
      # Redis (redis.tf), signed in to as porchlight-worker with the task
      # role: the live news, Node's orders and the round's lease.
      { name = "REDIS_URL", value = "rediss://${aws_elasticache_user.worker.user_name}@${local.redis_url}" },
      { name = "REDIS_IAM_CACHE", value = aws_elasticache_serverless_cache.main.name },
      # Where it answers the doorbells, and where it reads them.
      { name = "IOT_DATA_ENDPOINT", value = data.aws_iot_endpoint.data.endpoint_address },
      { name = "DEVICE_INBOX_URL", value = aws_sqs_queue.device_inbox.url },
      # Live video's two settings, as the api's: what the doorbell is told
      # when it is asked for its call again, and joining its viewers.
      { name = "VIDEO_CREDENTIALS_ENDPOINT", value = data.aws_iot_endpoint.credentials.endpoint_address },
      { name = "VIDEO_ROLE_ALIAS", value = aws_iot_role_alias.doorbell_video.alias },
    ]

    secrets = [for name in local.worker_secrets : { name = name, valueFrom = "${local.app_param_arn}/${name}" }]

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "worker"
      }
    }
  }])
}

resource "aws_ecs_service" "worker" {
  name             = local.worker_name
  cluster          = aws_ecs_cluster.main.id
  task_definition  = aws_ecs_task_definition.worker.arn
  desired_count    = var.worker_copies
  launch_type      = "FARGATE"
  platform_version = "LATEST"
  propagate_tags   = "SERVICE"

  # No shell into a running copy, as for the api.
  enable_execute_command = false

  # Rolling, as the api: the new copy starts before the old one stops, so
  # for a moment both read. A release whose copy keeps stopping is rolled
  # back to the last one that ran.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  # Public subnets with a public address, as the api's copies, instead of
  # a NAT gateway; the security group lets nothing in.
  network_configuration {
    subnets          = [aws_subnet.public.id, aws_subnet.public_b.id]
    security_groups  = [aws_security_group.worker.id]
    assign_public_ip = true
  }

  wait_for_steady_state = true

  lifecycle {
    # The image is the workflow's; the count is worker_copies.
    ignore_changes = [task_definition]
  }
}
