locals {
  param_prefix = "/porchlight/prod"
  log_group    = "/porchlight/prod"
}

data "aws_caller_identity" "current" {}

# ---------------------------------------------------------------------
# Object storage: the identity the server signs its two-hour links with.
#
# A user with a long-lived key, not the task role, on purpose. A
# presigned URL is only good while the credentials that signed it are,
# and a role's credentials are temporary: a URL signed late in their life
# dies early, whatever expiry it was given. The doorbell needs two-hour
# URLs for face photos and OTA bundles, and only a user's key can promise
# that (up to seven days). Everything else signs with the task role.
#
# The user can touch this one bucket and nothing else, and has no console
# password. Its key is created in the console and stored with
# infra/scripts/put-secret.sh - never here, or the secret would sit in
# the Terraform state in plain text.
#
# No group: groups are for people. This is one workload with one policy.
# ---------------------------------------------------------------------

resource "aws_iam_user" "storage" {
  name = "porchlight-storage"
  path = "/service/"

  # Creating an access key in the console with a description tags this
  # user with the key's ID and that description. Those tags belong to the
  # key, not to this code - and a key ID has no place in a public repo.
  lifecycle {
    ignore_changes = [tags]
  }
}

resource "aws_iam_user_policy" "storage" {
  name = "porchlight-storage"
  user = aws_iam_user.storage.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Everything the API does to an object or signs a URL for:
        # upload, read and size (HeadObject is a GetObject), copy (read
        # the source, write the target) and delete. A signed URL carries
        # the signer's permissions, so signing alone needs these too.
        Sid      = "Objects"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.storage.arn}/*"
      },
      {
        # Not for listing anything. Without it S3 answers 403 instead of
        # 404 for an object that does not exist, and storage.js reads a
        # 404 as "not uploaded (yet)" - a repeated confirm would fail.
        Sid      = "MissingIsNotFound"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.storage.arn
      }
    ]
  })
}

# ---------------------------------------------------------------------
# IoT Core's rules: the identity they deliver doorbell messages with.
#
# Trusted by the IoT service only on behalf of this account's porchlight_
# rules. Without those conditions, IoT Core working for some other
# account could be talked into using it - the "confused deputy". It may
# add messages to the inbox and write down a rule's failures, and nothing
# else: it cannot read the queue or touch the dead-letter queue.
# ---------------------------------------------------------------------

resource "aws_iam_role" "iot_rules" {
  name        = "porchlight-iot-rules"
  description = "IoT Core rules: deliver doorbell messages to SQS"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "iot.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnLike      = { "aws:SourceArn" = "${local.iot_arn}:rule/porchlight_*" }
      }
    }]
  })
}

resource "aws_iam_role_policy" "iot_rules" {
  name = "deliver-device-messages"
  role = aws_iam_role.iot_rules.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "DeliverToInbox"
        Effect   = "Allow"
        Action   = "sqs:SendMessage"
        Resource = aws_sqs_queue.device_inbox.arn
      },
      {
        Sid      = "ReportRuleErrors"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.iot_rule_errors.arn}:*"
      }
    ]
  })
}

# ---------------------------------------------------------------------
# GitHub Actions: deploys with a token GitHub mints per run, exchanged
# for short-lived AWS credentials. There is no AWS key stored in GitHub,
# so there is none to leak - which matters more than usual on a public
# repository.
# ---------------------------------------------------------------------

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

locals {
  github_owner = split("/", var.github_repository)[0]
  github_name  = split("/", var.github_repository)[1]
  # Exactly what GitHub puts in `sub` - read off a rejected attempt in
  # CloudTrail, where the userName field records the subject presented.
  github_oidc_subject = "repo:${local.github_owner}@${var.github_owner_id}/${local.github_name}@${var.github_repository_id}:environment:production"
}

resource "aws_iam_role" "deploy" {
  name = "porchlight-github-deploy"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          # Only a job running in this repo's `production` environment.
          # Not a branch pattern: anyone can push a branch to a fork and
          # open a PR, but only this repo's settings decide which
          # branches may use the environment (main, in infra/README.md).
          "token.actions.githubusercontent.com:sub" = local.github_oidc_subject
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "deploy" {
  name = "porchlight-deploy"
  role = aws_iam_role.deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "EcrAuth"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid    = "PushImages"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
          "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:DescribeImages"
        ]
        Resource = aws_ecr_repository.server.arn
      },
      # The Python server (.github/workflows/deploy-server.yml): copy the
      # newest task definition with a new image, register it, and roll the
      # service onto it - the api's, then the worker's. Reading and
      # registering task definitions have no resource to scope to.
      {
        Sid      = "ServerTaskDefinitions"
        Effect   = "Allow"
        Action   = ["ecs:DescribeTaskDefinition", "ecs:RegisterTaskDefinition"]
        Resource = "*"
      },
      {
        # By name, not by reference: the workflow pushes the first image
        # before the service exists.
        Sid      = "ReleaseServer"
        Effect   = "Allow"
        Action   = ["ecs:UpdateService", "ecs:DescribeServices"]
        Resource = [local.server_svc_arn, local.worker_svc_arn]
      },
      {
        # A task definition names its two roles, so registering one means
        # handing them to ECS - these, and only to ECS's tasks.
        Sid      = "HandServerRolesToEcs"
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = [aws_iam_role.server_execution.arn, aws_iam_role.server_task.arn, aws_iam_role.worker_task.arn]
        Condition = {
          StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" }
        }
      },
      # The web app (.github/workflows/deploy-web.yml). The same role as the
      # server's: both workflows run in the `production` environment and so
      # present the same OIDC subject - two roles trusting one subject
      # would not keep them apart, only look as if they did.
      {
        # Upload the new build, and delete what it no longer has.
        Sid      = "PublishWebApp"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.web.arn}/*"
      },
      {
        # `aws s3 sync` lists the bucket to see what changed.
        Sid      = "ListWebApp"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.web.arn
      },
      {
        # Tell CloudFront to fetch the new files, and wait until it has.
        Sid      = "RefreshWebApp"
        Effect   = "Allow"
        Action   = ["cloudfront:CreateInvalidation", "cloudfront:GetInvalidation"]
        Resource = aws_cloudfront_distribution.web.arn
      }
    ]
  })
}
