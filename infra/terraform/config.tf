# Runtime configuration lives in SSM Parameter Store, in two paths:
#
#   /porchlight/prod/app/<NAME>    the API's environment, one parameter per variable
#   /porchlight/prod/proxy/<NAME>  Caddy's, which never sees the app's secrets
#
# deploy.sh reads each path into an env file at release time, so changing
# a value is `put-parameter` plus a redeploy - no image rebuild.
#
# Only the non-secret values are declared here. The secrets (MONGODB_URI,
# CLAIM_CODE_PEPPER, the storage and Web Push keys) are put by hand
# with infra/scripts/put-secret.sh, because anything Terraform creates is
# written in plain text into its state file. deploy.sh refuses to release
# while any required one is missing, and says which.

locals {
  api_host   = "api.${var.domain}"
  app_origin = "https://${var.domain}"
}

resource "aws_ssm_parameter" "public_api_url" {
  name  = "${local.param_prefix}/app/PUBLIC_API_URL"
  type  = "String"
  value = "https://${local.api_host}"
}

resource "aws_ssm_parameter" "client_origin" {
  name  = "${local.param_prefix}/app/CLIENT_ORIGIN"
  type  = "String"
  value = local.app_origin
}

resource "aws_ssm_parameter" "storage_bucket" {
  name  = "${local.param_prefix}/app/STORAGE_BUCKET"
  type  = "String"
  value = aws_s3_bucket.storage.bucket
}

# The doorbells' link through IoT Core (iot.tf): where what they say
# waits, and where commands to them are published. Asked of AWS rather
# than written out - the endpoint is the account's own.
data "aws_iot_endpoint" "data" {
  endpoint_type = "iot:Data-ATS"
}

resource "aws_ssm_parameter" "device_inbox_url" {
  name  = "${local.param_prefix}/app/DEVICE_INBOX_URL"
  type  = "String"
  value = aws_sqs_queue.device_inbox.url
}

# Whether Node reads that inbox and runs the update round (node), or
# leaves both to the Python worker (python; worker.tf), during step 4's
# module 8. Node reads it when it starts (deploy.sh), so a change takes a
# Node restart.
resource "aws_ssm_parameter" "inbox_reader" {
  name  = "${local.param_prefix}/app/INBOX_READER"
  type  = "String"
  value = var.inbox_reader

  lifecycle {
    precondition {
      condition     = var.inbox_reader == "node" || var.worker_copies > 0
      error_message = "inbox_reader = python with worker_copies = 0 leaves the doorbells' messages unread."
    }
  }
}

resource "aws_ssm_parameter" "iot_data_endpoint" {
  name  = "${local.param_prefix}/app/IOT_DATA_ENDPOINT"
  type  = "String"
  value = data.aws_iot_endpoint.data.endpoint_address
}

# The policy every doorbell's certificate is attached to when the API
# issues it - by name from the resource, so the two cannot drift apart.
resource "aws_ssm_parameter" "iot_device_policy" {
  name  = "${local.param_prefix}/app/IOT_DEVICE_POLICY"
  type  = "String"
  value = aws_iot_policy.doorbell.name
}

# Live video through KVS (video.tf): where a doorbell exchanges its
# certificate for credentials, and the role alias it asks for. The API hands
# both to the doorbell in viewer-requested, so nothing account-specific is
# in the image. Both or neither - see the API's config/video.js.
data "aws_iot_endpoint" "credentials" {
  endpoint_type = "iot:CredentialProvider"
}

resource "aws_ssm_parameter" "video_credentials_endpoint" {
  name  = "${local.param_prefix}/app/VIDEO_CREDENTIALS_ENDPOINT"
  type  = "String"
  value = data.aws_iot_endpoint.credentials.endpoint_address
}

resource "aws_ssm_parameter" "video_role_alias" {
  name  = "${local.param_prefix}/app/VIDEO_ROLE_ALIAS"
  type  = "String"
  value = aws_iot_role_alias.doorbell_video.alias
}

# Whose tokens the API accepts: Cognito's, from this pool and this app
# client (cognito.tf). Both or neither - see the API's config.
resource "aws_ssm_parameter" "cognito_user_pool_id" {
  name  = "${local.param_prefix}/app/COGNITO_USER_POOL_ID"
  type  = "String"
  value = aws_cognito_user_pool.users.id
}

resource "aws_ssm_parameter" "cognito_client_id" {
  name  = "${local.param_prefix}/app/COGNITO_CLIENT_ID"
  type  = "String"
  value = aws_cognito_user_pool_client.app.id
}

resource "aws_ssm_parameter" "api_domain" {
  name  = "${local.param_prefix}/proxy/API_DOMAIN"
  type  = "String"
  value = local.api_host
}

resource "aws_ssm_parameter" "acme_email" {
  name  = "${local.param_prefix}/proxy/ACME_EMAIL"
  type  = "String"
  value = var.alert_email
}

resource "aws_ssm_parameter" "log_group" {
  name  = "${local.param_prefix}/proxy/LOG_GROUP"
  type  = "String"
  value = aws_cloudwatch_log_group.app.name
}

# ---------------------------------------------------------------------
# DNS: api.<domain> -> the load balancer, or the Elastic IP.
#
# DNS-only (grey cloud), not proxied through Cloudflare. Behind the ALB,
# a CNAME to its name and TLS at the ALB (loadbalancer.tf). Without it, an
# A record to the Elastic IP and TLS at Caddy, with its Let's Encrypt
# certificate: how it was before the ALB, and the way back to it. The
# name never changes; it is in every doorbell. The web app's own record is
# in web.tf.
# ---------------------------------------------------------------------

resource "cloudflare_dns_record" "api" {
  zone_id = var.cloudflare_zone_id
  name    = local.api_host
  type    = var.api_via_load_balancer ? "CNAME" : "A"
  content = var.api_via_load_balancer ? aws_lb.api.dns_name : aws_eip.api.public_ip
  ttl     = 300
  proxied = false
}

# ---------------------------------------------------------------------
# Budget. The first line of defence against a bill, and the one AWS
# onboarding task that also earns Free Plan credits.
# ---------------------------------------------------------------------

resource "aws_budgets_budget" "monthly" {
  name         = "porchlight-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  # Counts what the account uses, before credits. AWS's default counts
  # after them, which reads $0 for as long as credits pay: no warning about
  # a resource left running, and none about the burn that decides when the
  # credits run out. Everything else stays at AWS's defaults.
  cost_types {
    include_credit = false
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }
}
