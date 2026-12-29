resource "aws_cloudwatch_log_group" "receiver" {
  name              = "/aws/lambda/${var.name}-receiver"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "receiver" {
  name               = "${var.name}-receiver"
  assume_role_policy = local.lambda_assume_role_policy
}

resource "aws_iam_role_policy" "receiver_logs" {
  name = "write-logs"
  role = aws_iam_role.receiver.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.receiver.arn}:*"
    }]
  })
}

# It can put raw objects but not read or list them, read the registry and end or resume periods
# (deregistrations and permission changes), read the push path token, and delete a user's token. It never
# reads or uses an enrolment code, so it cannot enrol anyone new.
resource "aws_iam_role_policy" "receiver_data" {
  name = "storage-registry-and-tokens"
  role = aws_iam_role.receiver.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.raw.arn}/raw/garmin/*"
      },
      {
        # Only the periods of Garmin users: not the enrolment codes or the authorizations in progress.
        Effect    = "Allow"
        Action    = ["dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource  = aws_dynamodb_table.link.arn
        Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["link#garmin_health#*"] } }
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = aws_secretsmanager_secret.push_token.arn
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:DeleteSecret"]
        Resource = local.token_secret_arn
      },
    ]
  })
}

resource "aws_lambda_function" "receiver" {
  function_name    = "${var.name}-receiver"
  role             = aws_iam_role.receiver.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "telehealth_cloud.garmin_receiver.lambda_handler"
  filename         = data.archive_file.functions.output_path
  source_code_hash = data.archive_file.functions.output_base64sha256
  memory_size      = 256
  # Garmin gives up after 30 s; an answer after that is wasted.
  timeout = 25

  environment {
    variables = {
      BUCKET               = aws_s3_bucket.raw.id
      TABLE_NAME           = aws_dynamodb_table.link.name
      TOKEN_SECRET_PREFIX  = local.token_prefix
      PUSH_TOKEN_SECRET_ID = aws_secretsmanager_secret.push_token.arn
      GARMIN_CIDRS         = join(",", var.garmin_cidrs)
      AUTH_CACHE_TTL_S     = tostring(var.auth_cache_ttl_s)
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.receiver.name
  }

  depends_on = [aws_iam_role_policy.receiver_logs]
}

# A body Garmin will resend for a week and the receiver can never accept, a push that was not stored, or
# a receiver that is not configured: the receiver writes the word ALARM for each (garmin_receiver.py).
resource "aws_cloudwatch_log_metric_filter" "alarm" {
  name           = "${var.name}-push-alarm"
  log_group_name = aws_cloudwatch_log_group.receiver.name
  pattern        = "ALARM"

  metric_transformation {
    name          = "PushAlarm"
    namespace     = "Telehealth/Garmin"
    value         = "1"
    default_value = "0"
  }
}

# A push too large for Lambda to take at all (a 6 MB event) never reaches that code: the gateway's own
# 5xx count covers it, and a function that crashes or times out.
resource "aws_cloudwatch_metric_alarm" "gateway_errors" {
  alarm_name          = "${var.name}-gateway-5xx"
  alarm_description   = "The API returned a 5xx: a push Lambda could not take or crashed on; Garmin resends for 7 days, then the data is lost"
  namespace           = "AWS/ApiGateway"
  metric_name         = "5xx"
  dimensions          = { ApiId = aws_apigatewayv2_api.garmin.id }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.alarm_actions
}

resource "aws_cloudwatch_metric_alarm" "push" {
  alarm_name          = "${var.name}-push-alarm"
  alarm_description   = "Garmin pushes the receiver refused or could not store; each is resent for 7 days, then lost"
  namespace           = "Telehealth/Garmin"
  metric_name         = "PushAlarm"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.alarm_actions

  depends_on = [aws_cloudwatch_log_metric_filter.alarm]
}
