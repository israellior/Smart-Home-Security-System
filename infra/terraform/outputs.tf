# Everything GitHub Actions needs, and the one address Atlas must allow.
# None of these are secrets - they go in the `production` environment's
# *variables*, not its secrets. See infra/README.md.

output "public_ip" {
  description = "Add this to the production Atlas project's IP access list."
  value       = aws_eip.api.public_ip
}

output "api_url" {
  value = "https://${local.api_host}"
}

output "github_variables" {
  description = "Set each of these as a variable on the repo's `production` environment."
  value = {
    AWS_REGION      = var.region
    AWS_DEPLOY_ROLE = aws_iam_role.deploy.arn
    ECR_REPOSITORY  = aws_ecr_repository.api.repository_url
    RELEASE_BUCKET  = aws_s3_bucket.releases.bucket
    INSTANCE_ID     = aws_instance.api.id
    API_URL         = "https://${local.api_host}"
    # The web app (deploy-web.yml). WEB_URL is where the deploy checks the
    # result - the real domain, so the check covers DNS and the certificate
    # as well as the files.
    WEB_BUCKET          = aws_s3_bucket.web.bucket
    WEB_DISTRIBUTION_ID = aws_cloudfront_distribution.web.id
    WEB_URL             = "https://${var.domain}"
    # The app's sign-in (cognito.tf), built into the web app.
    COGNITO_USER_POOL_ID = aws_cognito_user_pool.users.id
    COGNITO_CLIENT_ID    = aws_cognito_user_pool_client.app.id
    COGNITO_DOMAIN       = local.auth_host
  }
}

output "web_cloudfront_domain" {
  description = "The distribution's own address - for testing the app before porchl.stream points at it."
  value       = aws_cloudfront_distribution.web.domain_name
}
