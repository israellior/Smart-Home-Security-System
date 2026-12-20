# ---------------------------------------------------------------------
# Sign-in for the contract tests (porchlight-server/contract-tests).
#
# Every user route needs a Cognito access token, and prod's pool hands
# them out only through its sign-in pages, in a browser. Rather than
# loosen prod's pool, the tests get a pool of their own with the one flow
# they need: the admin password flow. A test creates a user with a random
# password through the admin API, signs in as them, and deletes them
# afterwards. The pool is normally empty, and no password is kept
# anywhere.
#
# Every call that makes a user or a token needs AWS credentials (`aws
# login` on a laptop), so nobody without them can sign up or sign in.
#
# Free: inside Cognito's 10,000 monthly active users per account. Each
# user a run creates counts once that month, so the tests make a few
# users per class rather than one per test.
# ---------------------------------------------------------------------

resource "aws_cognito_user_pool" "contract_tests" {
  name = "porchlight-contract-tests"

  # The admin flow is all this pool needs, and Lite has it. Lite also costs
  # the least per user if the free tier is ever passed.
  user_pool_tier = "LITE"

  # The same shape as prod's pool where the API can tell the difference:
  # email is the username, and the API reads email, email_verified and name.
  username_attributes = ["email"]
  username_configuration {
    case_sensitive = false
  }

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

  # Prod's rule. The tests' passwords are long and random anyway.
  password_policy {
    minimum_length                   = 8
    require_lowercase                = false
    require_uppercase                = false
    require_numbers                  = false
    require_symbols                  = false
    temporary_password_validity_days = 1
  }

  mfa_configuration = "OFF"

  # Users come only from the admin API, created with a verified email and
  # no invitation, so this pool never sends an email.
  admin_create_user_config {
    allow_admin_create_user_only = true
  }
  account_recovery_setting {
    recovery_mechanism {
      name     = "admin_only"
      priority = 1
    }
  }

  # It holds nothing worth keeping.
  deletion_protection = "INACTIVE"

  tags = {
    Environment = "test"
  }
}

# The client the bench's server checks tokens against. No secret, like
# prod's app client, so the API checks these tokens exactly as it checks
# real ones.
resource "aws_cognito_user_pool_client" "contract_tests" {
  name         = "porchlight-contract-tests"
  user_pool_id = aws_cognito_user_pool.contract_tests.id

  generate_secret = false

  # AdminInitiateAuth with a password, and nothing a browser could use.
  # The tests never refresh (a token outlasts a run), but refresh stays on,
  # as it is on any client without token rotation.
  explicit_auth_flows = ["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"]

  access_token_validity  = 60
  id_token_validity      = 60
  refresh_token_validity = 1
  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }

  enable_token_revocation       = true
  prevent_user_existence_errors = "ENABLED"
}

# What the bench's server and the tests are configured with. Neither is a
# secret: they name the pool, and using it still takes AWS credentials.
output "contract_tests" {
  description = "Cognito settings for the contract-test bench."
  value = {
    COGNITO_USER_POOL_ID = aws_cognito_user_pool.contract_tests.id
    COGNITO_CLIENT_ID    = aws_cognito_user_pool_client.contract_tests.id
  }
}
