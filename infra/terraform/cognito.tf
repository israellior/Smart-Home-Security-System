# ---------------------------------------------------------------------
# Accounts: Amazon Cognito holds who may sign in to the app, and how -
# passwords, passkeys, the authenticator app, Google. The API keeps
# everything else about a person in Mongo (name, memberships, push
# subscriptions), linked by Cognito's `sub`.
#
# Signing in happens on Cognito's own pages ("managed login") at
# auth.<domain>, and comes back to the app with tokens the API checks.
# Google is set up in the console, not here: its client secret is not
# something this state file should hold.
# ---------------------------------------------------------------------

locals {
  auth_host = "auth.${var.domain}"

  # Where Cognito may send a browser back to after signing in, and after
  # signing out - the app, and the dev server for local work.
  auth_callback_urls = ["${local.app_origin}/auth/callback", "http://localhost:5173/auth/callback"]
  auth_logout_urls   = ["${local.app_origin}/", "http://localhost:5173/"]
}

resource "aws_cognito_user_pool" "users" {
  name = "porchlight-users"

  # Passkeys and managed login need Essentials; Lite has neither. 10,000
  # users a month are free, and the allowance does not end after a year.
  user_pool_tier = "ESSENTIALS"

  # People sign in with their email; the username is Cognito's own.
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  username_configuration {
    case_sensitive = false
  }

  # Both required at sign-up, as the app requires them today. A pool's
  # attribute list is fixed once it exists, so these are decided here for
  # good. The constraints are Cognito's own defaults, written out so a plan
  # never sees a difference that is not there.
  schema {
    name                = "email"
    attribute_data_type = "String"
    required            = true
    mutable             = true
    string_attribute_constraints {
      min_length = 0
      max_length = 2048
    }
  }
  schema {
    name                = "name"
    attribute_data_type = "String"
    required            = true
    mutable             = true
    string_attribute_constraints {
      min_length = 0
      max_length = 2048
    }
  }

  # The app's own rule today: eight characters, no composition rules -
  # which is also what NIST recommends over "one capital, one symbol".
  password_policy {
    minimum_length                   = 8
    require_lowercase                = false
    require_uppercase                = false
    require_numbers                  = false
    require_symbols                  = false
    temporary_password_validity_days = 7
  }

  # A password, or a passkey; an authenticator app as a second factor for
  # whoever turns it on. No SMS (it costs per message, and has a sandbox of
  # its own) and no email codes (they need SES out of its sandbox).
  sign_in_policy {
    allowed_first_auth_factors = ["PASSWORD", "WEB_AUTHN"]
  }
  mfa_configuration = "OPTIONAL"
  software_token_mfa_configuration {
    enabled = true
  }

  # A passkey belongs to the domain it was made on. With managed login on
  # a custom domain Cognito requires that domain - and changing it later
  # would make everyone register their passkeys again. "required": the
  # device's fingerprint or PIN, every time, which is what makes a passkey
  # two factors on its own.
  web_authn_configuration {
    relying_party_id  = local.auth_host
    user_verification = "required"
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  # Cognito's own sender, not our SES: SES is in its sandbox, which would
  # stop anyone but a verified address from confirming a sign-up. Fifty
  # emails a day, from Cognito's address. Moves to SES when SES leaves the
  # sandbox.
  email_configuration {
    email_sending_account = "COGNITO_DEFAULT"
  }
  verification_message_template {
    default_email_option = "CONFIRM_WITH_CODE"
  }

  # Anyone may sign up, as anyone may register today.
  admin_create_user_config {
    allow_admin_create_user_only = false
  }

  # Deleting the pool would delete every account in it.
  deletion_protection = "ACTIVE"
}

# The app. A public client - it runs in a browser and cannot keep a
# secret - so the code exchange is protected by PKCE instead.
resource "aws_cognito_user_pool_client" "app" {
  name         = "porchlight-app"
  user_pool_id = aws_cognito_user_pool.users.id

  generate_secret                      = false
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  # aws.cognito.signin.user.admin lets the app manage the signed-in
  # person's own passkeys, authenticator app and password.
  allowed_oauth_scopes = ["openid", "email", "profile", "aws.cognito.signin.user.admin"]
  callback_urls        = local.auth_callback_urls
  logout_urls          = local.auth_logout_urls

  # "Google" is the identity provider set up in the console - by name, as
  # Cognito knows it - so its client secret never enters this state. It
  # has to exist before this list can name it.
  supported_identity_providers = ["COGNITO", "Google"]

  # USER_AUTH is what passkeys sign in with. No REFRESH_TOKEN_AUTH: refresh
  # token rotation, below, does not work with it - refreshing goes through
  # GetTokensFromRefreshToken instead (Amplify 6.14 and later).
  explicit_auth_flows = ["ALLOW_USER_AUTH", "ALLOW_USER_SRP_AUTH"]

  # An hour for the tokens the API checks; thirty days for the refresh
  # token, renewed with every use. "Sign out everywhere" ends all of it at
  # once (the API's signedOutAt), so a long session costs no control.
  access_token_validity  = 60
  id_token_validity      = 60
  refresh_token_validity = 30
  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }

  # Each refresh hands out a new refresh token and retires the one used,
  # so a stolen one is good once at most. Ten seconds of grace for a
  # refresh whose answer was lost on the way.
  refresh_token_rotation {
    feature                    = "ENABLED"
    retry_grace_period_seconds = 10
  }
  enable_token_revocation = true

  # "No such user" and "wrong password" look the same, so the sign-in page
  # cannot be used to find out who has an account.
  prevent_user_existence_errors = "ENABLED"
}

# Managed login's look, per app client. Cognito's default for now; our own
# logo and colours can come later without touching anything else.
resource "aws_cognito_managed_login_branding" "app" {
  user_pool_id                = aws_cognito_user_pool.users.id
  client_id                   = aws_cognito_user_pool_client.app.id
  use_cognito_provided_values = true
}

# ---------------------------------------------------------------------
# auth.<domain>: the sign-in pages' own address. Cognito serves them
# through a CloudFront distribution of its own, so the certificate is in
# us-east-1, like the app's.
# ---------------------------------------------------------------------

resource "aws_acm_certificate" "auth" {
  provider          = aws.us_east_1
  domain_name       = local.auth_host
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true
  }
}

resource "cloudflare_dns_record" "auth_cert_validation" {
  for_each = {
    for o in aws_acm_certificate.auth.domain_validation_options : o.domain_name => o
  }

  zone_id = var.cloudflare_zone_id
  name    = trimsuffix(each.value.resource_record_name, ".")
  type    = each.value.resource_record_type
  content = trimsuffix(each.value.resource_record_value, ".")
  ttl     = 300
  proxied = false
}

resource "aws_acm_certificate_validation" "auth" {
  provider                = aws.us_east_1
  certificate_arn         = aws_acm_certificate.auth.arn
  validation_record_fqdns = [for r in cloudflare_dns_record.auth_cert_validation : r.name]
}

# Version 2 is managed login; 1 would be the older hosted UI, which has no
# passkeys.
resource "aws_cognito_user_pool_domain" "auth" {
  domain                = local.auth_host
  user_pool_id          = aws_cognito_user_pool.users.id
  certificate_arn       = aws_acm_certificate_validation.auth.certificate_arn
  managed_login_version = 2
}

# auth.<domain> -> Cognito's distribution. DNS-only, like the app's record:
# Cognito terminates TLS itself, with the certificate above.
resource "cloudflare_dns_record" "auth" {
  zone_id = var.cloudflare_zone_id
  name    = local.auth_host
  type    = "CNAME"
  content = aws_cognito_user_pool_domain.auth.cloudfront_distribution
  ttl     = 300
  proxied = false
}
