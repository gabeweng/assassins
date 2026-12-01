output "url" {
  value = "http://${aws_lb.main.dns_name}"
}

output "ecr_repository" {
  value = aws_ecr_repository.app.repository_url
}

output "cluster" {
  value = aws_ecs_cluster.main.name
}

output "task_family_prefix" {
  description = "Task definition families are <prefix>web, <prefix>tick, <prefix>migrate."
  value       = "${var.name}-"
}

output "subnets" {
  value = join(",", aws_subnet.public[*].id)
}

output "app_security_group" {
  value = aws_security_group.app.id
}

output "github_deploy_role" {
  value = local.github_enabled ? aws_iam_role.github_deploy[0].arn : ""
}
