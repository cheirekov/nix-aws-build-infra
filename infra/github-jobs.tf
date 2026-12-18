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

variable "github_hybrid_recipes" {
  description = "Per-repository approved pinned offline hybrid recipe. Keys must also be allowed_repositories keys."
  type = map(object({
    commit            = string
    attribute         = string
    system            = string
    profile           = string
    workload          = string
    project           = string
    expression_sha256 = string
    store_path        = string
    nar_hash          = string
    nar_size          = number
    ttl_seconds       = number
  }))
  default = {}
}

variable "github_spot_disks" {
  description = "Approved EC2 build, result and maximum EBS GiB by repository."
  type = map(object({
    workspace_gib = number
    result_gib    = number
    max_ebs_gib   = number
  }))
  default = {}
  validation {
    condition = alltrue([
      for spec in values(var.github_spot_disks) :
      alltrue([for value in values(spec) : value >= 1 && value <= 1024 && value == floor(value)]) &&
      spec.workspace_gib + 2 * spec.result_gib + 16 <= spec.max_ebs_gib
    ])
    error_message = "EC2 disk envelopes must fit the declared maximum, including the result, upload and base image."
  }
}

variable "github_closure_projects" {
  description = "Repositories allowed to submit an evaluator-approved offline closure to explicitly trusted workers."
  type = map(object({
    project                   = string
    trusted_hosts             = set(string)
    ttl_seconds               = optional(number, 900)
    public_git_ttl_seconds    = optional(number)
    public_git_max_attempts   = optional(number, 2)
    public_git_review_seconds = optional(number)
    public_git_resources = optional(object({
      guest_cpus        = number
      guest_memory_mib  = number
      guest_disk_bytes  = number
      result_disk_bytes = number
    }))
  }))
  default = {}
  validation {
    condition = alltrue([for policy in values(var.github_closure_projects) :
      can(regex("^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$", policy.project)) &&
      length(policy.trusted_hosts) >= 1 && length(policy.trusted_hosts) <= 16 &&
      alltrue([for host in policy.trusted_hosts : can(regex("^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$", host))]) &&
      policy.ttl_seconds == floor(policy.ttl_seconds) && policy.ttl_seconds >= 1 && policy.ttl_seconds <= 1800 &&
      (policy.public_git_ttl_seconds == null ? true : (
        policy.public_git_ttl_seconds == floor(policy.public_git_ttl_seconds) &&
        policy.public_git_ttl_seconds >= 1 && policy.public_git_ttl_seconds <= 86400
      )) &&
      contains([1, 2], policy.public_git_max_attempts) &&
      (policy.public_git_review_seconds == null ? true : (
        policy.public_git_max_attempts == 1 &&
        policy.public_git_review_seconds == floor(policy.public_git_review_seconds) &&
        policy.public_git_review_seconds >= 300 &&
        policy.public_git_review_seconds + 1800 < coalesce(policy.public_git_ttl_seconds, 0)
      )) &&
      (policy.public_git_resources == null ? true : (
        policy.public_git_review_seconds != null &&
        alltrue([for value in values(policy.public_git_resources) : value >= 1 && value == floor(value)]) &&
        policy.public_git_resources.result_disk_bytes >= 4096 &&
        policy.public_git_resources.result_disk_bytes <= 4294967296 &&
        policy.public_git_resources.result_disk_bytes % 512 == 0 &&
        policy.public_git_resources.guest_disk_bytes % 512 == 0
      ))
    ])
    error_message = "Closure projects need explicit trusted hosts and bounded deadlines and attempts."
  }
}

locals {
  github_closure_policies = {
    for repo, policy in var.github_closure_projects : repo => {
      for key, value in policy : key => value
      if !contains(["public_git_review_seconds", "public_git_resources"], key) || value != null
    }
  }
  github_jobs_enabled    = var.github_checks_app_id != "" && var.github_checks_key_secret_arn != ""
  github_job_repos       = local.github_jobs_enabled ? var.allowed_repositories : {}
  github_hybrid_enabled  = local.github_jobs_enabled && local.shared_worker_publish && length(var.github_hybrid_recipes) > 0
  github_closure_enabled = local.github_jobs_enabled && local.shared_worker_publish && length(var.github_closure_projects) > 0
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

resource "aws_dynamodb_table" "github_submissions" {
  count        = local.github_jobs_enabled ? 1 : 0
  name         = "${var.project_name}-github-submissions"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "execution_arn"
  attribute {
    name = "execution_arn"
    type = "S"
  }
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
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
    Statement = concat([{
      Effect   = "Allow"
      Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "arn:${data.aws_partition.current.partition}:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/${var.project_name}-github-${each.key}*"
      }, {
      Effect   = "Allow"
      Action   = each.key == "submit" ? "states:StartExecution" : "secretsmanager:GetSecretValue"
      Resource = each.key == "submit" ? aws_sfn_state_machine.build.arn : var.github_checks_key_secret_arn
      }, {
      Effect   = "Allow"
      Action   = each.key == "submit" ? ["dynamodb:PutItem", "dynamodb:GetItem"] : ["dynamodb:GetItem"]
      Resource = aws_dynamodb_table.github_submissions[0].arn
      }], each.key == "submit" && local.github_hybrid_enabled ? [{
      Effect   = "Allow"
      Action   = ["s3:PutObject"]
      Resource = "${one(aws_s3_bucket.shared_worker_staging[*].arn)}/manifests/*"
      }] : [], each.key == "submit" && local.github_closure_enabled ? [{
      Effect = "Allow"
      Action = ["s3:GetObject"]
      Resource = [
        "${one(aws_s3_bucket.shared_worker_staging[*].arn)}/prepared/*",
        "${one(aws_s3_bucket.shared_worker_staging[*].arn)}/prepared-git/*",
      ]
    }] : [])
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
    variables = merge({
      REPOSITORY              = "${var.github_owner}/${each.key}"
      REPOSITORY_ID           = tostring(each.value)
      BUILD_STATE_MACHINE_ARN = aws_sfn_state_machine.build.arn
      SUBMISSIONS_TABLE       = aws_dynamodb_table.github_submissions[0].name
      HYBRID_RECIPE           = jsonencode(try(var.github_hybrid_recipes[each.key], null))
      HYBRID_CLOSURE_POLICY   = jsonencode(try(local.github_closure_policies[each.key], null))
      HYBRID_STAGING_BUCKET   = local.github_hybrid_enabled || local.github_closure_enabled ? aws_s3_bucket.shared_worker_staging[0].bucket : ""
      GITHUB_PROOF_ROLE_ARN   = aws_iam_role.github_submit[each.key].arn
      }, contains(keys(var.github_spot_disks), each.key) ? {
      SPOT_DISK_POLICY = jsonencode(var.github_spot_disks[each.key])
    } : {})
  }
  lifecycle {
    precondition {
      condition     = length(var.github_hybrid_recipes) == 0 || (local.github_hybrid_enabled && alltrue([for repo in keys(var.github_hybrid_recipes) : contains(keys(local.github_job_repos), repo)]))
      error_message = "Hybrid GitHub recipes require the signed shared-worker route and repositories on the GitHub allowlist."
    }
    precondition {
      condition     = length(var.github_closure_projects) == 0 || (local.github_closure_enabled && alltrue([for repo in keys(var.github_closure_projects) : contains(keys(local.github_job_repos), repo)]))
      error_message = "GitHub offline closure projects require the signed publisher and repositories on the GitHub allowlist."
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
      SUBMISSIONS_TABLE  = aws_dynamodb_table.github_submissions[0].name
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
