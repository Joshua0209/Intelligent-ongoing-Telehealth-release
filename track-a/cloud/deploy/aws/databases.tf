# Control store: RDS for PostgreSQL, single AZ, private. Registry, certificates, assignments, heartbeats.

resource "aws_db_subnet_group" "control" {
  name       = "${var.name}-control"
  subnet_ids = aws_subnet.public[*].id
}

resource "aws_db_instance" "control" {
  identifier     = "${var.name}-control"
  engine         = "postgres"
  engine_version = var.control_db_engine_version
  instance_class = var.control_db_instance_class

  allocated_storage = var.db_storage_gib
  storage_type      = "gp3"
  storage_encrypted = true

  db_name  = "telehealth_control"
  username = "telehealth"
  password = random_password.control_db.result

  db_subnet_group_name   = aws_db_subnet_group.control.name
  vpc_security_group_ids = [aws_security_group.control_db.id]
  availability_zone      = local.zones[0]
  multi_az               = false
  publicly_accessible    = false

  backup_retention_period    = var.control_db_backup_days
  auto_minor_version_upgrade = true
  copy_tags_to_snapshot      = true
  deletion_protection        = false
  skip_final_snapshot        = var.skip_final_snapshot
  final_snapshot_identifier  = var.skip_final_snapshot ? null : "${var.name}-control-final"
}

# Telemetry store: TimescaleDB on one EC2 host. RDS does not offer the TimescaleDB extension
# (cloud-selection.md), and the telemetry schema needs hypertables and columnstore.
# The data lives on its own EBS volume, so replacing the host keeps it, and a daily snapshot policy backs it up.

data "aws_ssm_parameter" "al2023_arm64" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_ebs_volume" "telemetry" {
  availability_zone = local.zones[0]
  size              = var.telemetry_volume_gib
  type              = "gp3"
  encrypted         = true

  tags = {
    Name     = "${var.name}-telemetry"
    Snapshot = "${var.name}-telemetry"
  }
}

resource "aws_instance" "telemetry" {
  ami                         = data.aws_ssm_parameter.al2023_arm64.insecure_value
  instance_type               = var.telemetry_instance_type
  subnet_id                   = aws_subnet.public[0].id
  vpc_security_group_ids      = [aws_security_group.telemetry_db.id]
  associate_public_ip_address = true
  iam_instance_profile        = aws_iam_instance_profile.telemetry.name

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required"
  }

  root_block_device {
    volume_size = 8
    volume_type = "gp3"
    encrypted   = true
  }

  user_data = templatefile("${path.module}/telemetry-host.sh.tftpl", {
    region          = var.region
    password_secret = aws_secretsmanager_secret.generated["telemetry-db-password"].arn
    image           = var.timescaledb_image
    volume_serial   = replace(aws_ebs_volume.telemetry.id, "-", "")
  })

  depends_on = [aws_secretsmanager_secret_version.generated]

  # The host holds no state of its own. A newer AMI or a changed boot script must not replace the machine
  # that mounts the telemetry volume; taint it to apply them on purpose.
  lifecycle {
    ignore_changes = [ami, user_data]
  }

  tags = { Name = "${var.name}-telemetry" }
}

resource "aws_volume_attachment" "telemetry" {
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.telemetry.id
  instance_id = aws_instance.telemetry.id
}

resource "aws_service_discovery_private_dns_namespace" "internal" {
  name = local.internal_domain
  vpc  = aws_vpc.main.id
}

resource "aws_service_discovery_service" "telemetry_db" {
  name = "telemetry-db"

  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.internal.id
    routing_policy = "MULTIVALUE"

    dns_records {
      type = "A"
      ttl  = 10
    }
  }
}

resource "aws_service_discovery_instance" "telemetry_db" {
  instance_id = "telemetry"
  service_id  = aws_service_discovery_service.telemetry_db.id

  attributes = {
    AWS_INSTANCE_IPV4 = aws_instance.telemetry.private_ip
  }
}

data "aws_iam_policy_document" "dlm_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["dlm.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "dlm" {
  name               = "${var.name}-dlm"
  assume_role_policy = data.aws_iam_policy_document.dlm_assume.json
}

resource "aws_iam_role_policy_attachment" "dlm" {
  role       = aws_iam_role.dlm.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSDataLifecycleManagerServiceRole"
}

resource "aws_dlm_lifecycle_policy" "telemetry" {
  description        = "Daily snapshot of the telemetry volume"
  execution_role_arn = aws_iam_role.dlm.arn
  state              = "ENABLED"

  policy_details {
    resource_types = ["VOLUME"]

    target_tags = {
      Snapshot = "${var.name}-telemetry"
    }

    schedule {
      name = "daily"

      create_rule {
        interval      = 24
        interval_unit = "HOURS"
        times         = ["18:00"]
      }

      retain_rule {
        count = var.snapshot_retain_days
      }

      copy_tags = true
    }
  }
}
