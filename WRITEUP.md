# Project Writeup

## Topic 1: Terraform

Terraform supports reproducibility since it helps you recreate the same infrastructure multiple times. Without it, you would need to click through the AWS console or write a custom script to create the VPC, RDS, ECS, ALB, IAM roles and S3, remembering/checking what you already did and what you still need to do in order to reproduce a setup. It would be very procedural.

## Topic 2: Docker/Dockerfile

Docker supports reproducibility and portability. Without it, you'd have to install Python, uv, and the dependencies by hand on a server by running a bunch of commands, having to match whatever server type you happen to have

## Topic 3: CI/CD with GitHub Actions

This helps support Reproducibility. Without it, one person would have to deploy with `terraform apply` from a device, while also remembering to always lint, run migration, run tests, and making sure nothing goes wrong with the Terraform apply.

## Topic 4: ECS + Fargate 