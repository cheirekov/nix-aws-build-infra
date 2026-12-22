variable "shared_worker_publisher_image" {
  description = "Optional digest-pinned x86_64 Lambda image in this region's private ECR registry."
  type        = string
  default     = null
  nullable    = true
  validation {
    condition = var.shared_worker_publisher_image == null || can(regex(
      "^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com(\\.cn)?/[a-z0-9][a-z0-9._/-]*@sha256:[a-f0-9]{64}$",
      var.shared_worker_publisher_image
    ))
    error_message = "Use an ECR repository URI pinned by a SHA-256 image digest."
  }
}

variable "shared_worker_publisher_memory_mib" {
  description = "Memory limit for publishing shared-worker closures."
  type        = number
  default     = 4096
  validation {
    condition     = var.shared_worker_publisher_memory_mib >= 4096 && var.shared_worker_publisher_memory_mib <= 10240 && var.shared_worker_publisher_memory_mib == floor(var.shared_worker_publisher_memory_mib)
    error_message = "Closure publisher RAM must be a whole number between 4096 and 10240 MiB."
  }
}

locals {
  shared_worker_publish = local.shared_worker_staging && var.shared_worker_publisher_image != null
}

resource "aws_cloudwatch_log_group" "shared_worker_publisher" {
  count             = local.shared_worker_publish ? 1 : 0
  name              = "/aws/lambda/${var.project_name}-publisher"
  retention_in_days = 14
}

resource "aws_iam_role" "shared_worker_publisher" {
  count = local.shared_worker_publish ? 1 : 0
  name  = "${var.project_name}-publisher"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "shared_worker_publisher" {
  count = local.shared_worker_publish ? 1 : 0
  name  = "${var.project_name}-publisher"
  role  = aws_iam_role.shared_worker_publisher[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = concat([
          "${aws_s3_bucket.shared_worker_staging[0].arn}/manifests/*",
          "${aws_s3_bucket.shared_worker_staging[0].arn}/attempts/*",
        ], local.github_closure_enabled ? ["${aws_s3_bucket.shared_worker_staging[0].arn}/closure-inputs/*.json"] : [])
      },
      {
        Effect = "Allow"
        Action = ["s3:PutObject"]
        Resource = [
          "${aws_s3_bucket.cache.arn}/nix-cache-info",
          "${aws_s3_bucket.cache.arn}/nar/*",
          "${aws_s3_bucket.cache.arn}/????????????????????????????????.narinfo",
        ]
        Condition = { StringEquals = { "s3:if-none-match" = "*" } }
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.cache.arn
        Condition = {
          StringLike            = { "s3:prefix" = "????????????????????????????????.narinfo" }
          NumericLessThanEquals = { "s3:max-keys" = 1 }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = aws_secretsmanager_secret.cache_local_signing_key.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.shared_worker_publisher[0].arn}:log-stream:*"
      },
    ]
  })
}

resource "aws_lambda_function" "shared_worker_publisher" {
  count         = local.shared_worker_publish ? 1 : 0
  function_name = "${var.project_name}-publisher"
  package_type  = "Image"
  image_uri     = var.shared_worker_publisher_image
  architectures = ["x86_64"]
  role          = aws_iam_role.shared_worker_publisher[0].arn
  memory_size   = local.github_closure_enabled ? var.shared_worker_publisher_memory_mib : 1024
  timeout       = local.github_closure_enabled ? 900 : 120

  dynamic "ephemeral_storage" {
    for_each = local.github_closure_enabled ? [1] : []
    content {
      size = 10240
    }
  }

  environment {
    variables = {
      STAGING_BUCKET       = aws_s3_bucket.shared_worker_staging[0].bucket
      PROJECT_CACHE_BUCKET = aws_s3_bucket.cache.bucket
      PROJECT_CACHE_URL    = "https://${aws_cloudfront_distribution.cache.domain_name}"
      PROJECT_CACHE_KEYS   = join(" ", [var.cache_public_key, var.local_cache_public_key])
      PUBLISHER_PUBLIC_KEY = var.local_cache_public_key
      PUBLISHER_SECRET_ARN = aws_secretsmanager_secret.cache_local_signing_key.arn
    }
  }

  lifecycle {
    precondition {
      condition     = var.local_cache_public_key != ""
      error_message = "The shared-worker publisher requires the existing isolated local signing key's public half."
    }
    precondition {
      condition     = strcontains(var.shared_worker_publisher_image, ".dkr.ecr.${var.aws_region}.amazonaws.com")
      error_message = "AWS Lambda requires the publisher image in the deployment region."
    }
  }
  depends_on = [aws_iam_role_policy.shared_worker_publisher]
}

locals {
  shared_published_next = local.github_jobs_enabled ? "SharedPublishedChoice" : "SharedPublished"
  shared_closure_cache_states = { for name, state in {
    SharedResumeCandidate = {
      Type     = "Task"
      Resource = one(aws_lambda_function.shared_workers[*].arn)
      Parameters = {
        action                    = "resume_publication"
        "execution_id.$"          = "$$.Execution.Id"
        "original_execution_id.$" = "$.original_execution_id"
      }
      ResultPath = "$.shared_candidate"
      Retry      = local.shared_worker_retry
      Next       = "SharedResumeChoice"
    }
    SharedResumeChoice = {
      Type = "Choice"
      Choices = [{
        Variable = "$.shared_candidate.state", StringEquals = "published", Next = "SharedResumeProbe"
      }]
      Default = "SharedResumePublish"
    }
    SharedResumeProbe = {
      Type     = "Task"
      Resource = one(aws_lambda_function.shared_worker_publisher[*].arn)
      Parameters = {
        action         = "probe_closure_cache"
        "store_path.$" = "$.shared_candidate.store_path"
      }
      ResultPath = "$.shared_worker"
      Retry = concat(local.job_task_retry, [{
        ErrorEquals = ["CacheUnavailable"], IntervalSeconds = 5, MaxAttempts = 1
      }])
      Next = "SharedResumeProbeChoice"
    }
    SharedResumeProbeChoice = {
      Type = "Choice"
      Choices = [{
        And = [
          { Variable = "$.shared_worker.state", StringEquals = "published" },
          { Variable = "$.shared_worker.store_path", StringEqualsPath = "$.shared_candidate.store_path" },
        ]
        Next = "SharedPublished"
      }]
      Default = "SharedCacheUnknown"
    }
    SharedResumePublish = {
      Type       = "Task"
      Resource   = one(aws_lambda_function.shared_worker_publisher[*].arn)
      InputPath  = "$.shared_candidate"
      ResultPath = "$.shared_receipt"
      Retry = [{
        ErrorEquals = ["CacheUnavailable", "Lambda.ServiceException", "Lambda.TooManyRequestsException",
        "Lambda.SdkClientException", "Lambda.Unknown", "Sandbox.Timedout", "States.Timeout", "ClientError"]
        IntervalSeconds = 15
        MaxAttempts     = 1
      }]
      Next = "SharedResumeRecord"
    }
    SharedResumeRecord = {
      Type     = "Task"
      Resource = one(aws_lambda_function.shared_workers[*].arn)
      Parameters = {
        action           = "mark_published"
        "execution_id.$" = "$.original_execution_id"
        "receipt.$"      = "$.shared_receipt"
      }
      ResultPath = "$.shared_worker"
      Retry      = local.shared_worker_retry
      Next       = "SharedPublished"
    }
    SharedProbeClosureCache = {
      Type     = "Task"
      Resource = one(aws_lambda_function.shared_worker_publisher[*].arn)
      Parameters = {
        action         = "probe_closure_cache"
        "store_path.$" = "$.worker_plan.store_path"
      }
      ResultPath = "$.shared_worker"
      Retry = concat(local.job_task_retry, [{
        ErrorEquals = ["CacheUnavailable"], IntervalSeconds = 5, MaxAttempts = 1
      }])
      Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.shared_cache_error", Next = "SharedCacheUnknown" }]
      Next  = "SharedClosureCacheChoice"
    }
    SharedClosureCacheChoice = {
      Type = "Choice"
      Choices = [{
        And = [
          { Variable = "$.shared_worker.state", StringEquals = "published" },
          { Variable = "$.shared_worker.store_path", IsPresent = true },
          { Variable = "$.shared_worker.store_path", StringEqualsPath = "$.worker_plan.store_path" },
        ]
        Next = "SharedPublishedChoice"
        }, {
        Variable = "$.shared_worker.state", StringEquals = "miss", Next = "SharedEnqueue"
      }]
      Default = "SharedCacheUnknown"
    }
    SharedCacheUnknown = {
      Type       = "Pass"
      Result     = { state = "cache_failed", detail = { outcome = { reason = "cache_unknown" } } }
      ResultPath = "$.shared_worker"
      Next       = local.shared_failure_next
    }
  } : name => state if local.github_closure_enabled }
  shared_publication_states = { for name, state in {
    SharedCandidate = {
      Type     = "Task"
      Resource = one(aws_lambda_function.shared_workers[*].arn)
      Parameters = {
        action           = "publication_candidate"
        "execution_id.$" = "$$.Execution.Id"
      }
      ResultPath = "$.shared_candidate"
      Retry      = local.shared_worker_retry
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.shared_worker_error", Next = "SharedInfrastructureFailed" }]
      Next       = "SharedPublicationWindow"
    }
    SharedPublicationWindow = {
      Type = "Choice"
      Choices = [
        {
          Variable  = "$.shared_candidate.publication_window_open"
          IsPresent = false
          Next      = "SharedPublish"
        },
        {
          Variable      = "$.shared_candidate.publication_window_open"
          BooleanEquals = true
          Next          = "SharedAdaptivePublish"
        },
      ]
      Default = "SharedDeliveryWindowExpired"
    }
    SharedAdaptivePublish = {
      Type       = "Task"
      Resource   = one(aws_lambda_function.shared_worker_publisher[*].arn)
      InputPath  = "$.shared_candidate"
      ResultPath = "$.shared_receipt"
      Catch = [
        {
          ErrorEquals = ["CacheUnavailable", "Lambda.ServiceException", "Lambda.TooManyRequestsException",
          "Lambda.SdkClientException", "Lambda.Unknown", "Sandbox.Timedout", "States.Timeout", "ClientError"]
          ResultPath = "$.shared_publish_error"
          Next       = "SharedAdaptiveRetryChoice"
        },
        { ErrorEquals = ["States.ALL"], ResultPath = "$.shared_publish_error", Next = "SharedPublishFailed" },
      ]
      Next = "SharedRecordPublication"
    }
    SharedAdaptiveRetryChoice = {
      Type = "Choice"
      Choices = [{
        Variable  = "$.shared_publication_retry"
        IsPresent = false
        Next      = "SharedAdaptiveRememberRetry"
      }]
      Default = "SharedPublishFailed"
    }
    SharedAdaptiveRememberRetry = {
      Type       = "Pass"
      Result     = true
      ResultPath = "$.shared_publication_retry"
      Next       = "SharedAdaptiveWaitRetry"
    }
    SharedAdaptiveWaitRetry = {
      Type    = "Wait"
      Seconds = 15
      Next    = "SharedCandidate"
    }
    SharedDeliveryWindowExpired = {
      Type = "Pass"
      Result = {
        state  = "cache_failed"
        detail = { outcome = { reason = "delivery_deadline" } }
      }
      ResultPath = "$.shared_worker"
      Next       = local.shared_failure_next
    }
    SharedPublish = {
      Type       = "Task"
      Resource   = one(aws_lambda_function.shared_worker_publisher[*].arn)
      InputPath  = "$.shared_candidate"
      ResultPath = "$.shared_receipt"
      Retry = concat(local.job_task_retry, [{
        ErrorEquals     = ["CacheUnavailable"]
        IntervalSeconds = 5
        MaxAttempts     = 2
        BackoffRate     = 2
      }])
      Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.shared_publish_error", Next = "SharedPublishFailed" }]
      Next  = "SharedRecordPublication"
    }
    SharedRecordPublication = {
      Type     = "Task"
      Resource = one(aws_lambda_function.shared_workers[*].arn)
      Parameters = {
        action           = "mark_published"
        "execution_id.$" = "$$.Execution.Id"
        "receipt.$"      = "$.shared_receipt"
      }
      ResultPath = "$.shared_worker"
      Retry      = local.shared_worker_retry
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.shared_worker_error", Next = "SharedInfrastructureFailed" }]
      Next       = local.shared_published_next
    }
    SharedPublishFailed = {
      Type       = "Pass"
      Result     = { state = "cache_failed" }
      ResultPath = "$.shared_worker"
      Next       = local.shared_failure_next
    }
    SharedPublishedChoice = {
      Type    = "Choice"
      Choices = [{ Variable = "$.github", IsPresent = true, Next = "SharedReportPublished" }]
      Default = "SharedPublished"
    }
    SharedReportPublished = {
      Type     = "Task"
      Resource = one(aws_lambda_function.github_report[*].arn)
      Parameters = {
        "github.$"           = "$.github"
        "system.$"           = "$.system"
        "profile.$"          = "$.profile"
        "workload.$"         = "$.workload"
        "result_path.$"      = "$.shared_worker.store_path"
        "shared_attempt.$"   = "$.shared_worker.attempt"
        state                = "completed"
        deduplicated         = false
        cache_verified       = true
        "execution_policy.$" = "$.execution_policy"
        github_authorization = {
          "execution_arn.$" = "$$.Execution.Id"
        }
      }
      ResultPath = null
      Retry      = local.github_report_retry
      Next       = "SharedPublished"
    }
    SharedPublished = {
      Type       = "Succeed"
      OutputPath = "$.shared_worker"
    }
    } : name => state if local.shared_worker_publish &&
  (!contains(["SharedPublishedChoice", "SharedReportPublished"], name) || local.github_jobs_enabled) }
}
