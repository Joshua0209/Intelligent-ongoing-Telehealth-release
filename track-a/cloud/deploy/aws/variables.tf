variable "region" {
  description = "AWS region. Sydney is the region the account platform assigns (the accounts cannot opt in to Taipei), and the one the Garmin receiver stack runs in: the loader reads that stack's bucket and table in the same region."
  type        = string
  default     = "ap-southeast-2"
}

variable "name" {
  description = "Prefix for resource names."
  type        = string
  default     = "telehealth"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name))
    error_message = "name must be 2-21 lower-case letters, digits or hyphens, starting with a letter."
  }
}

variable "image_tag" {
  description = "Tag of the telehealth-cloud image in the module's ECR repository (push-image.sh prints it)."
  type        = string
}

variable "pki_dir" {
  description = "Output of bootstrap-pki.sh. Defaults to .pki next to this file."
  type        = string
  default     = null
}

variable "pki_version" {
  description = "Bump after re-running bootstrap-pki.sh: the CA secrets are write-only, so a changed file alone is not sent. Not needed for renew-server-cert.sh, whose files go to ACM, not to a secret."
  type        = number
  default     = 1
}

variable "domain" {
  description = "With route53_zone_id: devices use device.<domain> and provision.<domain>. Must match the domain given to bootstrap-pki.sh or renew-server-cert.sh."
  type        = string
  default     = null
}

variable "route53_zone_id" {
  description = "Hosted zone for domain. Without it devices use the load balancer's own DNS name (covered by the gateway certificate's *.<region>.elb.amazonaws.com name)."
  type        = string
  default     = null
}

variable "allowed_device_cidrs" {
  description = "Source ranges allowed to reach the device and provisioning listeners."
  type        = list(string)
  default     = ["0.0.0.0/0"]

  validation {
    condition     = alltrue([for cidr in var.allowed_device_cidrs : can(cidrnetmask(cidr))])
    error_message = "allowed_device_cidrs must be IPv4 CIDR blocks."
  }
}

variable "device_port" {
  description = "mTLS listener (telemetry, heartbeat, certificate renewal); the local gateway uses the same port."
  type        = number
  default     = 8443
}

variable "provision_port" {
  description = "TLS-only pairing listener."
  type        = number
  default     = 8444
}

variable "query_port" {
  description = "Query API listener; the local gateway uses the same port."
  type        = number
  default     = 8445
}

variable "allowed_query_cidrs" {
  description = "Source ranges allowed to reach the Query API listener. Open by default, like the device listeners: every request needs a bearer token, which is scoped to one tenant, expires and can be revoked. Narrow it to the consumers' networks when they are known. Grafana is not behind this listener (grafana.tf)."
  type        = list(string)
  default     = ["0.0.0.0/0"]

  validation {
    condition     = alltrue([for cidr in var.allowed_query_cidrs : can(cidrnetmask(cidr))])
    error_message = "allowed_query_cidrs must be IPv4 CIDR blocks."
  }
}

variable "vpc_cidr" {
  type    = string
  default = "10.42.0.0/16"
}

variable "service_desired_count" {
  description = "Replicas of each long-running service. 0 stops the compute while keeping the data."
  type        = number
  default     = 1
}

variable "task_cpu" {
  type    = number
  default = 256
}

variable "task_memory" {
  type    = number
  default = 512
}

variable "grafana_cpu" {
  type    = number
  default = 512
}

variable "grafana_memory" {
  type    = number
  default = 1024
}

variable "step_ca_image" {
  type    = string
  default = "smallstep/step-ca:0.30.2"
}

variable "timescaledb_image" {
  type    = string
  default = "timescale/timescaledb:2.17.2-pg16"
}

variable "control_db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "control_db_engine_version" {
  type    = string
  default = "16"
}

variable "telemetry_instance_type" {
  type    = string
  default = "t4g.small"
}

variable "telemetry_volume_gib" {
  type    = number
  default = 20
}

variable "db_storage_gib" {
  type    = number
  default = 20
}

variable "control_db_backup_days" {
  description = "Automated backup retention of the control store. New accounts on the free plan allow only 1."
  type        = number
  default     = 7
}

variable "skip_final_snapshot" {
  description = "Destroy the control store without a final snapshot."
  type        = bool
  default     = false
}

variable "snapshot_retain_days" {
  description = "Daily snapshots of the telemetry volume kept by Data Lifecycle Manager."
  type        = number
  default     = 7
}

variable "log_retention_days" {
  type    = number
  default = 7
}

variable "auth_cache_ttl_s" {
  type    = number
  default = 60
}

variable "backfill_window_s" {
  type    = number
  default = 691200
}

variable "reconcile_interval_s" {
  type    = number
  default = 30
}

variable "garmin" {
  description = "Outputs of the receiver stack (deploy/garmin: `terraform output -json loader`), which must be in this stack's region. With it, a scheduled task loads the Garmin objects into the telemetry store and renews the stored tokens (wearable.tf). Null: no loader."
  type = object({
    region            = string
    bucket            = string
    bucket_arn        = string
    table_name        = string
    table_arn         = string
    token_prefix      = string
    token_secret_arn  = string
    client_secret_arn = string
  })
  default = null

  validation {
    condition     = var.garmin == null || var.garmin.region == var.region
    error_message = "The receiver stack must be in the same region as this stack: the loader would otherwise move the raw objects across regions on every run."
  }
}

variable "wearable_load_schedule" {
  type    = string
  default = "rate(1 hour)"
}

variable "wearable_refresh_schedule" {
  type    = string
  default = "rate(1 day)"
}

variable "risk_forecast" {
  description = "The next-day RHR forecast (risk.tf). `model_file`: the local path of the model file (restricted: research and demonstration only), which apply uploads to a private bucket. `min_history_days`: forecast on fewer days of RHR than the model was trained to need, a proof of concept; the rows say so. `schedule` and `timezone`: when `wearable predict` runs. Null: no forecast."
  type = object({
    model_file       = string
    min_history_days = optional(number)
    schedule         = optional(string, "cron(0 7 * * ? *)")
    timezone         = optional(string, "Asia/Taipei")
  })
  default = null

  validation {
    condition     = var.risk_forecast == null ? true : var.risk_forecast.min_history_days == null ? true : var.risk_forecast.min_history_days >= 1 && floor(var.risk_forecast.min_history_days) == var.risk_forecast.min_history_days
    error_message = "min_history_days is a whole number of days, at least 1."
  }
}

variable "wearable_alarm_actions" {
  description = "SNS topic ARNs notified when the Garmin loader raises its alarm. Empty: the alarm only shows in CloudWatch."
  type        = list(string)
  default     = []
}
