# What the receiver stores and the registry that decides what may be stored (docs/track-a/garmin-design.md,
# 2.2 and 2.7).

# Raw Garmin records, one object per push and user. Nothing is public, everything is encrypted, and an object
# is gone after raw_retention_days: it covers Garmin's 7-day resend window and loader reruns, no more.
resource "aws_s3_bucket" "raw" {
  bucket_prefix = "${var.name}-raw-"
}

resource "aws_s3_bucket_public_access_block" "raw" {
  bucket                  = aws_s3_bucket.raw.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id

  rule {
    id     = "expire-raw-garmin"
    status = "Enabled"

    filter {
      prefix = "raw/garmin/"
    }

    expiration {
      days = var.raw_retention_days
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_s3_bucket_policy" "raw" {
  bucket = aws_s3_bucket.raw.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.raw.arn, "${aws_s3_bucket.raw.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
  depends_on = [aws_s3_bucket_public_access_block.raw]
}

# The authorization registry. It is the record of who consented and when, so it keeps point-in-time recovery
# and refuses deletion. `ttl` expires enrolment codes and OAuth states.
resource "aws_dynamodb_table" "link" {
  name                        = "${var.name}-link"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "pk"
  range_key                   = "sk"
  deletion_protection_enabled = true

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }
}

# Values are put by the operator (README): the Garmin app's client id and secret as JSON, and a long random
# string that is the path of the push URL registered with Garmin. Terraform never sees them.
resource "aws_secretsmanager_secret" "client" {
  name                    = "${var.name}/client"
  description             = "Garmin app client: {\"client_id\": ..., \"client_secret\": ...}"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret" "push_token" {
  name                    = "${var.name}/push-token"
  description             = "Path token of the push URL registered with Garmin"
  recovery_window_in_days = 7
}
