locals {
  shared_worker_routes = toset(concat(
    var.enable_shared_worker_fixture ? ["enroll", "claim", "renew", "release"] : [],
    local.shared_worker_staging ? ["upload"] : [],
    local.github_closure_enabled ? ["closure-inputs", "closure-result"] : [],
  ))
}

resource "aws_cloudwatch_log_group" "shared_worker_api" {
  count             = var.enable_shared_worker_fixture ? 1 : 0
  name              = "/aws/lambda/${var.project_name}-worker-api"
  retention_in_days = 14
}

resource "aws_lambda_function" "shared_worker_api" {
  count            = var.enable_shared_worker_fixture ? 1 : 0
  function_name    = "${var.project_name}-worker-api"
  runtime          = "python3.13"
  handler          = "shared_workers.worker_http_handler"
  role             = aws_iam_role.shared_workers[0].arn
  filename         = data.archive_file.shared_workers[0].output_path
  source_code_hash = data.archive_file.shared_workers[0].output_base64sha256
  timeout          = 10

  environment {
    variables = merge(
      { QUEUE_TABLE = aws_dynamodb_table.shared_workers[0].name },
      local.shared_worker_staging ? { STAGING_BUCKET = one(aws_s3_bucket.shared_worker_staging[*].bucket) } : {},
    )
  }
  depends_on = [aws_iam_role_policy.shared_workers, aws_iam_role_policy.shared_worker_staging]
}

resource "aws_apigatewayv2_api" "shared_workers" {
  count         = var.enable_shared_worker_fixture ? 1 : 0
  name          = "${var.project_name}-worker-api"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "shared_workers" {
  count                  = var.enable_shared_worker_fixture ? 1 : 0
  api_id                 = aws_apigatewayv2_api.shared_workers[0].id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.shared_worker_api[0].invoke_arn
  integration_method     = "POST"
  payload_format_version = "2.0"
  timeout_milliseconds   = 10000
}

resource "aws_apigatewayv2_route" "shared_workers" {
  for_each = local.shared_worker_routes

  api_id    = aws_apigatewayv2_api.shared_workers[0].id
  route_key = "POST /${each.key}"
  target    = "integrations/${aws_apigatewayv2_integration.shared_workers[0].id}"
}

resource "aws_lambda_permission" "shared_worker_api" {
  for_each = local.shared_worker_routes

  statement_id  = "AllowWorkerRoute-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.shared_worker_api[0].function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.shared_workers[0].execution_arn}/$default/POST/${each.key}"
}

resource "aws_apigatewayv2_stage" "shared_workers" {
  count       = var.enable_shared_worker_fixture ? 1 : 0
  api_id      = aws_apigatewayv2_api.shared_workers[0].id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit = 10
    throttling_rate_limit  = 5
  }

  depends_on = [aws_lambda_permission.shared_worker_api, aws_apigatewayv2_route.shared_workers]
}

output "shared_worker_endpoint" {
  description = "HTTPS endpoint used by an enrolled fixture worker."
  value       = one(aws_apigatewayv2_api.shared_workers[*].api_endpoint)
}
