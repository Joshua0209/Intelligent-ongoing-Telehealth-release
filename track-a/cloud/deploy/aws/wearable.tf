# The loader of the Garmin wearable data (docs/track-a/garmin-design.md, 2.2 and 2.8), for the receiver stack
# in deploy/garmin. With `garmin` set, a one-off Fargate task of this cluster runs `telehealth-cloud wearable
# load` every hour (raw objects in S3 into the telemetry store) and `wearable refresh-tokens` every day. The
# receiver stack is in the same region (variables.tf rejects another): the task reaches its bucket, table
# and secrets over the public AWS endpoints, without cross-region traffic.
# Without `garmin` none of this exists, and the receiver's objects wait in S3 for 30 days.

locals {
  wearable = var.garmin != null

  wearable_environment = local.wearable ? {
    AWS_DEFAULT_REGION                   = var.region
    TELEHEALTH_WEARABLE_TABLE            = var.garmin.table_name
    TELEHEALTH_WEARABLE_BUCKET           = var.garmin.bucket
    TELEHEALTH_WEARABLE_TOKEN_PREFIX     = var.garmin.token_prefix
    TELEHEALTH_WEARABLE_CLIENT_SECRET_ID = var.garmin.client_secret_arn
  } : {}

  wearable_schedules = local.wearable ? {
    load           = { expression = var.wearable_load_schedule, command = ["telehealth-cloud", "wearable", "load"] }
    refresh-tokens = { expression = var.wearable_refresh_schedule, command = ["telehealth-cloud", "wearable", "refresh-tokens"] }
  } : {}
}

# The task role: the loader reads and (for a withdrawal) deletes raw objects, reads the registry and ends
# periods, and keeps the stored tokens. It runs no other service's code and the other tasks get none of this.
resource "aws_iam_role" "wearable_task" {
  count = local.wearable ? 1 : 0

  name               = "${var.name}-wearable-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "wearable_task" {
  count = local.wearable ? 1 : 0

  name = "garmin-stack"
  role = aws_iam_role.wearable_task[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:DeleteObject"]
        Resource = "${var.garmin.bucket_arn}/raw/garmin/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = var.garmin.bucket_arn
      },
      {
        Effect   = "Allow"
        Action   = ["dynamodb:Scan", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource = var.garmin.table_arn
      },
      {
        # A withdrawal revokes the participant's unused enrolment codes. Nothing else in the table is deleted here.
        Effect    = "Allow"
        Action    = ["dynamodb:DeleteItem"]
        Resource  = var.garmin.table_arn
        Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["code#*"] } }
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = var.garmin.client_secret_arn
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue", "secretsmanager:CreateSecret", "secretsmanager:PutSecretValue", "secretsmanager:DeleteSecret"]
        Resource = var.garmin.token_secret_arn
      },
      {
        # ListSecrets takes no resource: the refresher finds the tokens by their name prefix.
        Effect   = "Allow"
        Action   = ["secretsmanager:ListSecrets"]
        Resource = "*"
      },
    ]
  })
}

resource "aws_ecs_task_definition" "wearable" {
  count = local.wearable ? 1 : 0

  family                   = "${var.name}-wearable"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.wearable_task[0].arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name      = "wearable"
    image     = local.image
    essential = true
    command   = ["telehealth-cloud", "wearable", "load"]
    environment = [
      for name, value in local.wearable_environment : { name = name, value = value }
    ]
    # Only the telemetry store: the wearable tables live there, and the control store is not opened.
    secrets = [{ name = "TELEHEALTH_DATABASE_URL", valueFrom = aws_secretsmanager_secret.generated["database-url"].arn }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.services.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "wearable"
      }
    }
  }])
}

resource "aws_iam_role" "wearable_scheduler" {
  count = local.wearable ? 1 : 0

  name = "${var.name}-wearable-scheduler"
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
resource "aws_iam_role_policy" "wearable_scheduler" {
  count = local.wearable ? 1 : 0

  name = "run-wearable-task"
  role = aws_iam_role.wearable_scheduler[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = ["ecs:RunTask"]
        Resource  = "${aws_ecs_task_definition.wearable[0].arn_without_revision}:*"
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.main.arn } }
      },
      {
        Effect    = "Allow"
        Action    = ["iam:PassRole"]
        Resource  = [aws_iam_role.execution.arn, aws_iam_role.wearable_task[0].arn]
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
    ]
  })
}

resource "aws_scheduler_schedule" "wearable" {
  for_each = local.wearable_schedules

  name                = "${var.name}-wearable-${each.key}"
  schedule_expression = each.value.expression

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_ecs_cluster.main.arn
    role_arn = aws_iam_role.wearable_scheduler[0].arn

    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.wearable[0].arn
      launch_type         = "FARGATE"

      network_configuration {
        subnets          = [aws_subnet.public[0].id]
        security_groups  = [aws_security_group.tasks.id]
        assign_public_ip = true
      }
    }

    input = jsonencode({
      containerOverrides = [{ name = "wearable", command = each.value.command }]
    })

    retry_policy {
      maximum_retry_attempts       = 2
      maximum_event_age_in_seconds = 3600
    }
  }
}

# The loader writes the word ALARM for what it must not let pass silently: a record or object it cannot use,
# two versions of one record that differ, a token it cannot renew. The services never write that word.
resource "aws_cloudwatch_log_metric_filter" "wearable_alarm" {
  count = local.wearable ? 1 : 0

  name           = "${var.name}-wearable-alarm"
  log_group_name = aws_cloudwatch_log_group.services.name
  pattern        = "ALARM"

  metric_transformation {
    name          = "WearableAlarm"
    namespace     = "Telehealth/Garmin"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "wearable" {
  count = local.wearable ? 1 : 0

  alarm_name          = "${var.name}-wearable-alarm"
  alarm_description   = "The Garmin loader refused a record, found conflicting versions or could not renew a token"
  namespace           = "Telehealth/Garmin"
  metric_name         = "WearableAlarm"
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.wearable_alarm_actions

  depends_on = [aws_cloudwatch_log_metric_filter.wearable_alarm]
}
