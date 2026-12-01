# RDS Postgres, ECR, and app secrets.

resource "aws_db_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier              = var.name
  engine                  = "postgres"
  engine_version          = "16"
  instance_class          = "db.t4g.micro"
  allocated_storage       = 20
  storage_type            = "gp3"
  db_name                 = "assassins"
  username                = "assassins"
  password                = random_password.db.result
  db_subnet_group_name    = aws_db_subnet_group.main.name
  vpc_security_group_ids  = [aws_security_group.db.id]
  publicly_accessible     = false
  multi_az                = false
  backup_retention_period = 1
  skip_final_snapshot     = true # class project: allow clean `terraform destroy`
  deletion_protection     = false
  apply_immediately       = true
}

resource "aws_ecr_repository" "app" {
  name                 = var.name
  force_delete         = true
  image_tag_mutability = "MUTABLE"
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 10 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

resource "random_password" "django_secret" {
  length  = 50
  special = false
}

resource "random_password" "db" {
  length  = 32
  special = false
}

# Secrets: an env file in a private, encrypted S3 bucket, loaded by the ECS agent via
# `environmentFiles`. (The class account denies Secrets Manager and SSM PutParameter.)
# Values are generated here, so they are also in the private, versioned state bucket.
resource "aws_s3_bucket" "config" {
  bucket        = "${var.name}-config-${data.aws_caller_identity.me.account_id}"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "config" {
  bucket                  = aws_s3_bucket.config.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "config" {
  bucket = aws_s3_bucket.config.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_object" "app_env" {
  bucket                 = aws_s3_bucket.config.id
  key                    = "app.env"
  server_side_encryption = "AES256"
  content                = <<-EOT
    DJANGO_SECRET_KEY=${random_password.django_secret.result}
    DB_PASSWORD=${random_password.db.result}
  EOT
}
