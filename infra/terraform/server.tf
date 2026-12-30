# The Python server (porchlight-server) on ECS Fargate: step 4, phase C of
# the backend rewrite. Its copies sit behind the load balancer
# (loadbalancer.tf) in their own target group. A module's routes reach it
# when that module moves; until then only requests that carry the header
# X-Porchlight-Server: python do, so it can be tried in production first.
#
# Who owns what:
# - Terraform: everything here, the task definition's settings included.
# - The deploy workflow (.github/workflows/deploy-server.yml): the image.
#   Each release copies the newest task definition, changes only the
#   image, registers it and rolls the service onto it. So a settings
#   change made here reaches the running copies with the next release;
#   run the workflow by hand to roll it out sooner.
# - Autoscaling: how many copies run, between 1 and 3.
#
# About $11 a month for one copy: 0.25 vCPU and 0.5 GB on Graviton
# ($7.21) and its public IPv4 address ($3.65). The copies get public
# addresses instead of a NAT gateway (~$35), but nothing can reach them
# except the ALB.

locals {
  server_name    = "porchlight-server"
  server_cluster = "porchlight"
  server_port    = 8000
  account_id     = data.aws_caller_identity.current.account_id
  server_svc_arn = "arn:aws:ecs:${var.region}:${local.account_id}:service/${local.server_cluster}/${local.server_name}"
  app_param_arn  = "arn:aws:ssm:${var.region}:${local.account_id}:parameter${local.param_prefix}/app"
  server_secrets = [
    "MONGODB_URI", "VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "RELEASE_TOKEN",
    # The storage user's key (iam.tf), Node's, for the faces' two-hour
    # photo links only: everything else signs with the task role.
    "STORAGE_ACCESS_KEY_ID", "STORAGE_SECRET_ACCESS_KEY",
    # The key claim codes are hashed with, Node's: a code printed on
    # hardware must match whichever server checks it.
    "CLAIM_CODE_PEPPER",
  ]
  server_test_hdr = "X-Porchlight-Server"
  # Where ECS Exec's agent writes inside a copy (the factory, below), by
  # the task's own volume names.
  server_exec_folders = {
    exec-agents = "/managed-agents"
    exec-state  = "/var/lib/amazon/ssm"
    exec-logs   = "/var/log/amazon/ssm"
  }
}

# ---------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------

resource "aws_ecr_repository" "server" {
  name = local.server_name

  # Tags are commit SHAs, as for the Node API's images: a SHA always
  # means the same image.
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

# A rollback is a release of an earlier commit, so its image must still
# be here. The circuit breaker rolls back to the running revision on its
# own; ten is plenty beyond that.
resource "aws_ecr_lifecycle_policy" "server" {
  repository = aws_ecr_repository.server.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 10 images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 10
      }
      action = { type = "expire" }
    }]
  })
}

# ---------------------------------------------------------------------
# Identities. Two roles, as ECS uses them: one for ECS itself while it
# starts a copy, one for the server's own code.
# ---------------------------------------------------------------------

# Trusted by ECS's tasks in this account only (the confused deputy, as for
# IoT Core's role in iam.tf).
data "aws_iam_policy_document" "ecs_tasks_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:ecs:${var.region}:${local.account_id}:*"]
    }
  }
}

# What ECS does to start a copy: pull the image, open its log stream,
# and read its secrets (server_secrets) into its environment. Nothing the server's
# code can use.
resource "aws_iam_role" "server_execution" {
  name               = "porchlight-server-execution"
  description        = "ECS starting the Python server: image, logs, its secrets"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

resource "aws_iam_role_policy" "server_execution" {
  name = "start-server"
  role = aws_iam_role.server_execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Account-wide by design: this call has no resource to scope to.
        Sid      = "EcrAuth"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid      = "PullImages"
        Effect   = "Allow"
        Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
        Resource = aws_ecr_repository.server.arn
      },
      {
        Sid      = "ShipLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.app.arn}:*"
      },
      {
        # The ones it needs, by name: not the API's other secrets.
        Sid      = "ReadSecrets"
        Effect   = "Allow"
        Action   = "ssm:GetParameters"
        Resource = [for name in local.server_secrets : "${local.app_param_arn}/${name}"]
      },
      {
        Sid       = "DecryptSecretsViaSsm"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = "*"
        Condition = { StringEquals = { "kms:ViaService" = "ssm.${var.region}.amazonaws.com" } }
      }
    ]
  })
}

# The server's own identity. It is who the server is to DocumentDB,
# which maps this role's ARN to a database user with readWrite on
# porchlight (MONGODB-AWS, as the Node API logs in; the user is made once
# by the admin, see porchlight-server/README.md). A module that needs an
# AWS call adds a policy here when it moves.
resource "aws_iam_role" "server_task" {
  name               = "porchlight-server-task"
  description        = "The Python server itself; DocumentDB maps it to a database user"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

# Updates' catalogue (step 4, module 2): signing the publish script's
# upload grant for one bundle, and reading a bundle's size before it's
# published. The software bundles only (releases/), not the clips or the
# photos beside them in the bucket. Node signs with the storage user's key
# (iam.tf) because its two-hour download links must outlive the signer's
# credentials; the catalogue's grants last 15 minutes, and the SDK renews
# the role's credentials 15 minutes before they end.
resource "aws_iam_role_policy" "server_task_bundles" {
  name = "release-bundles"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # A signed URL carries the signer's permissions, so signing the
        # upload needs PutObject; a bundle's size is a HeadObject, which is
        # GetObject.
        Sid      = "Bundles"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject"]
        Resource = "${aws_s3_bucket.storage.arn}/releases/*"
      },
      {
        # Not for listing anything. Without it S3 answers 403 instead of
        # 404 for a bundle not uploaded yet, and publishing before the
        # upload has to be a 409, not an error. (A prefix condition can't
        # narrow it: a HeadObject has no prefix to match.)
        Sid      = "MissingIsNotFound"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.storage.arn
      }
    ]
  })
}

# Events (step 4, module 3): the doorbells' clips, from the upload grant
# to playback and the hourly clean-up. A clip is uploaded under pending/
# and copied to clips/ when the doorbell confirms it (a copy reads one and
# writes the other); links are signed for 15 minutes, as the catalogue's.
# Not releases/, and not the faces' photos (faces/, below).
# A missing clip is a 404 through the bundles' ListBucket above.
resource "aws_iam_role_policy" "server_task_clips" {
  name = "event-clips"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "Clips"
      Effect   = "Allow"
      Action   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"]
      Resource = ["${aws_s3_bucket.storage.arn}/pending/*", "${aws_s3_bucket.storage.arn}/clips/*"]
    }]
  })
}

# The faces (step 4, module 4): the people a doorbell knows. Their
# photos are written and deleted under faces/ with this role; the
# two-hour links the doorbell downloads them by are signed with the
# storage user's key (its two secrets above), since a link dies with
# the credentials that signed it and this role's are temporary.
# GetObject still, so a photo's size and a link signed here without
# the key work. And the list itself goes to the doorbell through IoT
# Core's publish API: on its faces-sync topic only. Each command gets
# its topic when the module that sends it moves (the commands, below).
resource "aws_iam_role_policy" "server_task_faces" {
  name = "doorbell-faces"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "Photos"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.storage.arn}/faces/*"
      },
      {
        # Down topics only, as Node's: the server can never publish on a
        # doorbell's up topics and pass for one.
        Sid      = "SendTheList"
        Effect   = "Allow"
        Action   = "iot:Publish"
        Resource = "${local.iot_arn}:topic/porchlight/*/down/faces-sync"
      }
    ]
  })
}

# Asking the doorbell to do something (step 4, module 5): Update now,
# and scanning for and joining a network, each on its own down topic and
# no other. The update's two-hour download link is signed with the
# storage user's key, which may read releases/ already; nothing in the
# bucket is added here. And telling it it was deleted (module 7).
resource "aws_iam_role_policy" "server_task_commands" {
  name = "doorbell-commands"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "AskTheDoorbell"
      Effect = "Allow"
      Action = "iot:Publish"
      Resource = [
        for command in ["update", "wifi-scan", "wifi-join", "removed"] :
        "${local.iot_arn}:topic/porchlight/*/down/${command}"
      ]
    }]
  })
}

# Deleting a doorbell and an account (step 4, module 7), as Node does it
# (iam.tf), and no more than that part of Node's grants: retiring the
# doorbell's certificates and deleting its thing, deleting its KVS
# channel and stream, and ending or deleting a person's Cognito
# identities. Its clips and photos go with the grants above.
resource "aws_iam_role_policy" "server_task_removals" {
  name = "removals"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Doorbells' things and certificates only, and the one policy they
        # get. Making and attaching are the doorbell's own call's (below);
        # it retires the certificates a new one replaces with these.
        Sid    = "RetireDoorbellIdentities"
        Effect = "Allow"
        Action = [
          "iot:ListThingPrincipals", "iot:DetachThingPrincipal", "iot:DeleteThing",
          "iot:UpdateCertificate", "iot:DeleteCertificate",
          "iot:ListAttachedPolicies", "iot:DetachPolicy"
        ]
        Resource = [
          "${local.iot_arn}:thing/*",
          "${local.iot_arn}:cert/*",
          aws_iot_policy.doorbell.arn
        ]
      },
      {
        # Only porchlight-*, the names the doorbells' channels and streams
        # are given. Unlinking the stream first, as AWS requires.
        Sid    = "DeleteDoorbellVideo"
        Effect = "Allow"
        Action = [
          "kinesisvideo:DescribeSignalingChannel", "kinesisvideo:UpdateMediaStorageConfiguration",
          "kinesisvideo:DeleteSignalingChannel",
          "kinesisvideo:DescribeStream", "kinesisvideo:DeleteStream"
        ]
        Resource = [
          "${local.kvs_arn}:channel/porchlight-*/*",
          "${local.kvs_arn}:stream/porchlight-*/*"
        ]
      },
      {
        # "Sign out everywhere" and deleting an account.
        Sid      = "EndUserSessions"
        Effect   = "Allow"
        Action   = ["cognito-idp:AdminUserGlobalSignOut", "cognito-idp:AdminDeleteUser"]
        Resource = aws_cognito_user_pool.users.arn
      }
    ]
  })
}

# The doorbell's own calls (step 4, module 8): its certificate, signed
# from its own request in exchange for its credential, then its thing
# made and the two attached, as Node (iam.tf); the certificates it
# replaces are retired with the grants above. Then its KVS channel and
# stream, made after the answer if it has none (liveview/_video.py,
# Node's ensureVideo); describing and linking them are above too.
resource "aws_iam_role_policy" "server_task_hardware" {
  name = "doorbell-hardware"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Signing has no resource to scope to: the certificate does not
        # exist yet.
        Sid      = "SignDoorbellCertificates"
        Effect   = "Allow"
        Action   = "iot:CreateCertificateFromCsr"
        Resource = "*"
      },
      {
        # Doorbells' things and certificates only, and the one policy they
        # get: the server cannot attach any other.
        Sid      = "MakeDoorbellIdentities"
        Effect   = "Allow"
        Action   = ["iot:DescribeThing", "iot:CreateThing", "iot:AttachThingPrincipal", "iot:AttachPolicy"]
        Resource = ["${local.iot_arn}:thing/*", "${local.iot_arn}:cert/*", aws_iot_policy.doorbell.arn]
      },
      {
        Sid    = "MakeDoorbellVideo"
        Effect = "Allow"
        Action = [
          "kinesisvideo:CreateSignalingChannel", "kinesisvideo:CreateStream",
          "kinesisvideo:DescribeMediaStorageConfiguration"
        ]
        Resource = [
          "${local.kvs_arn}:channel/porchlight-*/*",
          "${local.kvs_arn}:stream/porchlight-*/*"
        ]
      }
    ]
  })
}

# The live view (step 4, module 9), as Node does it (iam.tf, DoorbellVideo)
# and no more than that part of Node's grants: a viewer's URL signed
# (ConnectAsViewer) with its TURN servers, and the viewer joined to the
# doorbell's storage session, which AWS checks against the stream too
# (DescribeStream, above, and GetDataEndpoint). Never ConnectAsMaster or
# PutMedia: the server cannot be a doorbell. And asking the doorbell for
# its call, and ending it, each on its own down topic.
resource "aws_iam_role_policy" "server_task_live_view" {
  name = "live-view"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "WatchDoorbells"
        Effect = "Allow"
        Action = [
          "kinesisvideo:GetSignalingChannelEndpoint", "kinesisvideo:GetIceServerConfig",
          "kinesisvideo:ConnectAsViewer", "kinesisvideo:JoinStorageSessionAsViewer"
        ]
        Resource = "${local.kvs_arn}:channel/porchlight-*/*"
      },
      {
        Sid      = "JoinCheckedAgainstTheStream"
        Effect   = "Allow"
        Action   = ["kinesisvideo:DescribeStream", "kinesisvideo:GetDataEndpoint"]
        Resource = "${local.kvs_arn}:stream/porchlight-*/*"
      },
      {
        Sid    = "AskForTheCall"
        Effect = "Allow"
        Action = "iot:Publish"
        Resource = [
          for command in ["viewer-requested", "call-end"] :
          "${local.iot_arn}:topic/porchlight/*/down/${command}"
        ]
      }
    ]
  })
}

# The doorbell factory (porchlight mint, Node's scripts/mint-device.mjs
# until 2026-12-30): run by hand in a running copy through ECS Exec, where
# the database, the claim codes' key and the server's address already are
# (infra/README.md, step 10). These four are ECS Exec's own channels,
# between the copy's agent and Session Manager; AWS names no resource for
# them.
resource "aws_iam_role_policy" "server_task_exec" {
  name = "ecs-exec"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "ShellForTheFactory"
      Effect = "Allow"
      Action = [
        "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel",
        "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"
      ]
      Resource = "*"
    }]
  })
}

# ---------------------------------------------------------------------
# Network: only the ALB reaches the copies; they reach out freely
# (DocumentDB, Redis, Cognito, the push services, ECR, CloudWatch, SSM).
# ---------------------------------------------------------------------

resource "aws_security_group" "server" {
  name        = local.server_name
  description = "Python server: in from the ALB only, everything out"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = local.server_name }
}

resource "aws_vpc_security_group_ingress_rule" "server_from_alb" {
  security_group_id            = aws_security_group.server.id
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = local.server_port
  to_port                      = local.server_port
}

resource "aws_vpc_security_group_egress_rule" "server_all" {
  security_group_id = aws_security_group.server.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_vpc_security_group_egress_rule" "alb_to_server" {
  security_group_id            = aws_security_group.alb.id
  referenced_security_group_id = aws_security_group.server.id
  ip_protocol                  = "tcp"
  from_port                    = local.server_port
  to_port                      = local.server_port
}

# The database's second rule, beside the Node server's (database.tf).
resource "aws_vpc_security_group_ingress_rule" "docdb_from_server" {
  security_group_id            = aws_security_group.docdb.id
  referenced_security_group_id = aws_security_group.server.id
  ip_protocol                  = "tcp"
  from_port                    = 27017
  to_port                      = 27017
}

# ---------------------------------------------------------------------
# The load balancer's side
# ---------------------------------------------------------------------

resource "aws_lb_target_group" "server" {
  name        = local.server_name
  vpc_id      = aws_vpc.main.id
  target_type = "ip"
  protocol    = "HTTP"
  port        = local.server_port

  # Uvicorn gives open requests 20 seconds on SIGTERM; this lets them
  # finish before the copy is dropped from the ALB.
  deregistration_delay = 30

  # Shallow on purpose: a copy that answers is healthy. If the health
  # check asked the database, a database blip would make every copy
  # unhealthy at once and ECS would replace them all. A copy that can't
  # reach the database at all never starts (it makes its indexes first),
  # so a bad release still fails its deploy.
  health_check {
    path                = "/api/health"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  tags = { Name = local.server_name }
}

# The dark launch: with this header, any request goes to Python, so a
# module can be tried in production before it moves. Not a secret and not
# a security boundary - Python checks sign-ins as Node does, and answers
# 404 for routes it doesn't have.
resource "aws_lb_listener_rule" "server_by_header" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 10

  condition {
    http_header {
      http_header_name = local.server_test_hdr
      values           = ["python"]
    }
  }

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.server.arn
  }
}

# Notifications, the first module to move (step 4, phase D): this share of
# /api/push/* goes to Python, the rest to Node, request by request (no
# stickiness: the routes keep nothing between requests, and both servers
# read and write the same subscriptions). Node keeps its push routes until
# the move is trusted, so the way back is push_to_python_percent = 0 and
# an apply, which takes effect within seconds.
#
# The ALB doesn't fail over between weighted groups: a share whose group
# has no healthy copy fails until ECS replaces it (~1 minute; the
# server_unhealthy alarm). At 100 that's the one copy, as Node is one
# server.
resource "aws_lb_listener_rule" "push_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 20

  condition {
    path_pattern {
      values = ["/api/push/*"]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.push_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.push_to_python_percent
      }
      # As AWS stores it when off, so the plan stays clean.
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# Updates' catalogue, the second module to move (step 4, module 2): the
# build machine's publishing and the app's latest release. Publishing is
# a few requests a month, so no split to watch: 0 or 100. Node keeps its
# release routes until the move is trusted, so the way back is
# releases_to_python_percent = 0 and an apply. A doorbell's update
# (/api/devices/:id/update) stays with Node, as the rest of the rollout.
resource "aws_lb_listener_rule" "release_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 30

  condition {
    path_pattern {
      values = ["/api/releases", "/api/releases/*"]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.releases_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.releases_to_python_percent
      }
      # As AWS stores it when off, so the plan stays clean.
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# Events, the third module (step 4, module 3): the doorbell's events and
# clip uploads, and the app's event list, saving and playback. The rest of
# /api/devices/* (the doorbells themselves, recordings, the rollout) stays
# with Node.
resource "aws_lb_listener_rule" "event_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 40

  condition {
    path_pattern {
      values = ["/api/devices/*/events", "/api/devices/*/events/*", "/api/clips/*"]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.events_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.events_to_python_percent
      }
      # As AWS stores it when off, so the plan stays clean.
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# The faces, the fourth module (step 4, module 4): the people a doorbell
# knows and their photos. The doorbell's side of it (its hello, its
# verdicts) comes through the inbox, which the Python worker reads since
# module 8 (worker.tf), or Node until its INBOX_READER says python.
resource "aws_lb_listener_rule" "face_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 50

  condition {
    path_pattern {
      values = ["/api/devices/*/faces", "/api/devices/*/faces/*"]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.faces_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.faces_to_python_percent
      }
      # As AWS stores it when off, so the plan stays clean.
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# Asking the doorbell to do something, the fifth module (step 4, module
# 5): Update now, and scanning for and joining a network. What the
# doorbell answers comes through the inbox (worker.tf). `/*` also takes a
# slash at the end, which both servers allow.
resource "aws_lb_listener_rule" "command_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 60

  condition {
    path_pattern {
      values = [
        "/api/devices/*/update", "/api/devices/*/update/*",
        "/api/devices/*/wifi", "/api/devices/*/wifi/*",
      ]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.commands_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.commands_to_python_percent
      }
      # As AWS stores it when off, so the plan stays clean.
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# The app's main screen, the sixth module (step 4, module 6): the list,
# adding, claiming, joining, a doorbell's details and settings, a
# person's notification settings and seen mark, the share code and the
# members list. Regular expressions, because `*` can't tell these paths
# from the others: /api/devices/* also covers the doorbell's own /self
# and /iot-certificate (rule 90) and the live view (Node's). Each one
# allows a slash at the end, as both servers do.
resource "aws_lb_listener_rule" "doorbell_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 70

  condition {
    path_pattern {
      regex_values = [
        "^/api/devices/?$",
        "^/api/devices/(claim|join)/?$",
        "^/api/devices/[^/]+/(preferences|seen|share-code|members)/?$",
      ]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.doorbells_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.doorbells_to_python_percent
      }
      # As AWS stores it when off, so the plan stays clean.
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# A doorbell's own path: its details (GET) and settings (PATCH). DELETE
# is module 7's rule, below. Not OPTIONS: Node answers the browser's
# preflight for the path, as both allow the same.
resource "aws_lb_listener_rule" "doorbell_details" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 71

  condition {
    path_pattern {
      regex_values = ["^/api/devices/[^/]+/?$"]
    }
  }

  condition {
    http_request_method {
      values = ["GET", "PATCH"]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.doorbells_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.doorbells_to_python_percent
      }
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# Deleting a doorbell and removing someone from one (step 4, module 7):
# DELETE only, on a doorbell's own path and on a member's. The Python
# server asks Node, over Redis, to close the live connections Node still
# holds. OPTIONS stays with Node, as for rule 71.
resource "aws_lb_listener_rule" "removal_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 72

  condition {
    path_pattern {
      regex_values = [
        "^/api/devices/[^/]+/?$",
        "^/api/devices/[^/]+/members/[^/]+/?$",
      ]
    }
  }

  condition {
    http_request_method {
      values = ["DELETE"]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.accounts_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.accounts_to_python_percent
      }
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# The account (module 7): who you are, your name, signing out everywhere
# and deleting the account. Every method: the paths are only these.
resource "aws_lb_listener_rule" "account_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 80

  condition {
    path_pattern {
      regex_values = ["^/api/auth/(me|sign-out-everywhere)/?$"]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.accounts_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.accounts_to_python_percent
      }
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# The doorbell's own calls (module 8): what it is (/self), and its
# certificate in exchange for its credential (/iot-certificate). Every
# method: the paths are only these, and the doorbell is no browser.
resource "aws_lb_listener_rule" "hardware_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 90

  condition {
    path_pattern {
      regex_values = ["^/api/devices/[^/]+/(self|iot-certificate)/?$"]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.hardware_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.hardware_to_python_percent
      }
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# The screens and the live view (module 9): the browsers' socket (/signal),
# the way in to a doorbell's call, the talk and recording turns, and the
# recordings made from the live view. All or none: the call and the turns
# live with the screens, and Node and Python don't share theirs. The ALB
# keeps a socket on the server it opened on, whatever the weights after.
resource "aws_lb_listener_rule" "screens_routes" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 100

  condition {
    path_pattern {
      regex_values = [
        "^/signal/?$",
        "^/api/devices/[^/]+/(live|talk|record|recordings)(/.*)?$",
      ]
    }
  }

  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.server.arn
        weight = var.screens_to_python_percent
      }
      target_group {
        arn    = aws_lb_target_group.node.arn
        weight = 100 - var.screens_to_python_percent
      }
      stickiness {
        enabled  = false
        duration = 1
      }
    }
  }
}

# ---------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------

resource "aws_ecs_cluster" "main" {
  name = local.server_cluster

  # Container Insights bills per metric; the ALB's and ECS's own free
  # metrics are enough for one service.
  setting {
    name  = "containerInsights"
    value = "disabled"
  }

  # ECS Exec (the factory, server_task_exec) with nothing logged: what a
  # mint prints is a doorbell's credential and claim code, which must never
  # land in a log. Who ran what is in CloudTrail (ExecuteCommand); what it
  # printed is nowhere.
  configuration {
    execute_command_configuration {
      logging = "NONE"
    }
  }
}

resource "aws_ecs_task_definition" "server" {
  family                   = local.server_name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.server_execution.arn
  task_role_arn            = aws_iam_role.server_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  # ECS Exec's agent writes its state and logs inside the container, which
  # the read-only root refuses: these folders, and nothing else, are
  # writable, empty at each start and gone at each stop. AWS's docs say ECS
  # Exec doesn't support a read-only root, and these mounts are the way
  # round it AWS's re:Post gives. Should they stop working, ECS Exec fails
  # to connect and the server goes on as before.
  dynamic "volume" {
    for_each = local.server_exec_folders
    content {
      name = volume.key
    }
  }

  container_definitions = jsonencode([{
    name      = "api"
    image     = "${aws_ecr_repository.server.repository_url}:${var.server_image_tag}"
    command   = ["api"]
    essential = true

    portMappings = [{ containerPort = local.server_port, protocol = "tcp" }]

    # Nothing in the image writes to its own files (bytecode is compiled
    # at build time), so they are read-only: code that got in can't
    # rewrite the server.
    readonlyRootFilesystem = true
    stopTimeout            = 30
    mountPoints = [
      for name, path in local.server_exec_folders :
      { sourceVolume = name, containerPath = path, readOnly = false }
    ]

    environment = [
      { name = "PORT", value = tostring(local.server_port) },
      # The ALB's addresses: Uvicorn takes the client's address from the
      # X-Forwarded-For they add, reading from the right, and from no one
      # else.
      { name = "FORWARDED_ALLOW_IPS", value = aws_vpc.main.cidr_block },
      { name = "CLIENT_ORIGIN", value = local.app_origin },
      { name = "COGNITO_USER_POOL_ID", value = aws_cognito_user_pool.users.id },
      { name = "COGNITO_CLIENT_ID", value = aws_cognito_user_pool_client.app.id },
      # Where the doorbells' software bundles (releases/) and clips
      # (pending/, clips/) go, and its region.
      { name = "STORAGE_BUCKET", value = aws_s3_bucket.storage.bucket },
      { name = "AWS_REGION", value = var.region },
      # Redis (redis.tf), signed in to as porchlight-server with the task
      # role: no password in the address, or anywhere.
      { name = "REDIS_URL", value = "rediss://${aws_elasticache_user.server.user_name}@${local.redis_url}" },
      { name = "REDIS_IAM_CACHE", value = aws_elasticache_serverless_cache.main.name },
      # IoT Core's data endpoint, through which the server tells a
      # doorbell things (the faces' list): the one Node reads from SSM.
      { name = "IOT_DATA_ENDPOINT", value = data.aws_iot_endpoint.data.endpoint_address },
      # The one IoT policy a doorbell's new certificate gets (iot.tf), by
      # name from the resource, as Node's (config.tf).
      { name = "IOT_DEVICE_POLICY", value = aws_iot_policy.doorbell.name },
      # Live video's two settings, as Node's (config.tf): with both, deleting
      # a doorbell deletes its KVS channel and stream too.
      { name = "VIDEO_CREDENTIALS_ENDPOINT", value = data.aws_iot_endpoint.credentials.endpoint_address },
      { name = "VIDEO_ROLE_ALIAS", value = aws_iot_role_alias.doorbell_video.alias },
      # The address the doorbells call, which the factory writes on a new
      # doorbell's birth certificate (porchlight mint). The api reads
      # nothing from it.
      { name = "PUBLIC_API_URL", value = "https://${local.api_host}" },
    ]

    # The Node API's own parameters, the same values: one database URI
    # (it carries no password: the login is the task role), and the one
    # VAPID pair every browser subscribed with.
    secrets = [for name in local.server_secrets : { name = name, valueFrom = "${local.app_param_arn}/${name}" }]

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "server"
      }
    }
  }])
}

resource "aws_ecs_service" "server" {
  name             = local.server_name
  cluster          = aws_ecs_cluster.main.id
  task_definition  = aws_ecs_task_definition.server.arn
  desired_count    = 1
  launch_type      = "FARGATE"
  platform_version = "LATEST"
  propagate_tags   = "SERVICE"

  # ECS Exec, for the doorbell factory (server_task_exec): the one way into
  # a running copy, by hand, with the admin's AWS sign-in. There's no SSH.
  enable_execute_command = true

  # Rolling: a new copy starts and must be healthy before an old one
  # stops. A release whose copies keep failing is rolled back to the
  # last one that worked, on its own.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  health_check_grace_period_seconds = 30

  network_configuration {
    subnets          = [aws_subnet.public.id, aws_subnet.public_b.id]
    security_groups  = [aws_security_group.server.id]
    assign_public_ip = true
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.server.arn
    container_name   = "api"
    container_port   = local.server_port
  }

  # The apply waits until the copy is running and healthy, so a broken
  # first start fails here rather than quietly.
  wait_for_steady_state = true

  lifecycle {
    # The image is the workflow's, the count is autoscaling's.
    ignore_changes = [task_definition, desired_count]
  }

  # The target group must be attached to the ALB before a service can use it.
  depends_on = [aws_lb_listener_rule.server_by_header]
}

# Between 1 and 3 copies, on CPU. One is plenty today; this is the
# "scales on its own" the rewrite is for.
resource "aws_appautoscaling_target" "server" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.server.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 1
  max_capacity       = 3
}

resource "aws_appautoscaling_policy" "server_cpu" {
  name               = "porchlight-server-cpu"
  service_namespace  = aws_appautoscaling_target.server.service_namespace
  resource_id        = aws_appautoscaling_target.server.resource_id
  scalable_dimension = aws_appautoscaling_target.server.scalable_dimension
  policy_type        = "TargetTrackingScaling"

  target_tracking_scaling_policy_configuration {
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
    target_value       = 60
    scale_out_cooldown = 60
    scale_in_cooldown  = 300
  }
}

# ---------------------------------------------------------------------
# Alarms, to the same topic as the rest (alerts.tf)
# ---------------------------------------------------------------------

resource "aws_cloudwatch_metric_alarm" "server_unhealthy" {
  alarm_name        = "porchlight-server-unhealthy"
  alarm_description = "The load balancer sees no healthy Python server for two minutes. Check the porchlight-server service's events and its newest logs (stream prefix server/)."

  namespace   = "AWS/ApplicationELB"
  metric_name = "HealthyHostCount"
  dimensions = {
    LoadBalancer = aws_lb.api.arn_suffix
    TargetGroup  = aws_lb_target_group.server.arn_suffix
  }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 2
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"

  alarm_actions = [aws_sns_topic.alerts.arn]
  ok_actions    = [aws_sns_topic.alerts.arn]
}

# Some 5xx are the server's honest answer (502 when a push service
# refuses a test notification), so one or two aren't news; more than five
# in five minutes is.
resource "aws_cloudwatch_metric_alarm" "server_errors" {
  alarm_name        = "porchlight-server-errors"
  alarm_description = "The Python server answered more than five 5xx in five minutes. Read its logs (stream prefix server/) for level ERROR."

  namespace   = "AWS/ApplicationELB"
  metric_name = "HTTPCode_Target_5XX_Count"
  dimensions = {
    LoadBalancer = aws_lb.api.arn_suffix
    TargetGroup  = aws_lb_target_group.server.arn_suffix
  }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 5
  # No requests, no data: the healthy case while nothing is routed here.
  treat_missing_data = "notBreaching"

  alarm_actions = [aws_sns_topic.alerts.arn]
  ok_actions    = [aws_sns_topic.alerts.arn]
}
