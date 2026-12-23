# Agent-oriented build orchestration: a durable jobs table, a Step Functions
# state machine that owns the build lifecycle, and a single orchestrator Lambda
# invoked for each step. The worker AMI executes exactly one build attempt.

resource "aws_dynamodb_table" "jobs" {
  name         = "${var.project_name}-jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "job_id"

  attribute {
    name = "job_id"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }
}

resource "aws_dynamodb_table" "budget" {
  name         = "${var.project_name}-budget"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "month"

  attribute {
    name = "month"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }
}

resource "aws_sns_topic" "build_notifications" {
  name = "${var.project_name}-build-notifications"
}

resource "aws_sns_topic_subscription" "build_email" {
  count     = var.budget_notification_email != "" ? 1 : 0
  topic_arn = aws_sns_topic.build_notifications.arn
  protocol  = "email"
  endpoint  = var.budget_notification_email
}

data "archive_file" "orchestrator" {
  type        = "zip"
  source_file = "${path.module}/lambda/orchestrator.py"
  output_path = "${path.module}/.orchestrator.zip"
}

resource "aws_iam_role" "orchestrator" {
  name = "${var.project_name}-orchestrator"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

data "aws_iam_policy_document" "orchestrator" {
  statement {
    sid       = "PublishOrchestratorLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:${data.aws_partition.current.partition}:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/${var.project_name}-orchestrator:*"]
  }

  statement {
    sid = "CoordinateJobs"
    actions = [
      "dynamodb:PutItem",
      "dynamodb:GetItem",
      "dynamodb:UpdateItem",
      "dynamodb:Scan",
    ]
    resources = [aws_dynamodb_table.jobs.arn, aws_dynamodb_table.budget.arn]
  }

  dynamic "statement" {
    for_each = local.shared_worker_publish ? [1] : []
    content {
      sid       = "VerifyProjectCacheClosure"
      actions   = ["lambda:InvokeFunction"]
      resources = [aws_lambda_function.shared_worker_publisher[0].arn]
    }
  }

  statement {
    sid       = "ManageJobParameters"
    actions   = ["ssm:PutParameter", "ssm:GetParameter", "ssm:DeleteParameter"]
    resources = ["arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/jobs/*"]
  }

  statement {
    sid     = "ReadBuilderConfiguration"
    actions = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = [
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/ami/*",
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/config/*",
    ]
  }

  statement {
    sid       = "EncryptJobConfiguration"
    actions   = ["kms:Encrypt", "kms:GenerateDataKey", "kms:Decrypt"]
    resources = [aws_kms_key.runner_config.arn]
  }

  statement {
    sid = "LaunchAndInspectEphemeralBuilders"
    actions = [
      "ec2:CreateFleet",
      "ec2:CreateLaunchTemplate",
      "ec2:DescribeFleets",
      "ec2:DescribeImages",
      "ec2:DescribeInstances",
      "ec2:DescribeLaunchTemplates",
      "ec2:DescribeSpotInstanceRequests",
      "ec2:DescribeVolumes",
      "ec2:DescribeVolumesModifications",
      "ec2:RunInstances",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "GrowOnlyManagedBuildVolumes"
    actions   = ["ec2:ModifyVolume"]
    resources = ["arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:volume/*"]

    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/ManagedBy"
      values   = [var.project_name]
    }

    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/Project"
      values   = [var.project_name]
    }
  }

  statement {
    sid       = "TagOnlyDuringBuilderCreation"
    actions   = ["ec2:CreateTags"]
    resources = ["arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:*/*"]

    condition {
      test     = "ForAnyValue:StringEquals"
      variable = "ec2:CreateAction"
      values   = ["CreateFleet", "CreateLaunchTemplate", "CreateVolume", "RunInstances"]
    }
  }

  # Resumable jobs keep their disk and memory on one extra volume.
  statement {
    sid       = "CreateTaggedStateVolumes"
    actions   = ["ec2:CreateVolume"]
    resources = ["arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:volume/*"]

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/ManagedBy"
      values   = [var.project_name]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/Project"
      values   = [var.project_name]
    }
  }

  statement {
    sid     = "AttachAndDeleteStateVolumes"
    actions = ["ec2:AttachVolume", "ec2:DeleteVolume"]
    resources = [
      "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:volume/*",
      "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:instance/*",
    ]

    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/ManagedBy"
      values   = [var.project_name]
    }

    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/Project"
      values   = [var.project_name]
    }
  }

  statement {
    sid = "DeleteOnlyTaggedBuilderResources"
    actions = [
      "ec2:DeleteFleets",
      "ec2:DeleteLaunchTemplate",
      "ec2:TerminateInstances",
    ]
    resources = [
      "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:fleet/*",
      "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:instance/*",
      "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:launch-template/*",
    ]

    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/ManagedBy"
      values   = [var.project_name]
    }

    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/Project"
      values   = [var.project_name]
    }
  }

  statement {
    sid       = "PassOnlyNixBuilderRole"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.local_runner.arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ec2.amazonaws.com"]
    }
  }

  statement {
    sid       = "NotifyBuildOutcome"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.build_notifications.arn]
  }
}

resource "aws_iam_role_policy" "orchestrator" {
  name   = "${var.project_name}-orchestrator"
  role   = aws_iam_role.orchestrator.id
  policy = data.aws_iam_policy_document.orchestrator.json
}

resource "aws_lambda_function" "orchestrator" {
  function_name    = "${var.project_name}-orchestrator"
  role             = aws_iam_role.orchestrator.arn
  handler          = "orchestrator.handler"
  runtime          = "python3.13"
  filename         = data.archive_file.orchestrator.output_path
  source_code_hash = data.archive_file.orchestrator.output_base64sha256
  timeout          = 900

  environment {
    variables = {
      PROJECT_NAME       = var.project_name
      CACHE_URL          = "https://${aws_cloudfront_distribution.cache.domain_name}"
      CACHE_VERIFIER_ARN = try(aws_lambda_function.shared_worker_publisher[0].arn, "")
      JOBS_TABLE         = aws_dynamodb_table.jobs.name
      BUDGET_TABLE       = aws_dynamodb_table.budget.name
      KMS_KEY_ID         = aws_kms_key.runner_config.key_id
      INSTANCE_PROFILE   = aws_iam_instance_profile.local_runner.name
      SECURITY_GROUP_ID  = aws_security_group.runner.id
      SUBNET_IDS         = jsonencode(aws_subnet.builder[*].id)
      SUBNET_ZONES       = jsonencode({ for subnet in aws_subnet.builder : subnet.id => subnet.availability_zone })
      NOTIFY_TOPIC_ARN   = aws_sns_topic.build_notifications.arn
      MONTHLY_BUDGET_USD = tostring(var.monthly_budget_usd)
    }
  }
}

resource "aws_iam_role" "states" {
  name = "${var.project_name}-states"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "states.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnEquals = {
          "aws:SourceArn" = "arn:${data.aws_partition.current.partition}:states:${var.aws_region}:${data.aws_caller_identity.current.account_id}:stateMachine:${var.project_name}-build"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "states" {
  name = "${var.project_name}-states"
  role = aws_iam_role.states.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["lambda:InvokeFunction"]
      Resource = concat([aws_lambda_function.orchestrator.arn], aws_lambda_function.github_report[*].arn, aws_lambda_function.shared_workers[*].arn, aws_lambda_function.shared_worker_publisher[*].arn)
    }]
  })
}

locals {
  github_report_retry = [{
    ErrorEquals     = ["States.ALL"]
    IntervalSeconds = 15
    BackoffRate     = 2
    MaxAttempts     = 5
  }]
  job_task_retry = [{
    ErrorEquals     = ["Lambda.ServiceException", "Lambda.TooManyRequestsException", "States.Timeout", "ClientError"]
    IntervalSeconds = 3
    MaxAttempts     = 3
    BackoffRate     = 2
  }]
  # Only for steps that can repeat after Lambda stopped without an answer.
  job_unknown_retry = [{
    ErrorEquals     = ["Sandbox.Timedout", "Lambda.Unknown"]
    IntervalSeconds = 15
    MaxAttempts     = 1
  }]
  # Matrix jobs compete for one monthly counter, so spread out their retries.
  job_budget_retry = [{
    ErrorEquals     = ["BudgetContention"]
    IntervalSeconds = 1
    MaxAttempts     = 8
    BackoffRate     = 2
    MaxDelaySeconds = 20
    JitterStrategy  = "FULL"
  }]
  job_cache_retry = [{
    ErrorEquals     = ["CacheProbeUnavailable"]
    IntervalSeconds = 5
    MaxAttempts     = 1
  }]
  job_cleanup_retry = concat(local.job_task_retry, local.job_unknown_retry, [{
    ErrorEquals     = ["CleanupIncomplete"]
    IntervalSeconds = 15
    MaxAttempts     = 2
    BackoffRate     = 2
  }])
}

resource "aws_sfn_state_machine" "build" {
  name     = "${var.project_name}-build"
  role_arn = aws_iam_role.states.arn

  definition = jsonencode({
    Comment = "Agent-oriented Nix build orchestration"
    StartAt = "ExecutionPolicy"
    States = merge({
      ExecutionPolicy = {
        Type = "Choice"
        Choices = concat([
          { Variable = "$.execution_policy", IsPresent = false, Next = "SourceChoice" },
          { Variable = "$.execution_policy", StringEquals = "aws-spot", Next = "SourceChoice" },
          ], var.enable_shared_worker_fixture ? [
          { Variable = "$.execution_policy", StringEquals = "shared-worker", Next = "SharedEnqueue" },
          ] : [], local.github_closure_enabled ? [
          { Variable = "$.execution_policy", StringEquals = "shared-closure", Next = "SharedProbeClosureCache" },
          ] : [], local.github_closure_enabled ? [
          {
            And = [
              { Variable = "$.execution_policy", StringEquals = "resume-publication" },
              { Variable = "$.github", IsPresent = false },
              { Variable = "$.original_execution_id", IsString = true },
            ]
            Next = "SharedResumeCandidate"
          },
        ] : [])
        Default = "UnsupportedExecutionPolicy"
      }
      UnsupportedExecutionPolicy = {
        Type  = "Fail"
        Error = "UnsupportedExecutionPolicy"
        Cause = "The requested execution policy is unavailable"
      }
      SourceChoice = {
        Type    = "Choice"
        Choices = [{ Variable = "$.github", IsPresent = true, Next = "Reserve" }]
        Default = "CheckCache"
      }
      CheckCache = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "check_cache", "job.$" = "$" }
        ResultPath = "$"
        Retry      = concat(local.job_task_retry, local.job_cache_retry)
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "CacheProbeUnavailable" }]
        Next       = "CacheChoice"
      }
      CacheChoice = {
        Type    = "Choice"
        Choices = [{ Variable = "$.cached", BooleanEquals = true, Next = "Succeeded" }]
        Default = "Reserve"
      }
      CacheProbeUnavailable = {
        Type  = "Fail"
        Error = "BuildCacheUnavailable"
        Cause = "The cache could not establish whether the result exists. No worker was reserved."
      }
      Reserve = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "reserve", "job.$" = "$", "execution_id.$" = "$$.Execution.Id" }
        ResultPath = "$"
        Retry      = concat(local.job_task_retry, local.job_budget_retry, local.job_cache_retry, local.job_unknown_retry)
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "RecordFailure" }]
        Next       = "ReserveChoice"
      }
      ReserveChoice = {
        Type = "Choice"
        Choices = [
          { Variable = "$.deduplicated", BooleanEquals = true, Next = "DuplicateChoice" },
          {
            And = [
              { Variable = "$.error.kind", IsPresent = true },
              { Variable = "$.error.kind", StringEquals = "resource_mismatch" },
            ]
            Next = "ResourceRejectedChoice"
          },
          { Variable = "$.reserved", BooleanEquals = false, Next = "BudgetChoice" },
        ]
        Default = "PrepareAttempt"
      }
      DuplicateChoice = {
        Type = "Choice"
        Choices = [
          { Variable = "$.github", IsPresent = true, Next = "ReportChoice" },
          { Variable = "$.deduplicated_state", StringEquals = "completed", Next = "DuplicateSucceeded" },
          { Variable = "$.deduplicated_state", StringEquals = "failed", Next = "DuplicateFailed" },
        ]
        Default = "DuplicateActive"
      }
      DuplicateFailed = {
        Type  = "Fail"
        Error = "DuplicateBuildFailed"
        Cause = "An equivalent earlier build did not produce a verified cache result"
      }
      DuplicateActive = {
        Type  = "Fail"
        Error = "DuplicateBuildActive"
        Cause = "An equivalent build is already active; inspect the originating execution"
      }
      DuplicateSucceeded = {
        Type = "Succeed"
      }
      BudgetChoice = {
        Type    = "Choice"
        Choices = [{ Variable = "$.github", IsPresent = true, Next = "ReportChoice" }]
        Default = "BudgetRejected"
      }
      ResourceRejectedChoice = {
        Type    = "Choice"
        Choices = [{ Variable = "$.github", IsPresent = true, Next = "ReportChoice" }]
        Default = "ResourceRejected"
      }
      ResourceRejected = {
        Type      = "Fail"
        Error     = "BuildResourceMismatch"
        CausePath = "$.error.message"
      }
      InfrastructureFailed = {
        Type       = "Pass"
        Result     = "failed"
        ResultPath = "$.state"
        Next       = "ReportChoice"
      }
      BudgetRejected = {
        Type  = "Fail"
        Error = "BuildBudgetExceeded"
        Cause = "The estimated reserved cost exceeds the monthly budget ceiling"
      }
      PrepareAttempt = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "prepare_attempt", "job.$" = "$" }
        ResultPath = "$"
        Retry      = local.job_task_retry
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "Finalize" }]
        Next       = "PrepareChoice"
      }
      PrepareChoice = {
        Type    = "Choice"
        Choices = [{ Variable = "$.skip_provision", BooleanEquals = true, Next = "Finalize" }]
        Default = "Provision"
      }
      Provision = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "provision", "job.$" = "$" }
        ResultPath = "$"
        Retry      = local.job_task_retry
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "Cleanup" }]
        Next       = "ProvisionChoice"
      }
      ProvisionChoice = {
        Type = "Choice"
        Choices = [{ And = [
          { Variable = "$.build_state", IsPresent = true },
          { Variable = "$.build_state", StringEquals = "failed" },
        ], Next = "Cleanup" }]
        Default = "WaitBuild"
      }
      WaitBuild = {
        Type    = "Wait"
        Seconds = 30
        Next    = "CheckStatus"
      }
      CheckStatus = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "check_status", "job.$" = "$" }
        ResultPath = "$"
        Retry      = local.job_task_retry
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "Cleanup" }]
        Next       = "StatusChoice"
      }
      StatusChoice = {
        Type = "Choice"
        Choices = [
          { Variable = "$.build_state", StringEquals = "completed", Next = "Cleanup" },
          { Variable = "$.build_state", StringEquals = "failed", Next = "RetryDecision" },
        ]
        Default = "WaitBuild"
      }
      RetryDecision = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "retry_decision", "job.$" = "$" }
        ResultPath = "$"
        Retry      = local.job_task_retry
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.control_error", Next = "Cleanup" }]
        Next       = "RetryChoice"
      }
      RetryChoice = {
        Type = "Choice"
        Choices = [
          {
            And = [
              { Variable = "$.attempt_cleanup_confirmed", IsPresent = true },
              { Variable = "$.attempt_cleanup_confirmed", BooleanEquals = true },
            ]
            Next = "AfterCleanupChoice"
          },
          { Variable = "$.retry_build", BooleanEquals = true, Next = "CleanupRetry" },
        ]
        Default = "Cleanup"
      }
      AfterCleanupChoice = {
        Type    = "Choice"
        Choices = [{ Variable = "$.retry_build", BooleanEquals = true, Next = "PrepareAttempt" }]
        Default = "Finalize"
      }
      CleanupRetry = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "cleanup", "job.$" = "$" }
        ResultPath = "$"
        Retry      = local.job_cleanup_retry
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.cleanup_error", Next = "Finalize" }]
        Next       = "PrepareAttempt"
      }
      Cleanup = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "cleanup", "job.$" = "$" }
        ResultPath = "$"
        Retry      = local.job_cleanup_retry
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.cleanup_error", Next = "Finalize" }]
        Next       = "CleanupChoice"
      }
      CleanupChoice = {
        Type = "Choice"
        Choices = [
          {
            And = [
              { Variable = "$.capacity_unavailable", IsPresent = true },
              { Variable = "$.capacity_unavailable", BooleanEquals = true },
            ]
            Next = "CapacityRetryDecision"
          },
          {
            # EC2 can report a Spot interruption late. Check once more after termination.
            And = [
              { Variable = "$.recheck_worker_exit", IsPresent = true },
              { Variable = "$.recheck_worker_exit", BooleanEquals = true },
              { Variable = "$.control_error", IsPresent = false },
            ]
            Next = "RetryDecision"
          },
        ]
        Default = "Finalize"
      }
      CapacityRetryDecision = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "capacity_retry_decision", "job.$" = "$" }
        ResultPath = "$"
        Retry      = local.job_task_retry
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "Finalize" }]
        Next       = "CapacityRetryChoice"
      }
      CapacityRetryChoice = {
        Type    = "Choice"
        Choices = [{ Variable = "$.capacity_wait_seconds", IsPresent = true, Next = "WaitForCapacity" }]
        Default = "Finalize"
      }
      WaitForCapacity = {
        Type        = "Wait"
        SecondsPath = "$.capacity_wait_seconds"
        Next        = "PrepareAttempt"
      }
      Finalize = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "finalize", "job.$" = "$" }
        ResultPath = "$"
        Retry      = concat(local.job_task_retry, local.job_budget_retry, local.job_cache_retry, local.job_unknown_retry)
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.control_error", Next = "RecordFailure" }]
        Next       = "ReportChoice"
      }
      RecordFailure = {
        Type       = "Task"
        Resource   = aws_lambda_function.orchestrator.arn
        Parameters = { action = "record_failure", "job.$" = "$", "execution_id.$" = "$$.Execution.Id" }
        ResultPath = "$"
        Retry      = concat(local.job_task_retry, local.job_budget_retry, local.job_unknown_retry)
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "InfrastructureFailed" }]
        Next       = "ReportChoice"
      }
      ReportChoice = {
        Type = "Choice"
        Choices = local.github_jobs_enabled ? [
          { Variable = "$.github", IsPresent = true, Next = "ReportGitHubContext" }
        ] : [{ Variable = "$.github", IsPresent = true, Next = "Failed" }]
        Default = "DoneChoice"
      }
      DoneChoice = {
        Type = "Choice"
        Choices = [{ And = [
          { Variable = "$.state", IsPresent = true },
          { Variable = "$.state", StringEquals = "completed" },
          { Variable = "$.cache_verified", BooleanEquals = true },
        ], Next = "Succeeded" }]
        Default = "Failed"
      }
      Succeeded = {
        Type = "Succeed"
      }
      Failed = {
        Type  = "Fail"
        Error = "BuildFailed"
        Cause = "remote Nix build failed, was interrupted, or timed out (see the jobs table and SSM status parameter for the build error)"
      }
      }, local.shared_worker_states, local.shared_publication_states, local.shared_closure_cache_states, { for name, state in {
        ReportGitHubContext = {
          Type       = "Pass"
          Parameters = { "execution_arn.$" = "$$.Execution.Id" }
          ResultPath = "$.github_authorization"
          Next       = "ReportGitHub"
        }
        ReportGitHub = {
          Type       = "Task"
          Resource   = one(aws_lambda_function.github_report[*].arn)
          ResultPath = null
          Retry      = local.github_report_retry
          Next       = "DoneChoice"
        }
    } : name => state if local.github_jobs_enabled })
  })
}
