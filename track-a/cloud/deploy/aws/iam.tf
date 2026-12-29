data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

# Application services call no AWS API and have no task role. Three exceptions, each with a role of its own: Grafana
# reads CloudWatch (grafana.tf), the Garmin loader reads its receiver stack (wearable.tf), and the one-off `admin`
# task delivers the tokens it issues to Secrets Manager (below).
# The execution role pulls the image, writes logs and injects the secrets named in the task definition, nothing else.
resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "execution_secrets" {
  statement {
    actions = ["secretsmanager:GetSecretValue"]
    resources = concat(
      [for secret in aws_secretsmanager_secret.generated : secret.arn],
      [for secret in aws_secretsmanager_secret.ca : secret.arn],
    )
  }
}

resource "aws_iam_role_policy" "execution_secrets" {
  name   = "read-secrets"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution_secrets.json
}

# The one-off `admin` task issues claim and Query API tokens. Printing them would put them in CloudWatch Logs, so it
# writes each into a new secret under one prefix instead; the operator reads the secret with their own credentials
# and deletes it. The role can create secrets there and nothing else: it cannot read, overwrite or delete any secret,
# its own or another's, so a compromised task cannot recover a token it issued earlier.
resource "aws_iam_role" "admin" {
  name               = "${var.name}-admin"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "admin_issued_secrets" {
  statement {
    sid       = "CreateIssuedSecrets"
    actions   = ["secretsmanager:CreateSecret"]
    resources = [local.issued_secret_arn_pattern]
  }
}

resource "aws_iam_role_policy" "admin_issued_secrets" {
  name   = "create-issued-secrets"
  role   = aws_iam_role.admin.id
  policy = data.aws_iam_policy_document.admin_issued_secrets.json
}

# The telemetry host reads its own password and can be reached through Session Manager (no SSH port is open).
resource "aws_iam_role" "telemetry" {
  name               = "${var.name}-telemetry-host"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "telemetry_ssm" {
  role       = aws_iam_role.telemetry.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

data "aws_iam_policy_document" "telemetry_secret" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.generated["telemetry-db-password"].arn]
  }
}

resource "aws_iam_role_policy" "telemetry_secret" {
  name   = "read-password"
  role   = aws_iam_role.telemetry.id
  policy = data.aws_iam_policy_document.telemetry_secret.json
}

resource "aws_iam_instance_profile" "telemetry" {
  name = "${var.name}-telemetry-host"
  role = aws_iam_role.telemetry.name
}
