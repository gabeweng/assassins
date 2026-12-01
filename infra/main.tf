terraform {
  required_version = ">= 1.10"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 6.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
  backend "s3" {
    bucket       = "assassins-tfstate-605905460079"
    key          = "prod/terraform.tfstate"
    region       = "us-east-1"
    use_lockfile = true
  }
}

provider "aws" {
  region  = var.region
  profile = var.aws_profile
  default_tags { tags = { Project = var.name, ManagedBy = "terraform" } }
}

data "aws_caller_identity" "me" {}
data "aws_availability_zones" "available" { state = "available" }

locals {
  azs   = slice(data.aws_availability_zones.available.names, 0, 2)
  image = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
}

