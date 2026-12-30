# The server's settings. The plain ones are in its task definitions
# (server.tf, worker.tf), from the resources they name. The secrets
# (MONGODB_URI, CLAIM_CODE_PEPPER, RELEASE_TOKEN, the storage and Web Push
# keys) are SecureString parameters under /porchlight/prod/app/, put by hand
# with infra/scripts/put-secret.sh, because anything Terraform creates is
# written in plain text into its state file. ECS reads them into a copy's
# environment when it starts (local.server_secrets), so a new value takes a
# release, not an image.
#
# Until 2026-12-30 the plain values were parameters here too, for Node's
# server on the EC2 instance, and Caddy's had a path of its own.

locals {
  api_host   = "api.${var.domain}"
  app_origin = "https://${var.domain}"
}

# The doorbells' link through IoT Core (iot.tf): where commands to them
# are published. Asked of AWS rather than written out - the endpoint is the
# account's own.
data "aws_iot_endpoint" "data" {
  endpoint_type = "iot:Data-ATS"
}

# Live video through KVS (video.tf): where a doorbell exchanges its
# certificate for credentials, and the role alias it asks for. The server
# hands both to the doorbell in viewer-requested, so nothing
# account-specific is in the image.
data "aws_iot_endpoint" "credentials" {
  endpoint_type = "iot:CredentialProvider"
}

# ---------------------------------------------------------------------
# DNS: api.<domain> -> the load balancer.
#
# DNS-only (grey cloud), not proxied through Cloudflare: a CNAME to the
# ALB's name, and TLS at the ALB (loadbalancer.tf). The name never
# changes; it is in every doorbell. The web app's own record is in web.tf.
# ---------------------------------------------------------------------

resource "cloudflare_dns_record" "api" {
  zone_id = var.cloudflare_zone_id
  name    = local.api_host
  type    = "CNAME"
  content = aws_lb.api.dns_name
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
