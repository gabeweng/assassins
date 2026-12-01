# One image, three roles: web (service behind the ALB), tick (always-on service looping every
# 60 s), migrate (one-off task). Tick was meant to be an EventBridge-scheduled task, but the
# class account denies scheduler:* and events:TagResource, so it runs as a service instead.

resource "aws_ecs_cluster" "main" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "disabled" # costs extra; our own metrics cover what we need
  }
}

resource "aws_cloudwatch_log_group" "role" {
  for_each          = toset(["web", "tick", "migrate"])
  name              = "/${var.name}/${each.key}"
  retention_in_days = 14
}

# ---- IAM ----

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Execution role: used by the ECS agent to pull the image, write logs, read secrets.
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

# Task role: what the app itself may call. Empty for now (S3 photos come later).
resource "aws_iam_role" "task" {
  name               = "${var.name}-ecs-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

# ---- task definitions ----

locals {
  app_env = [
    { name = "DB_HOST", value = aws_db_instance.main.address },
    { name = "DB_PORT", value = tostring(aws_db_instance.main.port) },
    { name = "DB_NAME", value = aws_db_instance.main.db_name },
    { name = "DB_USER", value = aws_db_instance.main.username },
    { name = "DJANGO_ALLOWED_HOSTS", value = "*" },
  ]
  app_env_files = [{ type = "s3", value = "${aws_s3_bucket.config.arn}/${aws_s3_object.app_env.key}" }]
  roles = {
    web     = { command = null, port = true }
    tick    = { command = ["python", "manage.py", "tick", "--loop", "60"], port = false }
    migrate = { command = ["python", "manage.py", "migrate", "--noinput"], port = false }
  }
}

resource "aws_ecs_task_definition" "role" {
  for_each                 = local.roles
  family                   = "${var.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([merge(
    {
      name             = each.key
      image            = local.image
      essential        = true
      environment      = local.app_env
      environmentFiles = local.app_env_files
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.role[each.key].name
          awslogs-region        = var.region
          awslogs-stream-prefix = each.key
        }
      }
    },
    each.value.command == null ? {} : { command = each.value.command },
    each.value.port ? { portMappings = [{ containerPort = 8000, protocol = "tcp" }] } : {},
  )])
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

  # scripts/deploy.sh registers a new revision per deploy (image = git SHA) and points the
  # service at it. Without this, the next `terraform apply` would roll back to Terraform's
  # own revision.
  lifecycle {
    ignore_changes = [task_definition]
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

  lifecycle {
    ignore_changes = [task_definition] # see the web service
  }
}
