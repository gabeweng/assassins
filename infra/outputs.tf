output "url" {
  value = "http://${aws_lb.main.dns_name}"
}

output "image" {
  description = "Requested image for all ECS roles, pinned by digest; verify active tasks after deployment."
  value       = local.image
}

output "ecs_cluster_name" {
  value = aws_ecs_cluster.main.name
}

output "ecs_task_definitions" {
  description = "Expected task-definition ARNs for post-deployment revision checks."
  value       = { for name, task in aws_ecs_task_definition.role : name => task.arn }
}

output "config_bucket_name" {
  description = "Private configuration bucket for manually uploaded role-specific Slack env files."
  value       = aws_s3_bucket.config.id
}

output "release_id" {
  value = local.release_id
}
