# Public subnets hold the ALB and the Fargate tasks (public IPs, no NAT gateway: saves ~$30+/mo).
# Private subnets hold RDS only.

resource "aws_vpc" "main" {
  cidr_block           = "10.42.0.0/16"
  enable_dns_hostnames = true
  tags                 = { Name = var.name }
}

resource "aws_internet_gateway" "main" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = var.name }
}

resource "aws_subnet" "public" {
  count                   = 2
  vpc_id                  = aws_vpc.main.id
  cidr_block              = cidrsubnet(aws_vpc.main.cidr_block, 8, count.index)
  availability_zone       = local.azs[count.index]
  map_public_ip_on_launch = true
  tags                    = { Name = "${var.name}-public-${count.index}" }
}

resource "aws_subnet" "private" {
  count             = 2
  vpc_id            = aws_vpc.main.id
  cidr_block        = cidrsubnet(aws_vpc.main.cidr_block, 8, 10 + count.index)
  availability_zone = local.azs[count.index]
  tags              = { Name = "${var.name}-private-${count.index}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.main.id
  }
  tags = { Name = "${var.name}-public" }
}

resource "aws_route_table_association" "public" {
  count          = 2
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_security_group" "alb" {
  name   = "${var.name}-alb"
  vpc_id = aws_vpc.main.id
  ingress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "app" {
  name   = "${var.name}-app"
  vpc_id = aws_vpc.main.id
  ingress {
    from_port       = 8000
    to_port         = 8000
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "db" {
  name   = "${var.name}-db"
  vpc_id = aws_vpc.main.id
  ingress {
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.app.id]
  }
  dynamic "ingress" {
    for_each = var.chat_enabled ? [1] : []
    content {
      from_port       = 5432
      to_port         = 5432
      protocol        = "tcp"
      security_groups = [aws_security_group.workers[0].id]
    }
  }
}

# Workers have no inbound listener and no ALB access path. Public subnets supply
# outbound connectivity for Socket Mode/Slack without introducing a NAT gateway.
resource "aws_security_group" "workers" {
  count  = var.chat_enabled ? 1 : 0
  name   = "${var.name}-workers"
  vpc_id = aws_vpc.main.id
}

resource "aws_vpc_security_group_egress_rule" "worker_https" {
  count             = var.chat_enabled ? 1 : 0
  security_group_id = aws_security_group.workers[0].id
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "worker_database" {
  count                        = var.chat_enabled ? 1 : 0
  security_group_id            = aws_security_group.workers[0].id
  referenced_security_group_id = aws_security_group.db.id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

# Keep the previously supplied MVP's worker resource identities when enabling count.
# These declarations do nothing in a deployment made from the original web-only repo.
moved {
  from = aws_security_group.workers
  to   = aws_security_group.workers[0]
}

moved {
  from = aws_vpc_security_group_egress_rule.worker_https
  to   = aws_vpc_security_group_egress_rule.worker_https[0]
}

moved {
  from = aws_vpc_security_group_egress_rule.worker_database
  to   = aws_vpc_security_group_egress_rule.worker_database[0]
}
