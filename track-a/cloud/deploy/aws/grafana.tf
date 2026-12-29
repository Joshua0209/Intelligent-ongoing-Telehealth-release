# Grafana for people: a browser anywhere reaches it at the CloudFront default domain (https://dxxxx.cloudfront.net,
# a valid public certificate, no domain of ours needed).
#
#   browser --HTTPS--> CloudFront --VPC origin--> internal ALB (private subnets) --> Grafana task --> both stores
#
# The load balancer has no public address: CloudFront reaches it through a service-managed network interface
# in the VPC, so the only way in is the Grafana login. The devices' ALB (alb.tf) with its mTLS listeners and the
# Query API listener is untouched.
#
# The image is ours (../../grafana/Dockerfile, pushed by push-image.sh): dashboards and data sources are baked in
# and provisioned from files at start, so a restart loses nothing that matters. Grafana's own state (sessions,
# preferences) stays on the task's disk, so there is one task and a rollout stops the old one first. It reads both
# stores as the read-only `telehealth_reader` role (migrations 006 and 005): what that role cannot read, no Grafana
# user can.

locals {
  grafana_port  = 3000
  grafana_url   = "https://${aws_cloudfront_distribution.grafana.domain_name}"
  grafana_image = "${aws_ecr_repository.grafana.repository_url}:${var.image_tag}"

  # What differs from the image's compose defaults (the Dockerfile's ENV). The admin and reader passwords come from
  # Secrets Manager, never from here.
  grafana_environment = {
    GF_PATHS_PROVISIONING                = "/etc/grafana/provisioning-aws"
    GF_SERVER_ROOT_URL                   = "${local.grafana_url}/"
    GF_SECURITY_COOKIE_SECURE            = "true"
    TELEHEALTH_GRAFANA_TELEMETRY_HOST    = "${local.telemetry_db_host}:5432"
    TELEHEALTH_GRAFANA_TELEMETRY_DB      = "telehealth"
    TELEHEALTH_GRAFANA_TELEMETRY_SSLMODE = "disable" # the telemetry host's PostgreSQL has no TLS; the path is inside the VPC
    TELEHEALTH_GRAFANA_CONTROL_HOST      = "${aws_db_instance.control.address}:5432"
    TELEHEALTH_GRAFANA_CONTROL_DB        = "telehealth_control"
    TELEHEALTH_GRAFANA_CONTROL_SSLMODE   = "require" # RDS refuses clear text
    TELEHEALTH_AWS_REGION                = var.region
  }
}

# Two subnets with no route out: the internal load balancer needs two availability zones and nothing else.
resource "aws_subnet" "private" {
  count = length(local.zones)

  vpc_id            = aws_vpc.main.id
  availability_zone = local.zones[count.index]
  cidr_block        = cidrsubnet(var.vpc_cidr, 8, 10 + count.index)

  tags = { Name = "${var.name}-private-${local.zones[count.index]}" }
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.main.id

  tags = { Name = "${var.name}-private" }
}

resource "aws_route_table_association" "private" {
  count = length(aws_subnet.private)

  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private.id
}

data "aws_ec2_managed_prefix_list" "cloudfront" {
  name = "com.amazonaws.global.cloudfront.origin-facing"
}

resource "aws_security_group" "grafana_alb" {
  name        = "${var.name}-grafana-alb"
  description = "Internal load balancer in front of Grafana"
  vpc_id      = aws_vpc.main.id
}

# CloudFront's origin-facing ranges are the documented way to admit a VPC origin; the load balancer has no
# public address, so these ranges can only be reached from inside the VPC anyway.
resource "aws_vpc_security_group_ingress_rule" "grafana_alb_from_cloudfront" {
  security_group_id = aws_security_group.grafana_alb.id
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
  prefix_list_id    = data.aws_ec2_managed_prefix_list.cloudfront.id
}

resource "aws_vpc_security_group_egress_rule" "grafana_alb_to_grafana" {
  security_group_id            = aws_security_group.grafana_alb.id
  ip_protocol                  = "tcp"
  from_port                    = local.grafana_port
  to_port                      = local.grafana_port
  referenced_security_group_id = aws_security_group.grafana.id
}

# Grafana takes a public address only to reach ECR, Secrets Manager and CloudWatch (there is no NAT gateway), and
# admits nothing from the internet. It talks out on 443 and to the two stores, nowhere else.
resource "aws_security_group" "grafana" {
  name        = "${var.name}-grafana"
  description = "Grafana task"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "grafana_from_alb" {
  security_group_id            = aws_security_group.grafana.id
  ip_protocol                  = "tcp"
  from_port                    = local.grafana_port
  to_port                      = local.grafana_port
  referenced_security_group_id = aws_security_group.grafana_alb.id
}

resource "aws_vpc_security_group_egress_rule" "grafana_https" {
  security_group_id = aws_security_group.grafana.id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "grafana_to_telemetry_db" {
  security_group_id            = aws_security_group.grafana.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.telemetry_db.id
}

resource "aws_vpc_security_group_egress_rule" "grafana_to_control_db" {
  security_group_id            = aws_security_group.grafana.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.control_db.id
}

resource "aws_vpc_security_group_ingress_rule" "control_db_from_grafana" {
  security_group_id            = aws_security_group.control_db.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.grafana.id
}

resource "aws_vpc_security_group_ingress_rule" "telemetry_db_from_grafana" {
  security_group_id            = aws_security_group.telemetry_db.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.grafana.id
}

resource "aws_lb" "grafana" {
  name                       = "${var.name}-grafana"
  load_balancer_type         = "application"
  internal                   = true
  subnets                    = aws_subnet.private[*].id
  security_groups            = [aws_security_group.grafana_alb.id]
  drop_invalid_header_fields = true
  enable_deletion_protection = false
}

resource "aws_lb_target_group" "grafana" {
  name                 = "${var.name}-grafana"
  vpc_id               = aws_vpc.main.id
  target_type          = "ip"
  protocol             = "HTTP"
  port                 = local.grafana_port
  deregistration_delay = 10

  health_check {
    path                = "/api/health"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

# Plain HTTP on the last hop: it stays inside the VPC, between CloudFront's network interface and the load
# balancer. Viewers always get HTTPS from CloudFront (redirect-to-https below).
resource "aws_lb_listener" "grafana" {
  load_balancer_arn = aws_lb.grafana.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.grafana.arn
  }
}

resource "aws_cloudfront_vpc_origin" "grafana" {
  vpc_origin_endpoint_config {
    name                   = "${var.name}-grafana"
    arn                    = aws_lb.grafana.arn
    http_port              = 80
    https_port             = 443
    origin_protocol_policy = "http-only"

    origin_ssl_protocols {
      items    = ["TLSv1.2"]
      quantity = 1
    }
  }

  depends_on = [aws_lb_listener.grafana]
}

resource "aws_cloudfront_distribution" "grafana" {
  enabled         = true
  comment         = "${var.name} Grafana"
  is_ipv6_enabled = true
  http_version    = "http2and3"
  price_class     = "PriceClass_All"

  origin {
    origin_id   = "grafana"
    domain_name = aws_lb.grafana.dns_name

    vpc_origin_config {
      vpc_origin_id = aws_cloudfront_vpc_origin.grafana.id
    }
  }

  # Nothing is cached: every response is per user. AllViewer forwards the viewer's Host, cookies and query
  # string, so Grafana sees the CloudFront name it is configured with (GF_SERVER_ROOT_URL) and its origin
  # check for logins and live updates passes.
  default_cache_behavior {
    target_origin_id           = "grafana"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad" # Managed-CachingDisabled
    origin_request_policy_id   = "216adef6-5c7f-47e4-b989-5492eafa07d3" # Managed-AllViewer
    response_headers_policy_id = "67f7725c-6f97-4210-82d7-5512b31e9d03" # Managed-SecurityHeadersPolicy (HSTS and friends)
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}

# What the CloudWatch data source may do: read metrics and run Logs Insights on this stack's own service log group
# and the Garmin Lambda log groups. No write action, no other service. The role belongs to the Grafana task only; the
# other services have none. The one-off task group (`/<name>-admin`, the output of `migrate` and `admin`) is left out
# on purpose.
resource "aws_iam_role" "grafana_task" {
  name               = "${var.name}-grafana-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

locals {
  grafana_log_group_arns = [
    aws_cloudwatch_log_group.services.arn,
    "arn:aws:logs:${var.region}:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/${var.name}-garmin-*",
  ]
}

data "aws_iam_policy_document" "grafana_cloudwatch" {
  # Metric reads and the log-group and region listings take no resource, hence "*". The listings return names, never
  # log content; the panel editor and Explore use them to offer a choice.
  statement {
    sid = "ReadMetricsAndList"
    actions = [
      "cloudwatch:ListMetrics",
      "cloudwatch:GetMetricData",
      "cloudwatch:GetMetricStatistics",
      "cloudwatch:DescribeAlarms",
      "cloudwatch:DescribeAlarmsForMetric",
      "cloudwatch:DescribeAlarmHistory",
      "logs:DescribeLogGroups",
      "ec2:DescribeRegions",
    ]
    resources = ["*"]
  }

  # StartQuery and GetQueryResults take the log group, so a query can only be started on, and its results read
  # from, these groups. StopQuery is left out: it takes no resource, and a query that is not stopped ends by itself.
  statement {
    sid = "ReadLogs"
    actions = [
      "logs:StartQuery",
      "logs:GetQueryResults",
      "logs:GetLogGroupFields",
      "logs:DescribeLogStreams",
      "logs:GetLogEvents",
      "logs:FilterLogEvents",
    ]
    resources = concat(local.grafana_log_group_arns, [for arn in local.grafana_log_group_arns : "${arn}:*"])
  }
}

resource "aws_iam_role_policy" "grafana_task" {
  name   = "read-cloudwatch"
  role   = aws_iam_role.grafana_task.id
  policy = data.aws_iam_policy_document.grafana_cloudwatch.json
}

resource "aws_ecs_task_definition" "grafana" {
  family                   = "${var.name}-grafana"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.grafana_cpu
  memory                   = var.grafana_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.grafana_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name      = "grafana"
    image     = local.grafana_image
    essential = true
    environment = [
      for name, value in local.grafana_environment : { name = name, value = value }
    ]
    secrets = [
      { name = "GF_SECURITY_ADMIN_PASSWORD", valueFrom = aws_secretsmanager_secret.generated["grafana-admin-password"].arn },
      { name = "TELEHEALTH_READER_PASSWORD", valueFrom = aws_secretsmanager_secret.generated["reader-password"].arn },
    ]
    portMappings = [{ containerPort = local.grafana_port, protocol = "tcp" }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.services.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "grafana"
      }
    }
  }])
}

# One task: a second replica would have its own users and sessions, and a rollout must stop the old task before it
# starts the new one, or the load balancer would serve two independent copies.
resource "aws_ecs_service" "grafana" {
  name                               = "${var.name}-grafana"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.grafana.arn
  desired_count                      = min(var.service_desired_count, 1)
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  # ECS refuses a maximum of 100% while it rebalances across zones. The task runs in one zone by design.
  availability_zone_rebalancing = "DISABLED"

  health_check_grace_period_seconds = 120

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = [aws_subnet.public[0].id]
    security_groups  = [aws_security_group.grafana.id]
    assign_public_ip = true
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.grafana.arn
    container_name   = "grafana"
    container_port   = local.grafana_port
  }

  depends_on = [
    aws_iam_role_policy_attachment.execution,
    aws_iam_role_policy.execution_secrets,
    aws_lb_listener.grafana,
    aws_secretsmanager_secret_version.generated,
  ]
}
