# Project Writeup

## Topic 1: Terraform

Terraform supports reproducibility since it helps you recreate the same infrastructure multiple times. Without it, you would need to click through the AWS console or write a custom script to create the VPC, RDS, ECS, ALB, IAM roles and S3, remembering/checking what you already did and what you still need to do in order to reproduce a setup. It would be very procedural and thus is error-prone.

## Topic 2: Docker/Dockerfile

Docker supports reproducibility and portability. Without it, you'd have to install Python, uv, and the dependencies by hand on a server by running a bunch of commands, having to match whatever server type you happen to have. You would have to customize the commands to whatever machine that you need, and machine differences could mean the same commands might just not work. Or you might not remember all the commands or apply them correctly.


## Topic 3: CI/CD with GitHub Actions

This helps support Reproducibility. Without it, one person would have to deploy with `terraform apply` from a device, while also remembering to always lint, run migration, run tests, and making sure nothing goes wrong with the Terraform apply. You could forget to do any of these, meaning there could be an outdated or broken version of the app that is deployed.

## Topic 4: ECS + Fargate

This helps support reproducibility. Without it, you could run a container on EC2, running it with SSH and dealing with crashed processes manually. Alternatively one could use EKS.


## Topic 5: CloudWatch Logs

CloudWatch helps with observability since it provides logging functionality. Without it, you'd either SSH into containers to read their logs, which may not be persistent if the container is replaced, or you'd set up another logging service like Prometheus/Grafana, which would work well but are also more to setup compared to this which comes with Fargate.

# Topic 6: ALB + Health Checks

The ALB checking the health route supports observability. Without it, a user would have to notice when a process crashes.
