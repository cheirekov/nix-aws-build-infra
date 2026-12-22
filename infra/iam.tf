resource "aws_kms_key" "runner_config" {
  description             = "Encrypt one-time runner registration parameters"
  deletion_window_in_days = 7
  enable_key_rotation     = true
}

resource "aws_kms_alias" "runner_config" {
  name          = "alias/${var.project_name}-runner-config"
  target_key_id = aws_kms_key.runner_config.key_id
}

resource "aws_iam_openid_connect_provider" "github_actions" {
  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = [data.tls_certificate.github_actions.certificates[0].sha1_fingerprint]
}

data "aws_iam_policy_document" "github_assume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    effect  = "Allow"

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github_actions.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "ForAnyValue:StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values = [
        for repository, repository_id in var.allowed_repositories :
        "repo:${var.github_owner}@${var.github_owner_id}/${repository}@${repository_id}:environment:${var.github_environment}"
      ]
    }
  }
}

resource "aws_iam_role" "github_provisioner" {
  name               = "${var.project_name}-github-provisioner"
  assume_role_policy = data.aws_iam_policy_document.github_assume.json
}

resource "aws_iam_role" "runner" {
  name = "${var.project_name}-runner"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_instance_profile" "runner" {
  name = "${var.project_name}-runner"
  role = aws_iam_role.runner.name
}

resource "aws_iam_role" "local_runner" {
  name = "${var.project_name}-local-runner"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_instance_profile" "local_runner" {
  name = "${var.project_name}-local-runner"
  role = aws_iam_role.local_runner.name
}

data "aws_iam_policy_document" "github_provisioner" {
  statement {
    sid = "ManageEphemeralFleet"
    actions = [
      "ec2:CreateFleet",
      "ec2:CreateLaunchTemplate",
      "ec2:CreateTags",
      "ec2:DeleteFleets",
      "ec2:DeleteLaunchTemplate",
      "ec2:DescribeFleetInstances",
      "ec2:DescribeFleets",
      "ec2:DescribeImages",
      "ec2:DescribeInstances",
      "ec2:DescribeInstanceStatus",
      "ec2:DescribeLaunchTemplates",
      "ec2:DescribeLaunchTemplateVersions",
      "ec2:DescribeSpotPriceHistory",
      "ec2:RunInstances",
      "ec2:TerminateInstances",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "PassRunnerRole"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.runner.arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ec2.amazonaws.com"]
    }
  }

  statement {
    sid = "ManageOneTimeRunnerParameters"
    actions = [
      "ssm:DeleteParameter",
      "ssm:GetParameter",
      "ssm:PutParameter",
    ]
    resources = [
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/runs/*",
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/sessions/*",
    ]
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
    sid       = "EncryptRunnerConfiguration"
    actions   = ["kms:Encrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.runner_config.arn]
  }

  statement {
    sid = "CoordinateGlobalBuildLease"
    actions = [
      "dynamodb:DeleteItem",
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
    ]
    resources = [aws_dynamodb_table.build_lock.arn]
  }
}

resource "aws_iam_role_policy" "github_provisioner" {
  name   = "${var.project_name}-provisioner"
  role   = aws_iam_role.github_provisioner.id
  policy = data.aws_iam_policy_document.github_provisioner.json
}

data "aws_iam_policy_document" "runner" {
  statement {
    sid     = "ReadRunConfiguration"
    actions = ["ssm:GetParameter", "ssm:DeleteParameter", "ssm:PutParameter"]
    resources = [
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/runs/*",
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/sessions/*",
    ]
  }

  statement {
    sid       = "DecryptRunConfiguration"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.runner_config.arn]
  }

  statement {
    sid       = "ReadCacheConfiguration"
    actions   = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = ["arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/config/*"]
  }

  statement {
    sid       = "ReadSigningKey"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.cache_signing_key.arn]
  }

  statement {
    sid = "WriteBinaryCache"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:GetObject",
      "s3:PutObject",
    ]
    resources = ["${aws_s3_bucket.cache.arn}/*"]
  }

  statement {
    sid       = "InspectBinaryCache"
    actions   = ["s3:GetBucketLocation", "s3:ListBucket"]
    resources = [aws_s3_bucket.cache.arn]
  }

  statement {
    sid = "PublishRunnerLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:DescribeLogStreams",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.runners.arn}:*"]
  }
}

resource "aws_iam_role_policy" "runner" {
  name   = "${var.project_name}-runner"
  role   = aws_iam_role.runner.id
  policy = data.aws_iam_policy_document.runner.json
}

resource "aws_iam_role_policy_attachment" "runner_ssm" {
  role       = aws_iam_role.runner.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

data "aws_iam_policy_document" "local_runner" {
  statement {
    sid     = "ReadLocalSessionConfiguration"
    actions = ["ssm:GetParameter", "ssm:DeleteParameter", "ssm:PutParameter"]
    resources = [
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/sessions/*",
    ]
  }
  statement {
    sid     = "ReadWriteJobParameters"
    actions = ["ssm:GetParameter", "ssm:PutParameter"]
    resources = [
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/jobs/*",
    ]
  }

  statement {
    sid       = "ReadCacheConfiguration"
    actions   = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = ["arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/config/*"]
  }

  statement {
    sid       = "DecryptLocalSessionConfiguration"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.runner_config.arn]
  }

  statement {
    sid       = "ReadOnlyLocalSigningKey"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.cache_local_signing_key.arn]
  }

  statement {
    sid = "WriteBinaryCacheWithoutDelete"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:GetObject",
      "s3:PutObject",
    ]
    resources = ["${aws_s3_bucket.cache.arn}/*"]
  }

  statement {
    sid       = "InspectBinaryCache"
    actions   = ["s3:GetBucketLocation", "s3:ListBucket"]
    resources = [aws_s3_bucket.cache.arn]
  }

  statement {
    sid = "PublishRunnerLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:DescribeLogStreams",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.runners.arn}:*"]
  }
}

resource "aws_iam_role_policy" "local_runner" {
  name   = "${var.project_name}-local-runner"
  role   = aws_iam_role.local_runner.id
  policy = data.aws_iam_policy_document.local_runner.json
}

resource "aws_iam_role_policy_attachment" "local_runner_ssm" {
  role       = aws_iam_role.local_runner.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

# This document is handed to the organization IAM Identity Center
# administrator. OpenTofu deliberately does not create or assign the central
# permission set from this member account.
data "aws_iam_policy_document" "local_operator" {
  statement {
    sid = "LaunchAndInspectEphemeralBuilders"
    actions = [
      "ec2:CreateFleet",
      "ec2:CreateLaunchTemplate",
      "ec2:DescribeFleetInstances",
      "ec2:DescribeFleets",
      "ec2:DescribeImages",
      "ec2:DescribeInstances",
      "ec2:DescribeInstanceStatus",
      "ec2:DescribeLaunchTemplates",
      "ec2:DescribeLaunchTemplateVersions",
      "ec2:DescribeSpotPriceHistory",
      "ec2:RunInstances",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "TagOnlyDuringBuilderCreation"
    actions   = ["ec2:CreateTags"]
    resources = ["arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:*/*"]

    condition {
      test     = "ForAnyValue:StringEquals"
      variable = "ec2:CreateAction"
      values   = ["CreateFleet", "CreateLaunchTemplate", "RunInstances"]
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
    sid = "ManageLocalSessionParameters"
    actions = [
      "ssm:DeleteParameter",
      "ssm:GetParameter",
      "ssm:PutParameter",
    ]
    resources = ["arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/sessions/*"]
  }
  statement {
    sid = "SubmitAndInspectBuildJobs"
    actions = [
      "states:DescribeExecution",
      "states:GetExecutionHistory",
      "states:StartExecution",
    ]
    resources = [
      aws_sfn_state_machine.build.arn,
      "arn:${data.aws_partition.current.partition}:states:${var.aws_region}:${data.aws_caller_identity.current.account_id}:execution:${var.project_name}-build:*",
    ]
  }
  statement {
    sid = "ManageBuildJobParameters"
    actions = [
      "ssm:DeleteParameter",
      "ssm:GetParameter",
      "ssm:PutParameter",
    ]
    resources = ["arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/jobs/*"]
  }

  statement {
    sid     = "ReadNixBuilderConfiguration"
    actions = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = [
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/ami/*",
      "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${var.project_name}/config/*",
    ]
  }

  statement {
    sid       = "UsePortForwardingOnTaggedBuilder"
    actions   = ["ssm:StartSession"]
    resources = ["arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:instance/*"]

    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/ManagedBy"
      values   = [var.project_name]
    }
  }

  statement {
    sid       = "UseAWSManagedPortForwardingDocument"
    actions   = ["ssm:StartSession"]
    resources = ["arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}::document/AWS-StartPortForwardingSession"]
  }

  statement {
    sid       = "ManageOwnSSMSession"
    actions   = ["ssm:ResumeSession", "ssm:TerminateSession", "ssmmessages:OpenDataChannel"]
    resources = ["arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:session/$${aws:userid}-*"]
  }

  statement {
    sid       = "EncryptLocalBuilderConfiguration"
    actions   = ["kms:Encrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.runner_config.arn]
  }

  statement {
    sid       = "ReadOnlyLocalSigningKey"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.cache_local_signing_key.arn]
  }

  statement {
    sid = "PublishBinaryCacheWithoutDelete"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:GetObject",
      "s3:PutObject",
    ]
    resources = ["${aws_s3_bucket.cache.arn}/*"]
  }

  statement {
    sid       = "InspectDedicatedBinaryCache"
    actions   = ["s3:GetBucketLocation", "s3:ListBucket"]
    resources = [aws_s3_bucket.cache.arn]
  }

  statement {
    sid = "CoordinateAndReadBuildCosts"
    actions = [
      "dynamodb:DeleteItem",
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:Scan",
      "dynamodb:UpdateItem",
    ]
    resources = [aws_dynamodb_table.build_lock.arn]
  }

  statement {
    sid       = "ReadMonthlyBudget"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.budget.arn]
  }
}

data "aws_iam_policy_document" "github_image_assume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    effect  = "Allow"

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github_actions.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_owner}@${var.github_owner_id}/${var.infra_repository_name}@${var.allowed_repositories[var.infra_repository_name]}:environment:${var.github_environment}"]
    }
  }
}

resource "aws_iam_role" "github_image_builder" {
  name               = "${var.project_name}-github-image-builder"
  assume_role_policy = data.aws_iam_policy_document.github_image_assume.json
}

resource "aws_iam_role_policy" "github_image_builder" {
  name = "${var.project_name}-image-builder"
  role = aws_iam_role.github_image_builder.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ec2:AttachVolume",
          "ec2:AuthorizeSecurityGroupIngress",
          "ec2:CopyImage",
          "ec2:CreateImage",
          "ec2:CreateKeyPair",
          "ec2:CreateSecurityGroup",
          "ec2:CreateSnapshot",
          "ec2:CreateTags",
          "ec2:CreateVolume",
          "ec2:DeleteKeyPair",
          "ec2:DeleteSecurityGroup",
          "ec2:DeleteSnapshot",
          "ec2:DeleteVolume",
          "ec2:DeregisterImage",
          "ec2:DescribeImageAttribute",
          "ec2:DescribeImages",
          "ec2:DescribeInstances",
          "ec2:DescribeInstanceStatus",
          "ec2:DescribeRegions",
          "ec2:DescribeSecurityGroups",
          "ec2:DescribeSnapshots",
          "ec2:DescribeSubnets",
          "ec2:DescribeTags",
          "ec2:DescribeVolumes",
          "ec2:DescribeVpcs",
          "ec2:DetachVolume",
          "ec2:GetPasswordData",
          "ec2:ModifyImageAttribute",
          "ec2:ModifyInstanceAttribute",
          "ec2:ModifySnapshotAttribute",
          "ec2:RegisterImage",
          "ec2:RevokeSecurityGroupIngress",
          "ec2:RunInstances",
          "ec2:StopInstances",
          "ec2:TerminateInstances",
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = ["ssm:PutParameter"]
        Resource = concat(
          [aws_ssm_parameter.builder_ami.arn],
          [for parameter in aws_ssm_parameter.builder_amis : parameter.arn],
        )
      },
    ]
  })
}
