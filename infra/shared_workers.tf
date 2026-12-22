variable "enable_shared_worker_fixture" {
  description = "Enable the shared-worker fixture and its authenticated HTTPS transport."
  type        = bool
  default     = false
}

resource "aws_dynamodb_table" "shared_workers" {
  count        = var.enable_shared_worker_fixture ? 1 : 0
  name         = "${var.project_name}-shared-workers"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"

  attribute {
    name = "id"
    type = "S"
  }
  attribute {
    name = "queue_scope"
    type = "S"
  }
  attribute {
    name = "queue_order"
    type = "S"
  }

  global_secondary_index {
    name            = "pending"
    hash_key        = "queue_scope"
    range_key       = "queue_order"
    projection_type = "KEYS_ONLY"
  }
}

data "archive_file" "shared_workers" {
  count       = var.enable_shared_worker_fixture ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/lambda/shared_workers.py"
  output_path = "${path.module}/.shared-workers.zip"
}

resource "aws_iam_role" "shared_workers" {
  count = var.enable_shared_worker_fixture ? 1 : 0
  name  = "${var.project_name}-shared-workers"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_cloudwatch_log_group" "shared_workers" {
  count             = var.enable_shared_worker_fixture ? 1 : 0
  name              = "/aws/lambda/${var.project_name}-shared-workers"
  retention_in_days = 14
}

resource "aws_iam_role_policy" "shared_workers" {
  count = var.enable_shared_worker_fixture ? 1 : 0
  name  = "${var.project_name}-shared-workers"
  role  = aws_iam_role.shared_workers[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]
        Resource = aws_dynamodb_table.shared_workers[0].arn
      },
      {
        Effect   = "Allow"
        Action   = ["dynamodb:Query"]
        Resource = "${aws_dynamodb_table.shared_workers[0].arn}/index/pending"
      },
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/jobs/*/cancel"
      },
      {
        Effect = "Allow"
        Action = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [
          "${aws_cloudwatch_log_group.shared_workers[0].arn}:log-stream:*",
          "${aws_cloudwatch_log_group.shared_worker_api[0].arn}:log-stream:*",
        ]
      },
    ]
  })
}

resource "aws_lambda_function" "shared_workers" {
  count            = var.enable_shared_worker_fixture ? 1 : 0
  function_name    = "${var.project_name}-shared-workers"
  runtime          = "python3.13"
  handler          = "shared_workers.lambda_handler"
  role             = aws_iam_role.shared_workers[0].arn
  filename         = data.archive_file.shared_workers[0].output_path
  source_code_hash = data.archive_file.shared_workers[0].output_base64sha256
  timeout          = 15
  environment {
    variables = {
      QUEUE_TABLE   = aws_dynamodb_table.shared_workers[0].name
      CANCEL_PREFIX = "/${var.project_name}/jobs"
    }
  }
  depends_on = [aws_iam_role_policy.shared_workers]
}

locals {
  shared_failure_next = local.github_jobs_enabled ? "SharedFailureChoice" : "SharedFailChoice"
  shared_worker_retry = concat(local.job_task_retry, [{
    ErrorEquals     = ["QueueConflict"]
    IntervalSeconds = 1
    MaxAttempts     = 3
    BackoffRate     = 2
  }])
  shared_worker_states = { for name, state in {
    SharedEnqueue = {
      Type     = "Task"
      Resource = one(aws_lambda_function.shared_workers[*].arn)
      Parameters = {
        action           = "enqueue"
        "execution_id.$" = "$$.Execution.Id"
        "start.$"        = "$$.Execution.StartTime"
        "job.$"          = "$"
      }
      ResultPath = "$.shared_worker"
      Retry      = local.shared_worker_retry
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.shared_worker_error", Next = "SharedInfrastructureFailed" }]
      Next       = "SharedStatusChoice"
    }
    SharedWait = {
      Type    = "Wait"
      Seconds = 20
      Next    = "SharedStatus"
    }
    SharedWaitChoice = {
      Type = "Choice"
      Choices = [{
        Variable = "$.ttl_seconds", NumericGreaterThan = 1800, Next = "SharedLongWait"
      }]
      Default = "SharedWait"
    }
    SharedLongWait = {
      Type    = "Wait"
      Seconds = 90
      Next    = "SharedStatus"
    }
    SharedStatus = {
      Type     = "Task"
      Resource = one(aws_lambda_function.shared_workers[*].arn)
      Parameters = {
        action           = "status"
        "execution_id.$" = "$$.Execution.Id"
      }
      ResultPath = "$.shared_worker"
      Retry      = local.shared_worker_retry
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.shared_worker_error", Next = "SharedInfrastructureFailed" }]
      Next       = "SharedStatusChoice"
    }
    SharedStatusChoice = {
      Type = "Choice"
      Choices = concat([
        { Variable = "$.shared_worker.state", StringEquals = "staged", Next = local.shared_worker_publish ? "SharedCandidate" : "SharedStaged" },
        { Variable = "$.shared_worker.state", StringEquals = "cleanup_pending", Next = local.shared_failure_next },
        { Variable = "$.shared_worker.state", StringEquals = "expired", Next = local.shared_failure_next },
        { Variable = "$.shared_worker.state", StringEquals = "failed", Next = local.shared_failure_next },
        { Variable = "$.shared_worker.state", StringEquals = "cancelled", Next = local.shared_failure_next },
        { Variable = "$.shared_worker.state", StringEquals = "queued", Next = "SharedWaitChoice" },
        { Variable = "$.shared_worker.state", StringEquals = "assigned", Next = "SharedWaitChoice" },
        ], local.shared_worker_publish ? [
        { Variable = "$.shared_worker.state", StringEquals = "published", Next = local.shared_published_next },
      ] : [])
      Default = "SharedUnexpectedStatus"
    }
    SharedStaged = {
      Type       = "Succeed"
      OutputPath = "$.shared_worker"
      Comment    = "Fixture staged for future validation. No cache publication."
    }
    SharedFailureChoice = {
      Type = "Choice"
      Choices = [
        { Variable = "$.github", IsPresent = true, Next = "SharedReportFailure" }
      ]
      Default = "SharedFailChoice"
    }
    SharedReportFailure = {
      Type     = "Task"
      Resource = one(aws_lambda_function.github_report[*].arn)
      Parameters = {
        "github.$"           = "$.github"
        "system.$"           = "$.system"
        "profile.$"          = "$.profile"
        "workload.$"         = "$.workload"
        state                = "failed"
        "worker_status.$"    = "$.shared_worker.state"
        "shared_worker.$"    = "$.shared_worker"
        "execution_policy.$" = "$.execution_policy"
        github_authorization = {
          "execution_arn.$" = "$$.Execution.Id"
        }
      }
      ResultPath = null
      Retry      = local.github_report_retry
      Next       = "SharedFailChoice"
    }
    SharedFailChoice = {
      Type = "Choice"
      Choices = [
        { Variable = "$.shared_worker.state", StringEquals = "cancelled", Next = "SharedCancelled" },
        { Variable = "$.shared_worker.state", StringEquals = "cleanup_pending", Next = "SharedCleanupPending" },
        { Variable = "$.shared_worker.state", StringEquals = "expired", Next = "SharedExpired" },
        { Variable = "$.shared_worker.state", StringEquals = "cache_failed", Next = "SharedCacheFailed" },
        { Variable = "$.shared_worker.state", StringEquals = "infrastructure_failed", Next = "SharedInfrastructureFailure" },
        { Variable = "$.shared_worker.detail.outcome.reason", IsPresent = true, Next = "SharedWorkerReason" },
      ]
      Default = "SharedFailed"
    }
    SharedCleanupPending = {
      Type  = "Fail"
      Error = "SharedWorkerCleanupPending"
      Cause = "Deadline passed; the slot remains fenced until the worker confirms cleanup"
    }
    SharedCancelled = {
      Type  = "Fail"
      Error = "SharedWorkerCancelled"
      Cause = "The operator requested cancellation"
    }
    SharedExpired = {
      Type  = "Fail"
      Error = "SharedWorkerExpired"
    }
    SharedCacheFailed = {
      Type  = "Fail"
      Error = "SharedWorkerPublicationFailed"
      Cause = "The shared worker result could not be published and independently read back"
    }
    SharedInfrastructureFailed = {
      Type       = "Pass"
      Result     = { state = "infrastructure_failed" }
      ResultPath = "$.shared_worker"
      Next       = local.shared_failure_next
    }
    SharedInfrastructureFailure = {
      Type  = "Fail"
      Error = "SharedWorkerInfrastructureFailure"
      Cause = "The coordinator could not complete its operation. See the failed task in execution history."
    }
    SharedFailed = {
      Type  = "Fail"
      Error = "SharedWorkerAttemptLimit"
    }
    SharedWorkerReason = {
      Type      = "Fail"
      ErrorPath = "$.shared_worker.detail.outcome.reason"
    }
    SharedUnexpectedStatus = {
      Type  = "Fail"
      Error = "SharedWorkerUnexpectedStatus"
    }
    } : name => state if var.enable_shared_worker_fixture &&
    (name != "SharedStaged" || !local.shared_worker_publish) &&
  (!contains(["SharedFailureChoice", "SharedReportFailure"], name) || local.github_jobs_enabled) }
}
