variable "region" {
  description = "AWS region. Sydney is the region the account platform assigns; the accounts cannot opt in to Taipei. The C5 stack (deploy/aws) runs in the same region, so the loader reads this stack's bucket and table without cross-region traffic."
  type        = string
  default     = "ap-southeast-2"
}

variable "name" {
  description = "Prefix for resource names."
  type        = string
  default     = "telehealth-garmin"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}$", var.name))
    error_message = "name must be 2-31 lower-case letters, digits or hyphens, starting with a letter."
  }
}

variable "log_retention_days" {
  type    = number
  default = 14
}

# The API is public: these caps bound what a flood of requests can cost.
variable "throttle_rate_per_s" {
  type    = number
  default = 5
}

variable "throttle_burst" {
  type    = number
  default = 10
}

# The push endpoint is public too, but Garmin's own pushes are bursts: one per summary type and user per sync.
variable "push_throttle_rate_per_s" {
  type    = number
  default = 20
}

variable "push_throttle_burst" {
  type    = number
  default = 40
}

# Health API 2.1, section 4. The receiver refuses a push from anywhere else, so keep the list current when
# Garmin changes it.
variable "garmin_cidrs" {
  description = "Source ranges Garmin pushes from."
  type        = list(string)
  default = [
    "204.77.162.0/23",
    "204.77.163.0/24",
    "98.199.124.0/23",
    "185.132.79.0/24",
    "208.65.206.0/23",
    "185.207.94.0/23",
    "198.233.176.0/24",
  ]

  validation {
    condition     = length(var.garmin_cidrs) > 0 && alltrue([for cidr in var.garmin_cidrs : can(cidrnetmask(cidr))])
    error_message = "garmin_cidrs must be a non-empty list of IPv4 CIDR blocks."
  }
}

variable "auth_cache_ttl_s" {
  description = "How long the receiver reuses a user's authorization periods. A deregistration takes effect within this time on other warm functions; the loader checks again."
  type        = number
  default     = 60

  validation {
    condition     = var.auth_cache_ttl_s >= 0 && var.auth_cache_ttl_s <= 90
    error_message = "auth_cache_ttl_s must be 0 to 90: a withdrawal that deletes data waits 120 s (wearable_loader.SETTLE_S) for the receiver, which is this plus the 25 s Lambda timeout plus a margin."
  }
}

variable "raw_retention_days" {
  description = "Raw Garmin objects are deleted after this many days (the privacy policy says 30)."
  type        = number
  default     = 30

  validation {
    condition     = var.raw_retention_days >= 8 && var.raw_retention_days <= 30
    error_message = "raw_retention_days must cover Garmin's 7-day resend window and may not exceed the privacy policy's 30 days."
  }
}

variable "privacy_policy_url" {
  description = "Linked from the consent page. Empty: no link."
  type        = string
  default     = ""
}

variable "alarm_actions" {
  description = "SNS topic ARNs notified when the receiver raises its alarm. Empty: the alarm only shows in CloudWatch."
  type        = list(string)
  default     = []
}
