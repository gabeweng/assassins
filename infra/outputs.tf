output "url" {
  value = "http://${aws_lb.main.dns_name}"
}

output "image" {
  description = "The exact image ECS is running (pinned by digest)."
  value       = local.image
}
