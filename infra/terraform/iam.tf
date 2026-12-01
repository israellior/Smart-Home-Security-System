locals {
  param_prefix = "/porchlight/prod"
  log_group    = "/porchlight/prod"
}

data "aws_caller_identity" "current" {}

# ---------------------------------------------------------------------
# The instance's own identity: what the server itself may do.
# ---------------------------------------------------------------------

resource "aws_iam_role" "api" {
  name = "porchlight-api-instance"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_instance_profile" "api" {
  name = "porchlight-api-instance"
  role = aws_iam_role.api.name
}

# Session Manager (the replacement for SSH) and Run Command (how deploys
# arrive) both need this.
resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.api.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "api" {
  name = "porchlight-api"
  role = aws_iam_role.api.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadSecrets"
        Effect   = "Allow"
        Action   = ["ssm:GetParametersByPath", "ssm:GetParameters"]
        Resource = "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter${local.param_prefix}*"
      },
      {
        # SecureString values are encrypted under the aws/ssm key; this
        # lets them be decrypted only when the request comes through SSM.
        Sid       = "DecryptSecretsViaSsm"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = "*"
        Condition = { StringEquals = { "kms:ViaService" = "ssm.${var.region}.amazonaws.com" } }
      },
      {
        Sid      = "PullImages"
        Effect   = "Allow"
        Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
        Resource = aws_ecr_repository.api.arn
      },
      {
        # Account-wide by design: this call has no resource to scope to.
        Sid      = "EcrAuth"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid      = "FetchReleases"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.releases.arn}/*"
      },
      {
        # Only as no-reply@ - a bug in the API cannot send as anyone else
        # at the domain. The resource is every identity in the account,
        # not just the domain's, because in the SES sandbox the check also
        # runs against the *recipient's* verified identity: scoped to the
        # domain alone, every send to a verified test address was refused.
        # The FromAddress condition is what does the limiting.
        Sid       = "SendAccountEmail"
        Effect    = "Allow"
        Action    = "ses:SendEmail"
        Resource  = "arn:aws:ses:${var.region}:${data.aws_caller_identity.current.account_id}:identity/*"
        Condition = { StringEquals = { "ses:FromAddress" = "no-reply@${var.domain}" } }
      },
      {
        Sid      = "ShipLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.app.arn}:*"
      },
      {
        # Write-only: the server can add a backup but cannot read, list or
        # delete one, so a compromised server can neither steal the
        # backups nor destroy them (versioning covers overwrites - see
        # storage.tf).
        Sid      = "WriteDbBackups"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.db_backups.arn}/*"
      }
    ]
  })
}

# ---------------------------------------------------------------------
# Object storage: the identity the API signs storage URLs with.
#
# A user with a long-lived key, not the instance role, on purpose. A
# presigned URL is only good while the credentials that signed it are,
# and the instance role's credentials are temporary: a URL signed late in
# their life dies early, whatever expiry it was given. The doorbell needs
# two-hour URLs for face photos and OTA bundles, and only a user's key
# can promise that (up to seven days).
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
        Resource = aws_ecr_repository.api.arn
      },
      {
        Sid      = "UploadRelease"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.releases.arn}/*"
      },
      {
        # Run Command against this one instance, with the one stock
        # document that runs a shell script - and nothing else.
        Sid    = "RunDeploy"
        Effect = "Allow"
        Action = "ssm:SendCommand"
        Resource = [
          aws_instance.api.arn,
          "arn:aws:ssm:${var.region}::document/AWS-RunShellScript"
        ]
      },
      {
        Sid      = "WatchDeploy"
        Effect   = "Allow"
        Action   = ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations"]
        Resource = "*"
      },
      # The web app (.github/workflows/deploy-web.yml). The same role as the
      # API's: both workflows run in the `production` environment and so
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
