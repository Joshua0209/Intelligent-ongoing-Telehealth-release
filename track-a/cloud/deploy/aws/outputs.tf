output "device_url" {
  description = "Base URL of the mTLS listener. Give it to the Pi's uplink and heartbeat."
  value       = "https://${local.device_host}:${var.device_port}"
}

output "provision_url" {
  description = "Base URL of the pairing listener, for `telehealth-edge enroll`."
  value       = "https://${local.provision_host}:${var.provision_port}"
}

output "grafana_url" {
  description = "Where people open Grafana, from any network. Log in as admin; the password is in Secrets Manager (grafana_admin_password_secret)."
  value       = "https://${aws_cloudfront_distribution.grafana.domain_name}"
}

output "grafana_admin_password_secret" {
  description = "Secrets Manager name of Grafana's admin password: aws secretsmanager get-secret-value --secret-id <this> --query SecretString --output text"
  value       = aws_secretsmanager_secret.generated["grafana-admin-password"].name
}

output "query_url" {
  description = "Base URL of the Query API; send `Authorization: Bearer <token>` (admin issue-query-token). The certificate is the project CA's: trust .pki/root_ca.crt."
  value       = "https://${local.app_host}:${var.query_port}"
}

output "load_balancer_dns_name" {
  value = aws_lb.devices.dns_name
}

output "ecr_repository_url" {
  value = aws_ecr_repository.cloud.repository_url
}

output "ecr_grafana_repository_url" {
  value = aws_ecr_repository.grafana.repository_url
}

output "log_group" {
  value = aws_cloudwatch_log_group.services.name
}

# What run-task.sh needs to start a one-off task (migrate, admin).
output "run_task" {
  value = {
    region          = var.region
    cluster         = aws_ecs_cluster.main.name
    task_definition = aws_ecs_task_definition.service["admin"].arn
    container       = "admin"
    subnet          = aws_subnet.public[0].id
    security_group  = aws_security_group.tasks.id
    log_group       = aws_cloudwatch_log_group.admin.name
    # run-task.sh creates the secrets that hold issued tokens under this prefix; the admin task role may create nothing else.
    issued_secret_prefix = local.issued_secret_prefix
  }
}

output "telemetry_instance_id" {
  description = "Session Manager target for inspecting the telemetry host."
  value       = aws_instance.telemetry.id
}

output "alb_arn_suffix" {
  description = "The devices ALB's CloudWatch LoadBalancer dimension value (app/<name>-devices/<hash>); type it into the AWS dashboard's ALB selector when it does not list the ALB yet."
  value       = aws_lb.devices.arn_suffix
}

# What run-task.sh needs to run the scheduled forecast now (`run-task.sh risk`), with its role and command. Null
# without `risk_forecast`.
output "risk_run_task" {
  value = local.risk ? {
    region          = var.region
    cluster         = aws_ecs_cluster.main.name
    task_definition = aws_ecs_task_definition.risk[0].arn
    container       = "risk"
    command         = local.risk_command
    subnet          = aws_subnet.public[0].id
    security_group  = aws_security_group.tasks.id
    log_group       = aws_cloudwatch_log_group.services.name
  } : null
}

# What run-task.sh needs to run `telehealth-cloud wearable ...` (withdraw, a manual load) with the loader's
# task role and the telemetry database. Null without `garmin`.
output "wearable_run_task" {
  value = local.wearable ? {
    region          = var.region
    cluster         = aws_ecs_cluster.main.name
    task_definition = aws_ecs_task_definition.wearable[0].arn
    container       = "wearable"
    subnet          = aws_subnet.public[0].id
    security_group  = aws_security_group.tasks.id
    log_group       = aws_cloudwatch_log_group.services.name
  } : null
}
