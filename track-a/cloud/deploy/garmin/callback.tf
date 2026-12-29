locals {
  callback_path = "/garmin/callback"
  connect_path  = "/garmin/connect"
  push_path     = "/garmin/push/{token}"
  redirect_url  = "${aws_apigatewayv2_api.garmin.api_endpoint}${local.callback_path}"

  # Both functions come from one package. Every Lambda module is named garmin_*.py and imports only the
  # standard library, boto3 and its siblings (tests/test_garmin_lambda_package.py checks it); the rest of
  # telehealth_cloud needs packages the Lambda runtime does not have.
  package_dir   = "${path.module}/../../telehealth_cloud"
  package_files = toset(concat(["__init__.py"], tolist(fileset(local.package_dir, "garmin_*.py"))))

  # Each secret's name is the prefix; the suffix Secrets Manager adds to an ARN is matched by the wildcard.
  token_prefix     = "${var.name}/token"
  token_secret_arn = "arn:aws:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:${local.token_prefix}/*"
}

data "aws_caller_identity" "current" {}

data "archive_file" "functions" {
  type        = "zip"
  output_path = "${path.module}/.build/functions.zip"

  dynamic "source" {
    for_each = local.package_files

    content {
      content  = file("${local.package_dir}/${source.value}")
      filename = "telehealth_cloud/${source.value}"
    }
  }
}

locals {
  lambda_assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "callback" {
  name              = "/aws/lambda/${var.name}-callback"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "callback" {
  name               = "${var.name}-callback"
  assume_role_policy = local.lambda_assume_role_policy
}

# Only its own log group, which Terraform creates with a retention: the managed basic execution policy
# would also let the function create log groups that keep logs forever.
resource "aws_iam_role_policy" "callback_logs" {
  name = "write-logs"
  role = aws_iam_role.callback.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.callback.arn}:*"
    }]
  })
}

# The consent flow reads and writes the registry and keeps the tokens it receives. It cannot read a token back.
resource "aws_iam_role_policy" "callback_data" {
  name = "registry-and-tokens"
  role = aws_iam_role.callback.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query"]
        Resource = aws_dynamodb_table.link.arn
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = aws_secretsmanager_secret.client.arn
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:CreateSecret", "secretsmanager:PutSecretValue"]
        Resource = local.token_secret_arn
      },
    ]
  })
}

resource "aws_lambda_function" "callback" {
  function_name    = "${var.name}-callback"
  role             = aws_iam_role.callback.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "telehealth_cloud.garmin_callback.lambda_handler"
  filename         = data.archive_file.functions.output_path
  source_code_hash = data.archive_file.functions.output_base64sha256
  memory_size      = 128
  # Garmin's token, user id and permissions calls each wait up to 8 s; the API integration allows 30 s.
  timeout = 28

  environment {
    variables = {
      TABLE_NAME          = aws_dynamodb_table.link.name
      TOKEN_SECRET_PREFIX = local.token_prefix
      CLIENT_SECRET_ID    = aws_secretsmanager_secret.client.arn
      REDIRECT_URI        = local.redirect_url
      PRIVACY_POLICY_URL  = var.privacy_policy_url
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.callback.name
  }

  depends_on = [aws_iam_role_policy.callback_logs]
}
