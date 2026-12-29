# The scheduled next-day RHR forecast (docs/track-a/risk-forecast.md). With `risk_forecast` set, `apply` uploads the
# model file to a private bucket of its own and a one-off Fargate task runs `telehealth-cloud wearable predict` once a
# day: it reads the wearable views of the telemetry store and stores the forecast there. The model file must be a
# `risk-model.v2` file (docs/track-a/risk-distribution.md); the command refuses any other.
#
# The model file is derived from the research data, so it is restricted. The team agreed on 2026-12-17 to keep it in
# this bucket for research and demonstration only; this is not a service for real use. Its task role reads that one
# object and nothing else, and the loader's role (wearable.tf) is not widened for it. The state records the object's
# hash, not its content.
# Without `risk_forecast` none of this exists.

locals {
  risk           = var.risk_forecast != null
  risk_model_key = "risk_model.json"

  # The command the schedule runs; run-task.sh runs the same one (output risk_run_task).
  risk_command = local.risk ? concat(
    ["telehealth-cloud", "wearable", "predict"],
    var.risk_forecast.min_history_days == null ? [] : ["--min-history-days", tostring(var.risk_forecast.min_history_days)],
  ) : []
}

resource "aws_s3_bucket" "risk_model" {
  count = local.risk ? 1 : 0

  bucket_prefix = "${var.name}-risk-model-"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "risk_model" {
  count = local.risk ? 1 : 0

  bucket                  = aws_s3_bucket.risk_model[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "risk_model" {
  count = local.risk ? 1 : 0

  bucket = aws_s3_bucket.risk_model[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TlsOnly"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.risk_model[0].arn, "${aws_s3_bucket.risk_model[0].arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.risk_model]
}

resource "aws_s3_object" "risk_model" {
  count = local.risk ? 1 : 0

  bucket      = aws_s3_bucket.risk_model[0].id
  key         = local.risk_model_key
  source      = var.risk_forecast.model_file
  source_hash = filemd5(var.risk_forecast.model_file)

  depends_on = [aws_s3_bucket_policy.risk_model]
}

resource "aws_iam_role" "risk_task" {
  count = local.risk ? 1 : 0

  name               = "${var.name}-risk-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "risk_task" {
  count = local.risk ? 1 : 0

  name = "read-risk-model"
  role = aws_iam_role.risk_task[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = "${aws_s3_bucket.risk_model[0].arn}/${local.risk_model_key}"
    }]
  })
}

resource "aws_ecs_task_definition" "risk" {
  count = local.risk ? 1 : 0

  family                   = "${var.name}-risk"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.risk_task[0].arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name      = "risk"
    image     = local.image
    essential = true
    command   = local.risk_command
    environment = [
      { name = "AWS_DEFAULT_REGION", value = var.region },
      { name = "TELEHEALTH_RISK_MODEL_FILE", value = "s3://${aws_s3_bucket.risk_model[0].id}/${local.risk_model_key}" },
    ]
    # Only the telemetry store: the wearable views it reads and the forecast it stores are there.
    secrets = [{ name = "TELEHEALTH_DATABASE_URL", valueFrom = aws_secretsmanager_secret.generated["database-url"].arn }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.services.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "risk"
      }
    }
  }])
}

resource "aws_iam_role" "risk_scheduler" {
  count = local.risk ? 1 : 0

  name = "${var.name}-risk-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
    }]
  })
}

# It may start this one task definition on this cluster, and hand the two roles to it.
resource "aws_iam_role_policy" "risk_scheduler" {
  count = local.risk ? 1 : 0

  name = "run-risk-task"
  role = aws_iam_role.risk_scheduler[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = ["ecs:RunTask"]
        Resource  = "${aws_ecs_task_definition.risk[0].arn_without_revision}:*"
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.main.arn } }
      },
      {
        Effect    = "Allow"
        Action    = ["iam:PassRole"]
        Resource  = [aws_iam_role.execution.arn, aws_iam_role.risk_task[0].arn]
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
    ]
  })
}

# Once a day. `predict` takes the UTC date as its last origin day and forecasts the seven days up to it, so a run in
# the morning in Taipei (still the day before in UTC) covers the day that just ended and redoes the six before it
# with what has arrived since.
resource "aws_scheduler_schedule" "risk" {
  count = local.risk ? 1 : 0

  name                         = "${var.name}-risk-predict"
  schedule_expression          = var.risk_forecast.schedule
  schedule_expression_timezone = var.risk_forecast.timezone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_ecs_cluster.main.arn
    role_arn = aws_iam_role.risk_scheduler[0].arn

    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.risk[0].arn
      launch_type         = "FARGATE"

      network_configuration {
        subnets          = [aws_subnet.public[0].id]
        security_groups  = [aws_security_group.tasks.id]
        assign_public_ip = true
      }
    }

    retry_policy {
      maximum_retry_attempts       = 2
      maximum_event_age_in_seconds = 3600
    }
  }
}
