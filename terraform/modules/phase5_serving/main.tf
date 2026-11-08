data "aws_region" "current" {}

locals {
  schema_hash = sha256(join("", [for file in ["schema.sql", "indexes.sql", "constraints.sql"] : filesha256("${path.module}/../../../database/${file}")]))
}

# ---------------------------------------------------------------------------
# Networking — Aurora stays private; the loader reaches it via the Data API.
# ---------------------------------------------------------------------------
resource "aws_vpc" "this" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = merge(var.tags, { Name = "${var.name_prefix}-phase5-vpc" })
}

resource "aws_default_security_group" "this" {
  vpc_id = aws_vpc.this.id
  tags   = merge(var.tags, { Name = "${var.name_prefix}-phase5-default" })
}

data "aws_iam_policy_document" "vpc_flow_logs_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["vpc-flow-logs.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "vpc_flow_logs" {
  name               = "${var.name_prefix}-phase5-vpc-flow-logs"
  assume_role_policy = data.aws_iam_policy_document.vpc_flow_logs_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "vpc_flow_logs" {
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:DescribeLogGroups",
      "logs:DescribeLogStreams",
      "logs:PutLogEvents",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "vpc_flow_logs" {
  name   = "${var.name_prefix}-phase5-vpc-flow-logs"
  role   = aws_iam_role.vpc_flow_logs.id
  policy = data.aws_iam_policy_document.vpc_flow_logs.json
}

resource "aws_cloudwatch_log_group" "vpc_flow_logs" {
  name              = "/aws/vpc/${var.name_prefix}-phase5"
  retention_in_days = var.loader_log_retention_days
  kms_key_id        = var.kms_key_arn
  tags              = var.tags
}

resource "aws_flow_log" "this" {
  iam_role_arn         = aws_iam_role.vpc_flow_logs.arn
  log_destination      = aws_cloudwatch_log_group.vpc_flow_logs.arn
  log_destination_type = "cloud-watch-logs"
  traffic_type         = "ALL"
  vpc_id               = aws_vpc.this.id

  depends_on = [aws_iam_role_policy.vpc_flow_logs]
}

resource "aws_subnet" "private" {
  count                = length(var.subnet_cidrs)
  vpc_id               = aws_vpc.this.id
  cidr_block           = var.subnet_cidrs[count.index]
  availability_zone_id = var.subnet_zone_ids[count.index]

  lifecycle {
    precondition {
      condition     = length(var.subnet_zone_ids) == length(var.subnet_cidrs) && length(distinct(var.subnet_zone_ids)) == length(var.subnet_cidrs)
      error_message = "Provide one distinct Availability Zone ID per private subnet CIDR, in the same order."
    }
  }

  tags = merge(var.tags, {
    Name = "${var.name_prefix}-phase5-private-${count.index + 1}"
  })
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.this.id
  tags   = merge(var.tags, { Name = "${var.name_prefix}-phase5-private" })
}

resource "aws_route_table_association" "private" {
  count          = length(aws_subnet.private)
  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private.id
}

# -- Security groups --------------------------------------------------------
resource "aws_security_group" "aurora" {
  name        = "${var.name_prefix}-phase5-aurora"
  description = "Aurora PostgreSQL cluster; accepts 5432 from the loader only."
  vpc_id      = aws_vpc.this.id
  tags        = merge(var.tags, { Name = "${var.name_prefix}-phase5-aurora" })
}

# -- VPC endpoints (avoid NAT/internet) -------------------------------------
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.this.id
  service_name      = "com.amazonaws.${data.aws_region.current.name}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.private.id]
  tags              = merge(var.tags, { Name = "${var.name_prefix}-phase5-s3" })
}

# ---------------------------------------------------------------------------
# Aurora PostgreSQL Serverless v2
# ---------------------------------------------------------------------------
resource "aws_db_subnet_group" "aurora" {
  name       = "${var.name_prefix}-phase5-aurora"
  subnet_ids = aws_subnet.private[*].id
  tags       = var.tags
}

resource "aws_rds_cluster" "this" {
  #checkov:skip=CKV2_AWS_27:Query logging via Performance Insights/pgaudit is a follow-up hardening item tracked in docs; PostgreSQL logs are already exported.
  #checkov:skip=CKV2_AWS_8:Aurora's encrypted seven-day point-in-time recovery avoids duplicate AWS Backup cost in dev.
  cluster_identifier                  = "${var.name_prefix}-phase5"
  engine                              = "aurora-postgresql"
  engine_version                      = var.db_engine_version
  database_name                       = var.db_name
  master_username                     = var.db_master_username
  manage_master_user_password         = true
  master_user_secret_kms_key_id       = var.kms_key_arn
  db_subnet_group_name                = aws_db_subnet_group.aurora.name
  vpc_security_group_ids              = [aws_security_group.aurora.id]
  storage_encrypted                   = true
  kms_key_id                          = var.kms_key_arn
  backup_retention_period             = var.db_backup_retention_days
  copy_tags_to_snapshot               = true
  deletion_protection                 = var.db_deletion_protection
  iam_database_authentication_enabled = true
  enabled_cloudwatch_logs_exports     = ["postgresql"]
  skip_final_snapshot                 = var.db_skip_final_snapshot
  final_snapshot_identifier           = var.db_skip_final_snapshot ? null : "${var.name_prefix}-phase5-final"

  enable_http_endpoint = true

  serverlessv2_scaling_configuration {
    min_capacity = var.serverless_min_acu
    max_capacity = var.serverless_max_acu
    # min_capacity 0 lets the cluster pause entirely when idle. Without this the
    # floor of 0.5 ACU bills continuously, about $45/month for an idle demo.
    seconds_until_auto_pause = var.serverless_min_acu == 0 ? var.seconds_until_auto_pause : null
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-phase5" })
}

data "aws_iam_policy_document" "rds_monitoring_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["monitoring.rds.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "rds_monitoring" {
  name               = "${var.name_prefix}-phase5-rds-monitoring"
  assume_role_policy = data.aws_iam_policy_document.rds_monitoring_assume_role.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "rds_monitoring" {
  role       = aws_iam_role.rds_monitoring.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"
}

resource "aws_rds_cluster_instance" "this" {
  identifier                      = "${var.name_prefix}-phase5-1"
  cluster_identifier              = aws_rds_cluster.this.id
  instance_class                  = "db.serverless"
  engine                          = aws_rds_cluster.this.engine
  engine_version                  = aws_rds_cluster.this.engine_version
  db_subnet_group_name            = aws_db_subnet_group.aurora.name
  publicly_accessible             = false
  auto_minor_version_upgrade      = true
  monitoring_interval             = 60
  monitoring_role_arn             = aws_iam_role.rds_monitoring.arn
  performance_insights_enabled    = true
  performance_insights_kms_key_id = var.kms_key_arn
  tags                            = var.tags

  depends_on = [aws_iam_role_policy_attachment.rds_monitoring]
}

# ---------------------------------------------------------------------------
# Loader Lambda + scoped Data API access
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "lambda_data_plane" {
  statement {
    sid       = "ReadCuratedAndMetadata"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${var.curated_bucket_arn}/*", "${var.metadata_bucket_arn}/serving/batches/*"]
  }

  statement {
    sid = "LoadThroughDataApi"
    actions = [
      "rds-data:BeginTransaction",
      "rds-data:BatchExecuteStatement",
      "rds-data:ExecuteStatement",
      "rds-data:CommitTransaction",
      "rds-data:RollbackTransaction",
    ]
    resources = [aws_rds_cluster.this.arn]
  }

  statement {
    sid       = "ReadDatabaseSecret"
    effect    = "Allow"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_rds_cluster.this.master_user_secret[0].secret_arn]
  }

  statement {
    sid       = "UseCustomerManagedKey"
    effect    = "Allow"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey", "kms:DescribeKey"]
    resources = [var.kms_key_arn]
  }

  statement {
    sid       = "PublishAlerts"
    effect    = "Allow"
    actions   = ["sns:Publish"]
    resources = [var.alert_topic_arn]
  }

  statement {
    sid       = "DeadLetterDelivery"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.loader_dlq.arn]
  }
}

resource "aws_iam_role" "lambda" {
  name               = var.loader_role_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "basic_execution" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy_attachment" "xray_write" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

resource "aws_iam_role_policy" "data_plane" {
  name   = var.loader_inline_policy_name
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda_data_plane.json
}

resource "aws_sqs_queue" "loader_dlq" {
  name                              = "${var.loader_function_name}-async-dlq"
  kms_master_key_id                 = var.kms_key_arn
  kms_data_key_reuse_period_seconds = 300
  message_retention_seconds         = var.dlq_message_retention_seconds
  receive_wait_time_seconds         = 20
  tags                              = var.tags
}

data "aws_iam_policy_document" "loader_dlq" {
  statement {
    sid       = "AllowEventBridgeFailureDelivery"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.loader_dlq.arn]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.curated_objects.arn]
    }
  }
}

resource "aws_sqs_queue_policy" "loader_dlq" {
  queue_url = aws_sqs_queue.loader_dlq.id
  policy    = data.aws_iam_policy_document.loader_dlq.json
}

resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${var.loader_function_name}"
  retention_in_days = var.loader_log_retention_days
  kms_key_id        = var.kms_key_arn
  tags              = var.tags
}

# Upload the loader package to S3 for Lambda deployment (supports up to 250 MiB)
resource "aws_s3_object" "loader_package" {
  bucket = var.curated_bucket_name
  key    = "lambda-packages/database-loader-${filebase64sha256(var.loader_package_path)}.zip"
  source = var.loader_package_path
  tags   = var.tags
}

resource "aws_lambda_function" "loader" {
  #checkov:skip=CKV_AWS_117: The Data API and S3 provide IAM-authenticated access without placing the loader in the database VPC.
  #checkov:skip=CKV_AWS_272:Code signing is deferred until CI signs release artifacts; CI builds packages from tracked source and the deployment role is restricted.
  function_name                  = var.loader_function_name
  description                    = var.loader_description
  role                           = aws_iam_role.lambda.arn
  runtime                        = var.loader_runtime
  handler                        = var.loader_handler
  s3_bucket                      = aws_s3_object.loader_package.bucket
  s3_key                         = aws_s3_object.loader_package.key
  source_code_hash               = filebase64sha256(var.loader_package_path)
  publish                        = false
  timeout                        = var.loader_timeout
  memory_size                    = var.loader_memory_size
  kms_key_arn                    = var.kms_key_arn
  reserved_concurrent_executions = var.loader_reserved_concurrency

  dead_letter_config {
    target_arn = aws_sqs_queue.loader_dlq.arn
  }

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      DB_SECRET_NAME   = aws_rds_cluster.this.master_user_secret[0].secret_arn
      DB_CLUSTER_ARN   = aws_rds_cluster.this.arn
      DB_NAME          = var.db_name
      SNS_TOPIC        = var.alert_topic_arn
      PIPELINE_VERSION = var.pipeline_version
      LOG_LEVEL        = var.log_level
    }
  }

  tags = var.tags

  depends_on = [
    aws_iam_role_policy_attachment.basic_execution,
    aws_iam_role_policy_attachment.xray_write,
    aws_iam_role_policy.data_plane,
    aws_cloudwatch_log_group.lambda,
  ]

  lifecycle {
    ignore_changes = [filename]
  }
}

# Apply idempotent DDL before enabling the load target.
resource "aws_lambda_invocation" "schema_bootstrap" {
  function_name   = aws_lambda_function.loader.function_name
  lifecycle_scope = "CREATE_ONLY"
  input = jsonencode({
    action      = "bootstrap"
    schema_hash = local.schema_hash
  })
  triggers = {
    schema_hash = local.schema_hash
  }

  depends_on = [aws_rds_cluster_instance.this]
}

# ---------------------------------------------------------------------------
# Trigger — Phase 3 signals only after a complete curated batch is written.
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_event_rule" "curated_objects" {
  name        = var.event_rule_name
  description = "Trigger the Phase 5 loader when Glue commits a serving manifest."
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail = {
      bucket = { name = [var.metadata_bucket_name] }
      object = { key = [{ wildcard = "serving/batches/*.json" }] }
    }
  })
  tags = var.tags
}

resource "aws_cloudwatch_event_target" "loader" {
  rule      = aws_cloudwatch_event_rule.curated_objects.name
  target_id = var.event_target_id
  arn       = aws_lambda_function.loader.arn

  dead_letter_config {
    arn = aws_sqs_queue.loader_dlq.arn
  }

  retry_policy {
    maximum_event_age_in_seconds = var.eventbridge_maximum_event_age_in_seconds
    maximum_retry_attempts       = var.eventbridge_maximum_retry_attempts
  }

  depends_on = [aws_lambda_invocation.schema_bootstrap, aws_lambda_permission.allow_eventbridge, aws_sqs_queue_policy.loader_dlq]
}

resource "aws_lambda_permission" "allow_eventbridge" {
  statement_id  = "eventbridge-invoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.loader.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.curated_objects.arn
}

# ---------------------------------------------------------------------------
# Monitoring — log-based metrics, alarms (reuse Phase 4 SNS topic), dashboard
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_log_metric_filter" "records_failed" {
  name           = "${var.name_prefix}-phase5-records-failed"
  log_group_name = aws_cloudwatch_log_group.lambda.name
  pattern        = "{ $.status = \"SUCCESS\" }"

  metric_transformation {
    name      = "RecordsFailed"
    namespace = var.pipeline_metric_namespace
    value     = "$.records_failed"
    dimensions = {
      Environment = "$.stage"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "records_inserted" {
  name           = "${var.name_prefix}-phase5-records-inserted"
  log_group_name = aws_cloudwatch_log_group.lambda.name
  pattern        = "{ $.status = \"SUCCESS\" }"

  metric_transformation {
    name      = "RecordsInserted"
    namespace = var.pipeline_metric_namespace
    value     = "$.records_inserted"
    dimensions = {
      Environment = "$.stage"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "loader_errors" {
  alarm_name          = "${var.name_prefix}-phase5-loader-errors"
  alarm_description   = "The Phase 5 database loader reported one or more errors."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = var.alarm_period_seconds
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alert_topic_arn]
  ok_actions          = [var.alert_topic_arn]
  dimensions          = { FunctionName = var.loader_function_name }
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "loader_duration" {
  alarm_name          = "${var.name_prefix}-phase5-loader-duration"
  alarm_description   = "The Phase 5 loader exceeded its expected run duration."
  namespace           = "AWS/Lambda"
  metric_name         = "Duration"
  statistic           = "Maximum"
  period              = var.alarm_period_seconds
  evaluation_periods  = 1
  threshold           = var.loader_duration_alarm_ms
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alert_topic_arn]
  ok_actions          = [var.alert_topic_arn]
  dimensions          = { FunctionName = var.loader_function_name }
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "loader_dlq_messages" {
  alarm_name          = "${var.name_prefix}-phase5-loader-dlq-messages"
  alarm_description   = "An undeliverable curated-load event landed in the loader DLQ."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  statistic           = "Maximum"
  period              = var.alarm_period_seconds
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alert_topic_arn]
  ok_actions          = [var.alert_topic_arn]
  dimensions          = { QueueName = aws_sqs_queue.loader_dlq.name }
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "excessive_failed_records" {
  alarm_name          = "${var.name_prefix}-phase5-failed-records"
  alarm_description   = "The loader rejected more records than the configured threshold."
  namespace           = var.pipeline_metric_namespace
  metric_name         = "RecordsFailed"
  statistic           = "Sum"
  period              = var.alarm_period_seconds
  evaluation_periods  = 1
  threshold           = var.failed_records_threshold
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alert_topic_arn]
  ok_actions          = [var.alert_topic_arn]
  dimensions          = { Environment = "database_loader" }
  tags                = var.tags
}

resource "aws_cloudwatch_dashboard" "phase5" {
  dashboard_name = "${var.name_prefix}-phase5-serving"
  dashboard_body = jsonencode({
    widgets = [
      {
        type   = "metric"
        x      = 0
        y      = 0
        width  = 12
        height = 6
        properties = {
          title  = "Loader health"
          region = data.aws_region.current.name
          stat   = "Sum"
          period = var.alarm_period_seconds
          metrics = [
            ["AWS/Lambda", "Invocations", "FunctionName", var.loader_function_name],
            [".", "Errors", ".", "."],
            [".", "Throttles", ".", "."],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 0
        width  = 12
        height = 6
        properties = {
          title  = "Loader duration (ms)"
          region = data.aws_region.current.name
          stat   = "Maximum"
          period = var.alarm_period_seconds
          metrics = [
            ["AWS/Lambda", "Duration", "FunctionName", var.loader_function_name],
          ]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 6
        width  = 12
        height = 6
        properties = {
          title  = "Records loaded vs rejected"
          region = data.aws_region.current.name
          stat   = "Sum"
          period = var.alarm_period_seconds
          metrics = [
            [var.pipeline_metric_namespace, "RecordsInserted", "Environment", "database_loader"],
            [".", "RecordsFailed", ".", "."],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 6
        width  = 12
        height = 6
        properties = {
          title  = "Aurora capacity & connections"
          region = data.aws_region.current.name
          period = var.alarm_period_seconds
          metrics = [
            ["AWS/RDS", "ServerlessDatabaseCapacity", "DBClusterIdentifier", aws_rds_cluster.this.cluster_identifier, { stat = "Average" }],
            ["AWS/RDS", "DatabaseConnections", "DBClusterIdentifier", aws_rds_cluster.this.cluster_identifier, { stat = "Maximum" }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 12
        width  = 12
        height = 6
        properties = {
          title  = "Loader dead-letter queue"
          region = data.aws_region.current.name
          stat   = "Maximum"
          period = var.alarm_period_seconds
          metrics = [
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.loader_dlq.name],
          ]
        }
      },
    ]
  })
}
