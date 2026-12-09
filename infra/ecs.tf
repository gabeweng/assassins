# One immutable image, separate supervised processes. Socket Mode only needs outbound
# HTTPS/WebSocket connections; the existing ALB remains the browser ingress.
# Tick remains a service because the class account restricts EventBridge scheduling.

resource "aws_ecs_cluster" "main" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "disabled"
  }
}

resource "aws_cloudwatch_log_group" "role" {
  for_each          = toset(keys(local.roles))
  name              = "/${var.name}/${each.key}"
  retention_in_days = 14
}

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Preserve existing web/tick IAM resource identities. Their execution role cannot
# read the Slack env files, and their container environment does not contain tokens.
resource "aws_iam_role" "execution" {
  name               = "${var.name}-ecs-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  name = "read-app-secrets"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = ["${aws_s3_bucket.config.arn}/${aws_s3_object.app_env.key}"]
      }, {
      Effect   = "Allow"
      Action   = ["s3:GetBucketLocation"]
      Resource = [aws_s3_bucket.config.arn]
    }]
  })
}

# Per-role execution credentials: listener gets app+bot tokens; notify gets bot only.
# File content is uploaded independently and never fetched into Terraform state.
resource "aws_iam_role" "chat_execution" {
  for_each           = local.chat_role_names
  name               = "${var.name}-${each.key}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "chat_execution" {
  for_each   = local.chat_role_names
  role       = aws_iam_role.chat_execution[each.key].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "chat_env" {
  for_each = local.chat_role_names
  name     = "read-role-environment"
  role     = aws_iam_role.chat_execution[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:GetObject"]
      Resource = [
        "${aws_s3_bucket.config.arn}/${aws_s3_object.app_env.key}",
        local.chat_env_file_arns[each.key],
      ]
      Condition = { StringEquals = { "aws:ResourceAccount" = data.aws_caller_identity.me.account_id } }
      }, {
      Effect = "Allow"
      Action = ["s3:GetBucketLocation"]
      Resource = distinct([
        aws_s3_bucket.config.arn,
        join("/", slice(split("/", local.chat_env_file_arns[each.key]), 0, 1)),
      ])
      Condition = { StringEquals = { "aws:ResourceAccount" = data.aws_caller_identity.me.account_id } }
    }]
  })
}

# The application itself needs no AWS API permissions. ECS injects environment files.
resource "aws_iam_role" "task" {
  name               = "${var.name}-ecs-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

locals {
  app_env = concat([
    { name = "DB_HOST", value = aws_db_instance.main.address },
    { name = "DB_PORT", value = tostring(aws_db_instance.main.port) },
    { name = "DB_NAME", value = aws_db_instance.main.db_name },
    { name = "DB_USER", value = aws_db_instance.main.username },
    { name = "DJANGO_ALLOWED_HOSTS", value = "*" },
    ], var.chat_enabled ? [
    { name = "CHAT_ENABLED", value = "1" },
    { name = "CHAT_TRANSPORT", value = "slack" },
    { name = "SLACK_APP_ID", value = var.slack_app_id },
    { name = "SLACK_TEAM_ID", value = var.slack_team_id },
    { name = "PUBLIC_BASE_URL", value = var.public_base_url != "" ? trimsuffix(var.public_base_url, "/") : "http://${aws_lb.main.dns_name}" },
    { name = "RELEASE_ID", value = local.release_id },
  ] : [])
  app_env_files   = [{ type = "s3", value = "${aws_s3_bucket.config.arn}/${aws_s3_object.app_env.key}" }]
  chat_role_names = var.chat_enabled ? toset(["slack_listener", "notify"]) : toset([])
  chat_env_file_arns = {
    slack_listener = var.slack_listener_env_file_arn
    notify         = var.slack_notify_env_file_arn
  }
  role_configs = {
    web            = { command = [], port = true, health_role = "" }
    tick           = { command = ["python", "manage.py", "tick", "--loop", "60"], port = false, health_role = "" }
    slack_listener = { command = ["python", "manage.py", "slack_listener"], port = false, health_role = "slack" }
    notify         = { command = ["python", "manage.py", "notify", "--loop", "1"], port = false, health_role = "notify" }
  }
  roles = { for name, config in local.role_configs : name => config if var.chat_enabled || contains(["web", "tick"], name) }
}

resource "aws_ecs_task_definition" "role" {
  for_each                 = local.roles
  family                   = "${var.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = try(aws_iam_role.chat_execution[each.key].arn, aws_iam_role.execution.arn)
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([merge(
    {
      name      = each.key
      image     = local.image
      essential = true
      environment = concat(local.app_env,
        contains(local.chat_role_names, each.key) ? [{ name = "CHAT_CONFIG_REVISION", value = var.chat_config_revision }] : [],
      )
      environmentFiles = concat(local.app_env_files,
        contains(local.chat_role_names, each.key) ? [{ type = "s3", value = local.chat_env_file_arns[each.key] }] : [],
      )
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.role[each.key].name
          awslogs-region        = var.region
          awslogs-stream-prefix = each.key
        }
      }
    },
    length(each.value.command) == 0 ? {} : { command = each.value.command },
    each.value.port ? { portMappings = [{ containerPort = 8000, protocol = "tcp" }] } : {},
    each.value.health_role == "" ? {} : {
      user        = "1000"
      stopTimeout = 30
      linuxParameters = {
        initProcessEnabled = true
        capabilities       = { drop = ["ALL"] }
      }
      healthCheck = {
        command     = ["CMD", "python", "manage.py", "chat_health", "--role", each.value.health_role, "--max-age", "90"]
        interval    = 30
        timeout     = 10
        retries     = 3
        startPeriod = 120
      }
    },
  )])

  lifecycle {
    precondition {
      condition = !var.chat_enabled || (
        can(regex("^A[A-Z0-9]+$", var.slack_app_id)) &&
        can(regex("^T[A-Z0-9]+$", var.slack_team_id)) &&
        can(regex("^arn:aws:s3:::[^/]+/.+\\.env$", var.slack_listener_env_file_arn)) &&
        can(regex("^arn:aws:s3:::[^/]+/.+\\.env$", var.slack_notify_env_file_arn)) &&
        var.slack_listener_env_file_arn != var.slack_notify_env_file_arn &&
        length(trimspace(var.chat_config_revision)) > 0
      )
      error_message = "Enabled Slack requires valid app/workspace IDs, distinct private S3 .env object ARNs for listener and notify, and a configuration revision."
    }
  }
}

resource "aws_ecs_service" "web" {
  name            = "web"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.role["web"].arn
  desired_count   = 1
  launch_type     = "FARGATE"

  health_check_grace_period_seconds  = 30
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = true
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.web.arn
    container_name   = "web"
    container_port   = 8000
  }

  depends_on = [aws_lb_listener.http]
}

resource "aws_ecs_service" "tick" {
  name            = "tick"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.role["tick"].arn
  desired_count   = 1
  launch_type     = "FARGATE"

  # Brief overlap during deploys is fine: tick takes a Postgres advisory lock.
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = true
  }
}

resource "aws_ecs_service" "chat" {
  for_each              = local.chat_role_names
  name                  = each.key
  cluster               = aws_ecs_cluster.main.id
  task_definition       = aws_ecs_task_definition.role[each.key].arn
  desired_count         = 1
  launch_type           = "FARGATE"
  wait_for_steady_state = true

  # One listener per deployment and one sender; persisted receipts/leases also
  # protect retries. Stop-before-start trades a brief pause for reduced overlap.
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.workers[0].id]
    assign_public_ip = true
  }
  depends_on = [aws_iam_role_policy.chat_env, aws_iam_role_policy_attachment.chat_execution, aws_vpc_security_group_egress_rule.worker_https, aws_vpc_security_group_egress_rule.worker_database]
}
