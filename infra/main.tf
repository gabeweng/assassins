terraform {
  required_version = ">= 1.10"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 6.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
    docker = { source = "kreuzwerker/docker", version = "~> 3.0" }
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
  profile = var.aws_profile == "" ? null : var.aws_profile # "" in CI: use env credentials
  default_tags { tags = { Project = var.name, ManagedBy = "terraform" } }
}

# The docker provider builds and pushes the image (image.tf). It needs ECR credentials;
# this data source mints short-lived ones.
data "aws_ecr_authorization_token" "this" {}

provider "docker" {
  registry_auth {
    address  = data.aws_ecr_authorization_token.this.proxy_endpoint
    username = data.aws_ecr_authorization_token.this.user_name
    password = data.aws_ecr_authorization_token.this.password
  }
}

data "aws_caller_identity" "me" {}
data "aws_availability_zones" "available" { state = "available" }

locals {
  azs   = slice(data.aws_availability_zones.available.names, 0, 2)
  image = "${aws_ecr_repository.app.repository_url}@${docker_registry_image.app.sha256_digest}"
}

