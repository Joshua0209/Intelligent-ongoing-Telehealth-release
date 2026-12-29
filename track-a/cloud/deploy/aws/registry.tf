resource "aws_ecr_repository" "cloud" {
  name                 = "${var.name}-cloud"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "cloud" {
  repository = aws_ecr_repository.cloud.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the ten newest images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

resource "aws_ecr_repository" "grafana" {
  name                 = "${var.name}-grafana"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "grafana" {
  repository = aws_ecr_repository.grafana.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the ten newest images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "services" {
  name              = "/${var.name}"
  retention_in_days = var.log_retention_days
}

# Output of the one-off `migrate` and `admin` tasks. Tokens are delivered to Secrets Manager and never printed, but this
# group is still kept apart from the service logs that Grafana's role may read.
resource "aws_cloudwatch_log_group" "admin" {
  name              = "/${var.name}-admin"
  retention_in_days = var.log_retention_days
}
