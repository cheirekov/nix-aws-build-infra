variable "enable_shared_worker_staging" {
  description = "Enable S3 artifact staging when the shared-worker fixture is enabled."
  type        = bool
  default     = false
}

locals {
  shared_worker_staging = var.enable_shared_worker_fixture && var.enable_shared_worker_staging
}

resource "aws_s3_bucket" "shared_worker_staging" {
  count  = local.shared_worker_staging ? 1 : 0
  bucket = "${var.project_name}-stage-${data.aws_caller_identity.current.account_id}-${var.aws_region}"
}

resource "aws_s3_bucket_public_access_block" "shared_worker_staging" {
  count                   = local.shared_worker_staging ? 1 : 0
  bucket                  = aws_s3_bucket.shared_worker_staging[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "shared_worker_staging" {
  count  = local.shared_worker_staging ? 1 : 0
  bucket = aws_s3_bucket.shared_worker_staging[0].id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "shared_worker_staging" {
  count  = local.shared_worker_staging ? 1 : 0
  bucket = aws_s3_bucket.shared_worker_staging[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "shared_worker_staging" {
  count  = local.shared_worker_staging ? 1 : 0
  bucket = aws_s3_bucket.shared_worker_staging[0].id
  rule {
    id     = "expire-fixture-staging"
    status = "Enabled"
    filter {}
    expiration {
      days = 2
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_s3_bucket_policy" "shared_worker_staging" {
  count  = local.shared_worker_staging ? 1 : 0
  bucket = aws_s3_bucket.shared_worker_staging[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.shared_worker_staging[0].arn, "${aws_s3_bucket.shared_worker_staging[0].arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "RequireNewObject"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = [for prefix in ["attempts", "prepared", "closure-inputs"] : "${aws_s3_bucket.shared_worker_staging[0].arn}/${prefix}/*"]
        Condition = { StringNotEquals = { "s3:if-none-match" = "*" } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.shared_worker_staging]
}

resource "aws_iam_role_policy" "shared_worker_staging" {
  count = local.shared_worker_staging ? 1 : 0
  name  = "${var.project_name}-stage-grants"
  role  = aws_iam_role.shared_workers[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${aws_s3_bucket.shared_worker_staging[0].arn}/manifests/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.shared_worker_staging[0].arn}/attempts/*"
      },
      ], local.github_closure_enabled ? [{
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = [
          "${aws_s3_bucket.shared_worker_staging[0].arn}/closure-inputs/*",
          "${aws_s3_bucket.shared_worker_staging[0].arn}/attempts/*/closure.export",
          "${aws_s3_bucket.shared_worker_staging[0].arn}/attempts/*/closure.parts/*",
        ]
        }] : [], local.github_closure_enabled ? [{
        # Without this, S3 answers 403 for a missing upload and the worker slot stays held.
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.shared_worker_staging[0].arn
    }] : [])
  })
}

output "shared_worker_staging_bucket" {
  description = "Private bucket for trusted fixture manifests and per-attempt NARs."
  value       = one(aws_s3_bucket.shared_worker_staging[*].bucket)
}
