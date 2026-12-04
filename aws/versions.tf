terraform {
  required_version = ">= 1.10, < 2.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  backend "s3" {}
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.aws_account_id]
  default_tags {
    tags = {
      Project     = "wallet-api"
      Environment = var.name
    }
  }
}

data "aws_partition" "current" {}
data "aws_availability_zones" "available" { state = "available" }

locals {
  partition    = data.aws_partition.current.partition
  azs          = slice(data.aws_availability_zones.available.names, 0, 2)
  zone_index   = { for index, az in local.azs : az => index }
  archive_path = "ledger/v1/"
  issuer       = "https://${aws_cognito_user_pool.clients.endpoint}"
}
