# ---------------------------------------------------------------------
# Object storage: clips, face photos and OTA bundles (Cloudflare R2 until
# the move to AWS). The bucket was created in the console and imported;
# the name is fixed here so the signer's policy (iam.tf) and the server's
# task definitions (server.tf, worker.tf) agree on it.
# ---------------------------------------------------------------------

locals {
  storage_bucket = "porchlight-storage-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket" "storage" {
  bucket = local.storage_bucket
}

# Private. Every read and write goes through a presigned URL, which works
# on a private bucket - that is the point of them.
resource "aws_s3_bucket_public_access_block" "storage" {
  bucket                  = aws_s3_bucket.storage.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# No versioning, unlike the backups: when the API deletes a clip or a face
# photo it has to be really gone - for privacy, and for the bill.

# Browsers upload recordings from the live view straight to the bucket,
# and a cross-origin PUT is refused without this. The doorbell's uploader
# is not a browser and needs no rule; playback is a <video src>, which is
# not a CORS request.
resource "aws_s3_bucket_cors_configuration" "storage" {
  bucket = aws_s3_bucket.storage.id

  cors_rule {
    allowed_origins = [local.app_origin]
    allowed_methods = ["PUT"]
    allowed_headers = ["content-type"]
    max_age_seconds = 3600
  }
}

# Uploads land under pending/ and move to clips/ when confirmed, so one
# that is never confirmed is an orphan. This collects them with no
# sweeper of ours.
resource "aws_s3_bucket_lifecycle_configuration" "storage" {
  bucket = aws_s3_bucket.storage.id

  rule {
    id     = "expire-pending-uploads"
    status = "Enabled"

    filter {
      prefix = "pending/"
    }

    expiration {
      days = 1
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# ---------------------------------------------------------------------
# Database backups: where the server put its final mongodumps of Atlas
# (atlas/porchlight-final-*.tgz) on 2026-12-05, right before the move to
# DocumentDB. DocumentDB's own snapshots (7 days, database.tf) took over
# from there. The lifecycle below retires the dumps after 30 days and
# deletes them 30 days later (by about 2027-02-03); then this bucket can go.
# ---------------------------------------------------------------------

resource "aws_s3_bucket" "db_backups" {
  bucket = "porchlight-db-backups-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "db_backups" {
  bucket                  = aws_s3_bucket.db_backups.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# The server may only write here (iam.tf), but writing to a name that
# already exists replaces it - so write-only alone would still let a
# compromised server overwrite every backup with garbage. With versioning
# the original stays underneath as an older version, and the server has
# no permission to delete versions.
resource "aws_s3_bucket_versioning" "db_backups" {
  bucket = aws_s3_bucket.db_backups.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "db_backups" {
  bucket = aws_s3_bucket.db_backups.id

  # Lifecycle rules on a versioned bucket must be applied after
  # versioning is on.
  depends_on = [aws_s3_bucket_versioning.db_backups]

  rule {
    id     = "expire-old-backups"
    status = "Enabled"
    filter {}

    # A backup is kept for 30 days...
    expiration {
      days = 30
    }
    # ...and an overwritten or expired one for 30 more, which is the
    # window to notice an overwrite and recover the original.
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
    # An upload that died halfway leaves invisible parts that are still
    # billed; clear them after a day.
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# ---------------------------------------------------------------------
# Logs. The containers write here through Docker's awslogs driver, so a
# replaced instance does not take its history with it.
# ---------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "app" {
  name              = local.log_group
  retention_in_days = 30
}
