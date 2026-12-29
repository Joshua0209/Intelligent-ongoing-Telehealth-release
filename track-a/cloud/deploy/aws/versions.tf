terraform {
  # Write-only attributes (secret_string_wo) keep the CA keys out of the state; they need 1.11.
  required_version = ">= 1.11"

  # The state holds the generated database passwords and the load balancer certificate's private key, so it
  # does not stay on one laptop. The bucket is created by hand (README「準備 Terraform state」) and shared
  # with deploy/garmin; its name and region are given at init time, not written here:
  #   terraform init -backend-config="bucket=..." -backend-config="region=..."
  backend "s3" {
    key          = "aws/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.0, < 7.0"
    }
    random = {
      source  = "hashicorp/random"
      version = ">= 3.7, < 4.0"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "telehealth-track-a"
      Slice     = "C5"
      ManagedBy = "terraform"
    }
  }
}
