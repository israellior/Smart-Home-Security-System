# ---------------------------------------------------------------------
# The web app - the React build - on an S3 bucket behind CloudFront
# (Cloudflare Workers until the move to AWS).
#
# The bucket stays private: only CloudFront reads it, through Origin
# Access Control. So it is deliberately not an S3 "static website",
# which would need a public bucket and serves plain HTTP.
#
# Created in the console and imported.
# ---------------------------------------------------------------------

resource "aws_s3_bucket" "web" {
  bucket = "porchlight-web-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "web" {
  bucket                  = aws_s3_bucket.web.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# What the bucket does not have, on purpose:
#   versioning  rolling back is re-running the deploy for an older commit,
#               and each build replaces the last one whole
#   CORS        the browser asks CloudFront, on the app's own origin, and
#               never the bucket
#   lifecycle   the deploy deletes the files a new build no longer has
#   a policy    of its own - see aws_s3_bucket_policy.web, below CloudFront

# ---------------------------------------------------------------------
# CloudFront: the CDN in front of the bucket.
# ---------------------------------------------------------------------

# CloudFront's identity towards the bucket: it signs every request it
# makes to S3, and the bucket policy admits exactly that signer.
resource "aws_cloudfront_origin_access_control" "web" {
  name                              = "porchlight-web"
  description                       = "CloudFront reading the web app bucket"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# The app uses BrowserRouter, so /devices/abc exists only inside the app -
# there is no such file. A path whose last part has no dot is an app
# route and gets index.html; anything with a dot (/assets/index-1a2b.js,
# /sw.js, /mediapipe/...) is a real file and is served as it is. No app
# route has a dot: device ids are hex, and the password reset token
# travels after a #, which never reaches the server.
#
# A function rather than a custom error response (403 -> /index.html):
# that would also answer a missing script with a page of HTML, and hide
# a broken deploy behind a blank screen.
resource "aws_cloudfront_function" "spa" {
  name    = "porchlight-spa"
  runtime = "cloudfront-js-2.0"
  comment = "App routes (no dot in the last path part) get index.html"
  publish = true
  code    = <<-EOT
    function handler(event) {
      var request = event.request;
      var last = request.uri.split('/').pop();
      if (last.indexOf('.') === -1) {
        request.uri = '/index.html';
      }
      return request;
    }
  EOT
}

locals {
  # The content security policy lists every origin the app talks to, and
  # nothing else:
  #   api.<domain>              the API (https) and the signaling socket (wss)
  #   *.livekit.cloud           live video - LiveKit signaling and region lookup
  #   *.kinesisvideo.<region>   live video - KVS signaling, the socket a viewer
  #                             opens with the URL the API signed for it
  #   the storage bucket        clip playback (<video src>) and recording
  #                             upload (PUT) - the exact bucket, whose name is
  #                             in every presigned URL the app is given anyway
  #   fonts.googleapis.com / fonts.gstatic.com   the typefaces in index.html
  #   blob:                     a finished recording, played and downloaded locally
  # A new origin the app needs has to be added here, or the browser blocks
  # it - look for "Content-Security-Policy" in the console.
  #
  # The point of it: the login token lives in localStorage, so any script
  # running on this origin could read it. script-src 'self' means only the
  # bundle we built can run. 'wasm-unsafe-eval' lets it compile the
  # WebAssembly the face scan runs on; it does not allow eval().
  storage_origin = "https://${aws_s3_bucket.storage.bucket_regional_domain_name}"
  web_csp = join("; ", [
    "default-src 'self'",
    "script-src 'self' 'wasm-unsafe-eval'",
    "style-src 'self' https://fonts.googleapis.com",
    "font-src https://fonts.gstatic.com",
    "img-src 'self' data: blob:",
    "media-src 'self' blob: ${local.storage_origin}",
    # Cognito: its token endpoint on auth.<domain> (the sign-in's code, and
    # refreshing), and its API, for managing your own passkeys,
    # authenticator app and password. Signing in itself is a navigation,
    # which connect-src does not govern.
    "connect-src 'self' https://${local.api_host} wss://${local.api_host} https://*.livekit.cloud wss://*.livekit.cloud wss://*.kinesisvideo.${var.region}.amazonaws.com ${local.storage_origin} https://${local.auth_host} https://cognito-idp.${var.region}.amazonaws.com",
    "worker-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "upgrade-insecure-requests",
  ])
}

# The headers every response carries - what a _headers file in public/
# did on Cloudflare Workers. override = true: these win over anything
# the bucket sends.
resource "aws_cloudfront_response_headers_policy" "web" {
  name    = "porchlight-web"
  comment = "Security headers for the web app"

  security_headers_config {
    content_security_policy {
      content_security_policy = local.web_csp
      override                = true
    }
    strict_transport_security {
      access_control_max_age_sec = 31536000
      override                   = true
    }
    content_type_options {
      override = true
    }
    frame_options {
      frame_option = "DENY"
      override     = true
    }
    referrer_policy {
      referrer_policy = "strict-origin-when-cross-origin"
      override        = true
    }
  }

  # The camera for the face scan and the microphone for talking through
  # the doorbell, both on this origin only; nothing else.
  custom_headers_config {
    items {
      header   = "Permissions-Policy"
      value    = "camera=(self), microphone=(self), geolocation=(), payment=(), usb=()"
      override = true
    }
  }
}

# AWS's own policy for static files: honours the Cache-Control each object
# is uploaded with (index.html and sw.js: no-cache; hashed assets: a year),
# compresses with gzip and brotli, and forwards no cookies or query strings.
data "aws_cloudfront_cache_policy" "optimized" {
  name = "Managed-CachingOptimized"
}

resource "aws_cloudfront_distribution" "web" {
  enabled             = true
  comment             = "Porchlight web app"
  aliases             = [var.domain]
  default_root_object = "index.html"
  http_version        = "http2and3"
  is_ipv6_enabled     = true

  # North America, Europe and Israel - the cheapest class, and it already
  # has edges near every user this app has. The free tier covers 1 TB a
  # month in any class.
  price_class = "PriceClass_100"

  origin {
    origin_id                = "web-bucket"
    domain_name              = aws_s3_bucket.web.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.web.id
  }

  default_cache_behavior {
    target_origin_id           = "web-bucket"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = data.aws_cloudfront_cache_policy.optimized.id
    response_headers_policy_id = aws_cloudfront_response_headers_policy.web.id

    function_association {
      event_type   = "viewer-request"
      function_arn = aws_cloudfront_function.spa.arn
    }
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    # The validation resource's ARN, not the certificate's: CloudFront is
    # only created once ACM has actually issued it.
    acm_certificate_arn      = aws_acm_certificate_validation.web.certificate_arn
    ssl_support_method       = "sni-only"
    minimum_protocol_version = "TLSv1.2_2021"
  }
}

# The app's domain -> CloudFront. A CNAME at the zone apex, which DNS does
# not otherwise allow: Cloudflare answers it with CloudFront's addresses
# ("CNAME flattening"), DNS-only, so it never proxies the app. It was a
# record the Workers custom domain owned; that domain was detached in the
# Cloudflare dashboard just before this was applied.
resource "cloudflare_dns_record" "web" {
  zone_id = var.cloudflare_zone_id
  name    = var.domain
  type    = "CNAME"
  content = aws_cloudfront_distribution.web.domain_name
  ttl     = 300
  proxied = false
}

# Only this distribution may read the bucket, and only to GET objects.
# Not a public policy - a service principal pinned to one source ARN - so
# it passes the bucket's Block Public Access.
resource "aws_s3_bucket_policy" "web" {
  bucket = aws_s3_bucket.web.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "CloudFrontReadsTheApp"
      Effect    = "Allow"
      Principal = { Service = "cloudfront.amazonaws.com" }
      Action    = "s3:GetObject"
      Resource  = "${aws_s3_bucket.web.arn}/*"
      Condition = { StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.web.arn } }
    }]
  })

  # Block Public Access must be in place first, so this is never judged
  # against a bucket that could still be made public.
  depends_on = [aws_s3_bucket_public_access_block.web]
}

# ---------------------------------------------------------------------
# The TLS certificate for the app's domain, in us-east-1 - the only
# region CloudFront reads certificates from. Requested in the console and
# imported. ACM renews it on its own for as long as the validation record
# below stays in DNS.
# ---------------------------------------------------------------------

resource "aws_acm_certificate" "web" {
  provider          = aws.us_east_1
  domain_name       = var.domain
  validation_method = "DNS"

  # A replacement certificate is issued before the old one goes, so
  # CloudFront is never left holding none.
  lifecycle {
    create_before_destroy = true
  }
}

# The proof of ownership ACM asked for, read from the certificate itself
# rather than copied by hand: a replaced certificate brings its own record
# with it. DNS-only - Cloudflare has to answer with this record, not
# proxy it.
resource "cloudflare_dns_record" "web_cert_validation" {
  for_each = {
    for o in aws_acm_certificate.web.domain_validation_options : o.domain_name => o
  }

  zone_id = var.cloudflare_zone_id
  name    = trimsuffix(each.value.resource_record_name, ".")
  type    = each.value.resource_record_type
  content = trimsuffix(each.value.resource_record_value, ".")
  ttl     = 300
  proxied = false
}

# Waits until ACM has seen the record and issued the certificate, so the
# CloudFront distribution is never handed one that is still pending.
resource "aws_acm_certificate_validation" "web" {
  provider                = aws.us_east_1
  certificate_arn         = aws_acm_certificate.web.arn
  validation_record_fqdns = [for r in cloudflare_dns_record.web_cert_validation : r.name]
}
