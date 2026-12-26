# The weekly drift check only compares AWS with the recorded state, so it gets a
# role that can read configuration and change nothing. That lets it run without
# a reviewer: jobs in the protected environment wait for approval and expire.
data "aws_iam_policy_document" "drift_assume_role" {
  statement {
    sid     = "AllowScheduledChecksFromMain"
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github_actions.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${local.github_oidc_host}:aud"
      values   = ["sts.amazonaws.com"]
    }

    # Only code already on main can use this role, never a pull request.
    condition {
      test     = "StringEquals"
      variable = "${local.github_oidc_host}:sub"
      values   = ["repo:${var.github_repository}:ref:refs/heads/main"]
    }
  }
}

data "aws_iam_policy_document" "drift" {
  statement {
    sid       = "DecryptStateAndConfiguration"
    effect    = "Allow"
    actions   = ["kms:Decrypt"]
    resources = [var.project_kms_key_arn, var.state_kms_key_arn]
  }

  # ReadOnlyAccess also covers data. Terraform needs only its own objects.
  statement {
    sid           = "DenyReadingCustomerFiles"
    effect        = "Deny"
    actions       = ["s3:GetObject", "s3:GetObjectVersion"]
    not_resources = concat([local.state_bucket_object_arn], var.managed_object_arns)
  }

  statement {
    sid    = "DenyReadingLogsAndQueryResults"
    effect = "Deny"
    actions = [
      "athena:GetQueryResults",
      "athena:GetQueryResultsStream",
      "logs:FilterLogEvents",
      "logs:GetLogEvents",
      "logs:GetLogRecord",
      "logs:GetQueryResults",
      "logs:StartLiveTail",
      "logs:StartQuery",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role" "drift" {
  name                 = "${var.role_name}-drift"
  description          = "Read-only role for the scheduled Terraform drift check of ${var.github_repository}."
  assume_role_policy   = data.aws_iam_policy_document.drift_assume_role.json
  max_session_duration = 3600
  tags = merge(var.tags, {
    Name    = "${var.role_name}-drift"
    Service = "github-actions-drift"
  })
}

resource "aws_iam_role_policy" "drift" {
  name   = "drift-check"
  role   = aws_iam_role.drift.id
  policy = data.aws_iam_policy_document.drift.json
}

resource "aws_iam_role_policy_attachment" "drift_read_only" {
  role       = aws_iam_role.drift.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/ReadOnlyAccess"
}
