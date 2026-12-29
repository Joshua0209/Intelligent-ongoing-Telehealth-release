# Six long-running services on Fargate (ARM64), mirroring compose.yaml: the device-facing ingest, device and
# provisioning services, the Query API, the reconciler and the CA. Each gets only the stores it opens: the device
# API and provisioning never see the telemetry store, as in the local stack. Grafana has its own file (grafana.tf).
# Migrations and `admin` commands run as one-off tasks of their own `admin` task definition (run-task.sh).

locals {
  image = "${aws_ecr_repository.cloud.repository_url}:${var.image_tag}"

  common_environment = {
    TELEHEALTH_AUTH_CACHE_TTL_S  = tostring(var.auth_cache_ttl_s)
    TELEHEALTH_BACKFILL_WINDOW_S = tostring(var.backfill_window_s)
  }

  database_secrets = {
    TELEHEALTH_DATABASE_URL         = aws_secretsmanager_secret.generated["database-url"].arn
    TELEHEALTH_CONTROL_DATABASE_URL = aws_secretsmanager_secret.generated["control-database-url"].arn
  }
  control_secret = {
    TELEHEALTH_CONTROL_DATABASE_URL = aws_secretsmanager_secret.generated["control-database-url"].arn
  }

  # step-ca keeps its state on the container's disk: certificates are checked against the registry, not
  # against the CA's own database, so a restarted CA loses nothing the services need. Its keys come from
  # the secrets and are written once at start.
  ca_script = <<-EOT
    set -eu
    umask 077
    home=/home/step
    mkdir -p "$home/config" "$home/certs" "$home/secrets" "$home/db"
    printf '%s\n' "$CA_CONFIG_JSON" > "$home/config/ca.json"
    printf '%s\n' "$CA_ROOT_CRT" > "$home/certs/root_ca.crt"
    printf '%s\n' "$CA_INTERMEDIATE_CRT" > "$home/certs/intermediate_ca.crt"
    printf '%s\n' "$CA_INTERMEDIATE_KEY" > "$home/secrets/intermediate_ca_key"
    printf '%s' "$CA_PASSWORD" > "$home/secrets/password"
    exec step-ca --password-file "$home/secrets/password" "$home/config/ca.json"
  EOT

  # The provisioning service reads the CA root and its signing key from files.
  provisioning_script = <<-EOT
    set -eu
    umask 077
    printf '%s\n' "$CA_ROOT_CRT" > /tmp/root_ca.crt
    printf '%s' "$CA_PROVISIONER_KEY_JSON" > /tmp/provisioner.json
    exec telehealth-cloud serve --role provisioning --host 0.0.0.0 --port ${local.service_ports.provisioning}
  EOT

  services = {
    ingest = {
      port        = local.service_ports.ingest
      entry_point = null
      command     = ["telehealth-cloud", "serve", "--host", "0.0.0.0", "--port", tostring(local.service_ports.ingest)]
      environment = local.common_environment
      secrets     = local.database_secrets
      image       = local.image
      count       = var.service_desired_count
      balanced    = true
      health      = null
      health_path = "/healthz"
    }
    device = {
      port        = local.service_ports.device
      entry_point = null
      command     = ["telehealth-cloud", "serve", "--role", "device", "--host", "0.0.0.0", "--port", tostring(local.service_ports.device)]
      environment = local.common_environment
      secrets     = local.control_secret
      image       = local.image
      count       = var.service_desired_count
      balanced    = true
      health      = null
      health_path = "/healthz"
    }
    provisioning = {
      port        = local.service_ports.provisioning
      entry_point = ["sh", "-c"]
      command     = [local.provisioning_script]
      environment = merge(local.common_environment, {
        TELEHEALTH_CA_URL             = local.ca_url
        TELEHEALTH_CA_ROOT            = "/tmp/root_ca.crt"
        TELEHEALTH_CA_PROVISIONER_KEY = "/tmp/provisioner.json"
      })
      secrets = merge(local.control_secret, {
        CA_ROOT_CRT             = aws_secretsmanager_secret.ca["root_ca.crt"].arn
        CA_PROVISIONER_KEY_JSON = aws_secretsmanager_secret.ca["provisioner.json"].arn
      })
      image       = local.image
      count       = var.service_desired_count
      balanced    = true
      health      = null
      health_path = "/healthz"
    }
    query = {
      port        = local.service_ports.query
      entry_point = null
      command     = ["telehealth-cloud", "serve", "--role", "query", "--host", "0.0.0.0", "--port", tostring(local.service_ports.query)]
      environment = local.common_environment
      secrets     = local.database_secrets
      image       = local.image
      count       = var.service_desired_count
      balanced    = true
      health      = null
      health_path = "/healthz"
    }
    reconciler = {
      port        = null
      entry_point = null
      command     = ["telehealth-cloud", "reconcile", "--interval", tostring(var.reconcile_interval_s)]
      environment = local.common_environment
      secrets     = local.database_secrets
      image       = local.image
      count       = var.service_desired_count
      balanced    = false
      health      = null
      health_path = null
    }
    ca = {
      port        = local.ca_port
      entry_point = ["sh", "-c"]
      command     = [local.ca_script]
      environment = {}
      secrets = {
        CA_CONFIG_JSON      = aws_secretsmanager_secret.ca["ca.json"].arn
        CA_ROOT_CRT         = aws_secretsmanager_secret.ca["root_ca.crt"].arn
        CA_INTERMEDIATE_CRT = aws_secretsmanager_secret.ca["intermediate_ca.crt"].arn
        CA_INTERMEDIATE_KEY = aws_secretsmanager_secret.ca["intermediate_ca_key"].arn
        CA_PASSWORD         = aws_secretsmanager_secret.ca["password"].arn
      }
      image    = var.step_ca_image
      count    = 1
      balanced = false
      health = {
        command = ["CMD", "step", "ca", "health", "--ca-url", "https://localhost:${local.ca_port}", "--root", "/home/step/certs/root_ca.crt"]
      }
      health_path = null
    }
  }

  # `migrate` and the operator's `admin` commands run as one-off tasks (run-task.sh) of this definition: ingest's image
  # and database secrets, plus the password that gives the read-only role its login (ECS run-task overrides cannot add
  # secrets). `admin` issues claim and query tokens and delivers them to a secret: its task role can create secrets under
  # the issued prefix and nothing else. TELEHEALTH_TOKENS_TO_SECRET_ONLY makes it refuse to print a token, which guards
  # against a mistake made through run-task.sh. It is not a boundary: whoever may call ecs:RunTask can override the
  # environment, so that permission is what decides who can make the task print a token (README).
  task_definitions = merge(local.services, {
    admin = merge(local.services.ingest, {
      environment = merge(local.common_environment, {
        TELEHEALTH_TOKENS_TO_SECRET_ONLY = "1"
        AWS_DEFAULT_REGION               = var.region
      })
      secrets   = merge(local.database_secrets, { TELEHEALTH_READER_PASSWORD = aws_secretsmanager_secret.generated["reader-password"].arn })
      task_role = aws_iam_role.admin.arn
    })
  })
}

resource "aws_ecs_cluster" "main" {
  name = var.name

  setting {
    name  = "containerInsights"
    value = "disabled"
  }
}

resource "aws_ecs_task_definition" "service" {
  for_each = local.task_definitions

  family                   = "${var.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = try(each.value.task_role, null)

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([merge(
    {
      name      = each.key
      image     = each.value.image
      essential = true
      environment = [
        for name, value in each.value.environment : { name = name, value = value }
      ]
      secrets = [
        for name, arn in each.value.secrets : { name = name, valueFrom = arn }
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = each.key == "admin" ? aws_cloudwatch_log_group.admin.name : aws_cloudwatch_log_group.services.name
          awslogs-region        = var.region
          awslogs-stream-prefix = each.key
        }
      }
    },
    each.value.entry_point == null ? {} : { entryPoint = each.value.entry_point },
    { command = each.value.command },
    each.value.port == null ? {} : { portMappings = [{ containerPort = each.value.port, protocol = "tcp" }] },
    each.value.health == null ? {} : {
      healthCheck = {
        command     = each.value.health.command
        interval    = 15
        timeout     = 5
        retries     = 3
        startPeriod = 30
      }
    },
  )])
}

resource "aws_service_discovery_service" "ca" {
  name = "ca"

  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.internal.id
    routing_policy = "MULTIVALUE"

    dns_records {
      type = "A"
      ttl  = 10
    }
  }
}

resource "aws_ecs_service" "service" {
  for_each = local.services

  name            = "${var.name}-${each.key}"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.service[each.key].arn
  desired_count   = each.value.count
  launch_type     = "FARGATE"

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = [aws_subnet.public[0].id]
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = true
  }

  dynamic "load_balancer" {
    for_each = each.value.balanced ? [each.key] : []

    content {
      target_group_arn = aws_lb_target_group.service[load_balancer.value].arn
      container_name   = each.key
      container_port   = each.value.port
    }
  }

  dynamic "service_registries" {
    for_each = each.key == "ca" ? [1] : []

    content {
      registry_arn = aws_service_discovery_service.ca.arn
    }
  }

  depends_on = [
    aws_iam_role_policy_attachment.execution,
    aws_iam_role_policy.execution_secrets,
    # Listeners return 404 by default; their rules attach the target groups to the ALB.
    aws_lb_listener_rule.device,
    aws_lb_listener_rule.provision,
    aws_lb_listener_rule.query,
    # A secret ARN alone does not ensure its value is ready when a task starts.
    aws_secretsmanager_secret_version.generated,
    aws_secretsmanager_secret_version.ca,
  ]
}
