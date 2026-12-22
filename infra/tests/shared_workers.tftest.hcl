mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["eu-central-1a"] }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:eu-central-1:123456789012:fixture-notifications" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:eu-central-1:123456789012:rule/fixture-watchdog" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/fixture-role" }
  }
  mock_resource "aws_apigatewayv2_api" {
    defaults = { execution_arn = "arn:aws:execute-api:eu-central-1:123456789012:fixtureapi" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:eu-central-1:123456789012:function:fixture-handler" }
  }
}

mock_provider "tls" {
  mock_data "tls_certificate" {
    defaults = {
      certificates = [{
        cert_pem             = "fixture"
        is_ca                = true
        issuer               = "fixture"
        max_path_length      = 0
        not_after            = "2030-01-01T00:00:00Z"
        not_before           = "2020-01-01T00:00:00Z"
        public_key_algorithm = "RSA"
        serial_number        = "1"
        sha1_fingerprint     = "0000000000000000000000000000000000000000"
        signature_algorithm  = "SHA256-RSA"
        subject              = "fixture"
        version              = 3
      }]
    }
  }
}

mock_provider "archive" {}

variables {
  github_owner         = "example"
  github_owner_id      = 123456789
  allowed_repositories = { "nix-aws-build-infra" = 123456790 }
  cache_public_key     = "example:AAAA"
}

run "default_keeps_shared_fixture_off" {
  command = plan

  assert {
    condition     = length(aws_dynamodb_table.shared_workers) == 0 && length(aws_lambda_function.shared_workers) == 0 && length(local.shared_worker_states) == 0 && length(aws_apigatewayv2_api.shared_workers) == 0 && length(aws_s3_bucket.shared_worker_staging) == 0
    error_message = "The existing Spot route must not provision the shared-worker fixture by default."
  }

  assert {
    condition     = alltrue([for choice in jsondecode(aws_sfn_state_machine.build.definition).States.ExecutionPolicy.Choices : choice.Next == "SourceChoice"])
    error_message = "The default state machine must preserve the existing EC2 path."
  }

  assert {
    condition = alltrue([
      for name in ["Reserve", "Finalize", "RecordFailure"] : anytrue([
        for rule in jsondecode(aws_sfn_state_machine.build.definition).States[name].Retry :
        contains(rule.ErrorEquals, "BudgetContention") && rule.MaxAttempts >= 8 && try(rule.JitterStrategy, "") == "FULL"
      ])
    ])
    error_message = "Every step that writes the shared budget must retry contention with jitter."
  }

  assert {
    condition = (
      toset([
        for name, state in jsondecode(aws_sfn_state_machine.build.definition).States : name
        if anytrue([for rule in try(state.Retry, []) : contains(rule.ErrorEquals, "Sandbox.Timedout") && contains(rule.ErrorEquals, "Lambda.Unknown")])
      ]) == toset(["Reserve", "Cleanup", "CleanupRetry", "Finalize", "RecordFailure"])
    )
    error_message = "Only repeatable orchestrator steps may retry an unknown Lambda outcome."
  }

  assert {
    condition = (
      jsondecode(aws_sfn_state_machine.build.definition).States.Reserve.Catch[0].Next == "RecordFailure" &&
      jsondecode(aws_sfn_state_machine.build.definition).States.Finalize.Catch[0].Next == "RecordFailure" &&
      jsondecode(aws_sfn_state_machine.build.definition).States.Finalize.Catch[0].ResultPath == "$.control_error" &&
      jsondecode(aws_sfn_state_machine.build.definition).States.RecordFailure.Parameters["execution_id.$"] == "$$.Execution.Id" &&
      jsondecode(aws_sfn_state_machine.build.definition).States.RecordFailure.Next == "ReportChoice"
    )
    error_message = "A failed Reserve or Finalize step must record a terminal job and settle its reservation."
  }

  assert {
    condition = (
      one([for choice in jsondecode(aws_sfn_state_machine.build.definition).States.CleanupChoice.Choices : choice if choice.Next == "RetryDecision"]).And == [
        { Variable = "$.recheck_worker_exit", IsPresent = true },
        { Variable = "$.recheck_worker_exit", BooleanEquals = true },
        { Variable = "$.control_error", IsPresent = false },
      ] &&
      [for choice in jsondecode(aws_sfn_state_machine.build.definition).States.RetryChoice.Choices : choice.Next] == ["AfterCleanupChoice", "CleanupRetry"] &&
      jsondecode(aws_sfn_state_machine.build.definition).States.AfterCleanupChoice.Choices[0].Next == "PrepareAttempt" &&
      jsondecode(aws_sfn_state_machine.build.definition).States.AfterCleanupChoice.Default == "Finalize"
    )
    error_message = "A generic worker exit must be checked once more after cleanup, without repeating the cleanup."
  }

  assert {
    condition = one([
      for statement in data.aws_iam_policy_document.local_operator.statement : statement if statement.sid == "ReadMonthlyBudget"
      ]).actions == toset(["dynamodb:GetItem"]) && one([
      for statement in data.aws_iam_policy_document.local_operator.statement : statement if statement.sid == "ReadMonthlyBudget"
    ]).resources == toset([aws_dynamodb_table.budget.arn])
    error_message = "The operator role may only read items from the budget table."
  }
}

run "shared_fixture_has_independent_terminal_paths" {
  command = plan
  variables {
    enable_shared_worker_fixture = true
  }

  assert {
    condition     = length(aws_dynamodb_table.shared_workers) == 1 && length(aws_lambda_function.shared_workers) == 1
    error_message = "The shared-worker fixture requires its own transaction table and Lambda."
  }

  assert {
    condition = (
      local.shared_worker_states.SharedEnqueue.Parameters["execution_id.$"] == "$$.Execution.Id" &&
      local.shared_worker_states.SharedWait.Next == "SharedStatus" &&
      local.shared_worker_states.SharedStaged.Type == "Succeed" &&
      local.shared_worker_states.SharedCleanupPending.Type == "Fail" &&
      local.shared_worker_states.SharedFailChoice.Choices[0].StringEquals == "cancelled" &&
      local.shared_worker_states.SharedFailChoice.Choices[0].Next == "SharedCancelled" &&
      local.shared_worker_states.SharedCancelled.Error == "SharedWorkerCancelled" &&
      local.shared_worker_states.SharedFailed.Type == "Fail"
    )
    error_message = "Shared-worker execution should stage or fail within its independent route."
  }

  assert {
    condition = (
      one([for choice in jsondecode(aws_sfn_state_machine.build.definition).States.ExecutionPolicy.Choices : choice.Next if try(choice.StringEquals, "") == "shared-worker"]) == "SharedEnqueue" &&
      one([for choice in jsondecode(aws_sfn_state_machine.build.definition).States.ExecutionPolicy.Choices : choice.Next if try(choice.StringEquals, "") == "aws-spot"]) == "SourceChoice"
    )
    error_message = "The rendered ASL must select the worker path explicitly and keep the EC2 route."
  }

  assert {
    condition = (
      toset([for route in aws_apigatewayv2_route.shared_workers : route.route_key]) ==
      toset(["POST /enroll", "POST /claim", "POST /renew", "POST /release"]) &&
      aws_apigatewayv2_integration.shared_workers[0].payload_format_version == "2.0" &&
      aws_lambda_function.shared_worker_api[0].handler == "shared_workers.worker_http_handler" &&
      endswith(aws_lambda_permission.shared_worker_api["claim"].source_arn, "/$default/POST/claim")
    )
    error_message = "Only dedicated worker routes should reach the HTTP handler."
  }
}

run "staging_uses_private_bucket_and_opt_in_route" {
  command = plan
  variables {
    enable_shared_worker_fixture = true
    enable_shared_worker_staging = true
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.shared_worker_staging[0].block_public_policy &&
      aws_s3_bucket_public_access_block.shared_worker_staging[0].restrict_public_buckets &&
      aws_apigatewayv2_route.shared_workers["upload"].route_key == "POST /upload" &&
      length(aws_iam_role_policy.shared_worker_staging) == 1
    )
    error_message = "Fixture staging must use a private bucket and an explicit upload route."
  }
}

run "publisher_records_verified_result_before_success" {
  command = plan
  variables {
    enable_shared_worker_fixture  = true
    enable_shared_worker_staging  = true
    local_cache_public_key        = "publisher:AAAA"
    shared_worker_publisher_image = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/nix-publisher@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }
  assert {
    condition = (
      aws_lambda_function.shared_worker_publisher[0].package_type == "Image" &&
      one([for choice in local.shared_worker_states.SharedStatusChoice.Choices : choice.Next if choice.StringEquals == "staged"]) == "SharedCandidate" &&
      local.shared_publication_states.SharedCandidate.Next == "SharedPublicationWindow" &&
      local.shared_publication_states.SharedPublicationWindow.Choices[0].Next == "SharedPublish" &&
      local.shared_publication_states.SharedPublicationWindow.Choices[1].Next == "SharedAdaptivePublish" &&
      local.shared_publication_states.SharedPublicationWindow.Default == "SharedDeliveryWindowExpired" &&
      local.shared_publication_states.SharedAdaptivePublish.Next == "SharedRecordPublication" &&
      local.shared_publication_states.SharedAdaptivePublish.Catch[0].Next == "SharedAdaptiveRetryChoice" &&
      contains(local.shared_publication_states.SharedAdaptivePublish.Catch[0].ErrorEquals, "CacheUnavailable") &&
      local.shared_publication_states.SharedAdaptiveRetryChoice.Default == "SharedPublishFailed" &&
      local.shared_publication_states.SharedAdaptiveRememberRetry.ResultPath == "$.shared_publication_retry" &&
      local.shared_publication_states.SharedAdaptiveWaitRetry.Next == "SharedCandidate" &&
      local.shared_publication_states.SharedPublish.Next == "SharedRecordPublication" &&
      local.shared_publication_states.SharedRecordPublication.Parameters.action == "mark_published" &&
      local.shared_publication_states.SharedPublished.Type == "Succeed"
    )
    error_message = "The staged result must go through the trusted publisher before success."
  }
}

run "shared_result_can_report_to_github_without_entering_spot_path" {
  command = plan
  variables {
    enable_shared_worker_fixture  = true
    enable_shared_worker_staging  = true
    local_cache_public_key        = "publisher:AAAA"
    shared_worker_publisher_image = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/nix-publisher@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    github_checks_app_id          = "12345"
    github_checks_key_secret_arn  = "arn:aws:secretsmanager:eu-central-1:123456789012:secret:fixture"
    github_hybrid_recipes = {
      nix-aws-build-infra = {
        commit            = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        attribute         = "checks.x86_64-linux.hybrid-fixture"
        system            = "x86_64-linux"
        profile           = "standard"
        workload          = "throughput"
        project           = "fixture"
        expression_sha256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        store_path        = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-fixture"
        nar_hash          = "sha256-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
        nar_size          = 168
        ttl_seconds       = 360
      }
    }
  }
  assert {
    condition = (
      local.shared_worker_states.SharedEnqueue.ResultPath == "$.shared_worker" &&
      local.shared_publication_states.SharedRecordPublication.Next == "SharedPublishedChoice" &&
      local.shared_publication_states.SharedReportPublished.Parameters["result_path.$"] == "$.shared_worker.store_path" &&
      local.shared_publication_states.SharedReportPublished.Next == "SharedPublished" &&
      local.shared_publication_states.SharedPublishFailed.Next == "SharedFailureChoice" &&
      local.shared_worker_states.SharedReportFailure.Next == "SharedFailChoice" &&
      jsondecode(aws_lambda_function.github_submit["nix-aws-build-infra"].environment[0].variables.HYBRID_RECIPE).project == "fixture"
    )
    error_message = "The shared-worker branch must report verified results and failure status while keeping the original GitHub context."
  }
}

run "offline_closure_checks_cache_before_queueing" {
  command = plan
  variables {
    shared_worker_publisher_memory_mib = 6144
    enable_shared_worker_fixture       = true
    enable_shared_worker_staging       = true
    local_cache_public_key             = "publisher:AAAA"
    shared_worker_publisher_image      = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/nix-publisher@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    github_checks_app_id               = "12345"
    github_checks_key_secret_arn       = "arn:aws:secretsmanager:eu-central-1:123456789012:secret:fixture"
    github_closure_projects = {
      nix-aws-build-infra = {
        project                   = "fixture"
        trusted_hosts             = ["worker-a"]
        public_git_ttl_seconds    = 86400
        public_git_review_seconds = 43200
        public_git_max_attempts   = 1
        public_git_resources = {
          guest_cpus        = 8
          guest_memory_mib  = 49152
          guest_disk_bytes  = 257698037760
          result_disk_bytes = 8589934592
        }
      }
    }
    github_spot_disks = {
      nix-aws-build-infra = { workspace_gib = 180, result_gib = 24, max_ebs_gib = 250 }
    }
  }
  assert {
    condition = (
      one([for choice in jsondecode(aws_sfn_state_machine.build.definition).States.ExecutionPolicy.Choices : choice.Next if try(choice.StringEquals, "") == "shared-closure"]) == "SharedProbeClosureCache" &&
      local.shared_closure_cache_states.SharedClosureCacheChoice.Choices[0].Next == "SharedPublishedChoice" &&
      local.shared_closure_cache_states.SharedClosureCacheChoice.Default == "SharedCacheUnknown" &&
      local.shared_closure_cache_states.SharedClosureCacheChoice.Choices[1].Next == "SharedEnqueue" &&
      local.shared_closure_cache_states.SharedResumeCandidate.Parameters["original_execution_id.$"] == "$.original_execution_id" &&
      local.shared_closure_cache_states.SharedResumeChoice.Default == "SharedResumePublish" &&
      local.shared_closure_cache_states.SharedResumePublish.Next == "SharedResumeRecord" &&
      local.shared_closure_cache_states.SharedResumeRecord.Parameters["execution_id.$"] == "$.original_execution_id" &&
      local.shared_closure_cache_states.SharedResumeRecord.Next == "SharedPublished" &&
      local.shared_closure_cache_states.SharedResumeProbeChoice.Default == "SharedCacheUnknown" &&
      local.shared_publication_states.SharedReportPublished.Parameters["execution_policy.$"] == "$.execution_policy" &&
      aws_apigatewayv2_route.shared_workers["closure-inputs"].route_key == "POST /closure-inputs" &&
      aws_apigatewayv2_route.shared_workers["closure-result"].route_key == "POST /closure-result" &&
      jsondecode(aws_lambda_function.github_submit["nix-aws-build-infra"].environment[0].variables.HYBRID_CLOSURE_POLICY).public_git_resources.result_disk_bytes == 8589934592 &&
      jsondecode(aws_lambda_function.github_submit["nix-aws-build-infra"].environment[0].variables.SPOT_DISK_POLICY).max_ebs_gib == 250 &&
      aws_lambda_function.shared_worker_publisher[0].ephemeral_storage[0].size == 10240 &&
      aws_lambda_function.shared_worker_publisher[0].memory_size == 6144
    )
    error_message = "An approved closure must verify the cache before queueing, report on GitHub, and have bounded transfer and publisher resources."
  }

  assert {
    condition = [
      for statement in jsondecode(aws_iam_role_policy.shared_worker_staging[0].policy).Statement : statement.Resource
      if contains(statement.Action, "s3:ListBucket")
    ] == [aws_s3_bucket.shared_worker_staging[0].arn]
    error_message = "The coordinator needs to list only the staging bucket, so S3 reports a missing upload as 404."
  }
}
