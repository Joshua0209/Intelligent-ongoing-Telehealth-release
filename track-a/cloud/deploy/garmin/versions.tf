terraform {
  required_version = ">= 1.11"

  # Bucket created by hand (../aws/README.md「準備 Terraform state」). Its name and region are given at init
  # time, not written here: terraform init -backend-config="bucket=..." -backend-config="region=..."
  backend "s3" {
    key          = "garmin/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.0, < 7.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = ">= 2.7, < 3.0"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "telehealth-track-a"
      Component = "garmin"
      ManagedBy = "terraform"
    }
  }
}
