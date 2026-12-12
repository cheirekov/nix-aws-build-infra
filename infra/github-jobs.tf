variable "github_checks_app_id" {
  description = "GitHub App ID for asynchronous build checks. Leave empty to disable GitHub job submission."
  type        = string
  default     = ""
}

variable "github_checks_key_secret_arn" {
  description = "ARN of the Secrets Manager secret containing the GitHub App PEM. Provision the value outside OpenTofu."
  type        = string
  default     = ""
}

locals {
  github_jobs_enabled = var.github_checks_app_id != "" && var.github_checks_key_secret_arn != ""
  github_job_repos    = local.github_jobs_enabled ? var.allowed_repositories : {}
  github_job_artifacts = local.github_jobs_enabled ? {
    submit = "github_submit.py"
    report = "github_report.mjs"
  } : {}
  github_lambda_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

data "archive_file" "github_jobs" {
  for_each    = local.github_job_artifacts
  type        = "zip"
  source_file = "${path.module}/lambda/${each.value}"
  output_path = "${path.module}/.github-job-${each.key}.zip"
}

resource "aws_iam_role" "github_jobs" {
  for_each           = local.github_job_artifacts
  name               = "${var.project_name}-github-job-${each.key}"
  assume_role_policy = local.github_lambda_trust
}

resource "aws_iam_role_policy" "github_jobs" {
  for_each = local.github_job_artifacts
  name     = "github-job-${each.key}"
  role     = aws_iam_role.github_jobs[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "arn:${data.aws_partition.current.partition}:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/${var.project_name}-github-${each.key}*"
      }, {
      Effect   = "Allow"
      Action   = each.key == "submit" ? "states:StartExecution" : "secretsmanager:GetSecretValue"
      Resource = each.key == "submit" ? aws_sfn_state_machine.build.arn : var.github_checks_key_secret_arn
    }]
  })
}

resource "aws_lambda_function" "github_submit" {
  for_each         = local.github_job_repos
  function_name    = "${var.project_name}-github-submit-${each.value}"
  role             = aws_iam_role.github_jobs["submit"].arn
  handler          = "github_submit.handler"
  runtime          = "python3.13"
  filename         = data.archive_file.github_jobs["submit"].output_path
  source_code_hash = data.archive_file.github_jobs["submit"].output_base64sha256
  timeout          = 30

  environment {
    variables = {
      REPOSITORY              = "${var.github_owner}/${each.key}"
      REPOSITORY_ID           = tostring(each.value)
      BUILD_STATE_MACHINE_ARN = aws_sfn_state_machine.build.arn
    }
  }
}

resource "aws_lambda_function" "github_report" {
  count            = local.github_jobs_enabled ? 1 : 0
  function_name    = "${var.project_name}-github-report"
  role             = aws_iam_role.github_jobs["report"].arn
  handler          = "github_report.handler"
  runtime          = "nodejs22.x"
  filename         = data.archive_file.github_jobs["report"].output_path
  source_code_hash = data.archive_file.github_jobs["report"].output_base64sha256
  timeout          = 90

  environment {
    variables = {
      GITHUB_APP_ID      = var.github_checks_app_id
      GITHUB_APP_KEY_ARN = var.github_checks_key_secret_arn
      REPOSITORIES = jsonencode({
        for repo, id in local.github_job_repos : "${var.github_owner}/${repo}" => id
      })
    }
  }
}

resource "aws_iam_role" "github_submit" {
  for_each = local.github_job_repos
  name     = "${var.project_name}-github-submit-${each.value}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.github_actions.arn }
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:${var.github_owner}@${var.github_owner_id}/${each.key}@${each.value}:environment:${var.github_environment}"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "github_submit" {
  for_each = local.github_job_repos
  name     = "submit-own-repository"
  role     = aws_iam_role.github_submit[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.github_submit[each.key].arn
    }]
  })
}

output "github_job_submission" {
  description = "Per-repository values for the reusable GitHub Actions submission workflow."
  value = {
    for repo, fn in aws_lambda_function.github_submit : repo => {
      role_arn     = aws_iam_role.github_submit[repo].arn
      function_arn = fn.arn
    }
  }
}
