# Passwords are generated here and live in the state (random_password has no write-only form on this
# provider line); the state is as sensitive as the databases and belongs in an encrypted backend.
# The CA's keys come from files and are write-only: Terraform sends them and keeps no copy.

resource "random_password" "telemetry_db" {
  length  = 32
  special = false
}

resource "random_password" "control_db" {
  length  = 32
  special = false
}

# Login of the read-only database role Grafana connects as (`migrate` sets it on both stores) and Grafana's
# own admin password. No special characters: Grafana expands $ in its environment.
resource "random_password" "reader_db" {
  length  = 32
  special = false
}

resource "random_password" "grafana_admin" {
  length  = 24
  special = false
}

data "aws_caller_identity" "current" {}

locals {
  # Where `admin claim` and `admin issue-query-token` put the tokens they issue (run-task.sh picks the full name).
  # Created by the task, outside Terraform: no token is ever in the state. `terraform destroy` leaves them; the
  # operator deletes each one after reading it.
  issued_secret_prefix      = "${var.name}/issued/"
  issued_secret_arn_pattern = "arn:aws:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:${local.issued_secret_prefix}*"

  telemetry_db_host = "telemetry-db.${local.internal_domain}"

  # The control store is RDS, which refuses clear-text connections; the telemetry host is inside the VPC.
  database_url         = "postgresql://telehealth:${random_password.telemetry_db.result}@${local.telemetry_db_host}:5432/telehealth"
  control_database_url = "postgresql://telehealth:${random_password.control_db.result}@${aws_db_instance.control.address}:5432/telehealth_control?sslmode=require"

  # Keys are static: a map built from sensitive values cannot be iterated over.
  generated_secret_names = toset(["database-url", "control-database-url", "telemetry-db-password", "reader-password", "grafana-admin-password"])
  generated_secrets = {
    "database-url"           = local.database_url
    "control-database-url"   = local.control_database_url
    "telemetry-db-password"  = random_password.telemetry_db.result
    "reader-password"        = random_password.reader_db.result
    "grafana-admin-password" = random_password.grafana_admin.result
  }

  # file in the PKI directory => environment variable the step-ca container writes it from
  ca_secret_files = {
    "ca.json"             = "CA_CONFIG_JSON"
    "root_ca.crt"         = "CA_ROOT_CRT"
    "intermediate_ca.crt" = "CA_INTERMEDIATE_CRT"
    "intermediate_ca_key" = "CA_INTERMEDIATE_KEY"
    "password"            = "CA_PASSWORD"
    "provisioner.json"    = "CA_PROVISIONER_KEY_JSON"
  }
}

resource "aws_secretsmanager_secret" "generated" {
  for_each = local.generated_secret_names

  name                    = "${var.name}/${each.key}"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "generated" {
  for_each = local.generated_secret_names

  secret_id     = aws_secretsmanager_secret.generated[each.key].id
  secret_string = local.generated_secrets[each.key]
}

resource "aws_secretsmanager_secret" "ca" {
  for_each = local.ca_secret_files

  name                    = "${var.name}/ca/${each.key}"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "ca" {
  for_each = local.ca_secret_files

  secret_id                = aws_secretsmanager_secret.ca[each.key].id
  secret_string_wo         = file("${local.pki_dir}/${each.key}")
  secret_string_wo_version = var.pki_version
}
