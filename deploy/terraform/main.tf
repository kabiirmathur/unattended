# One cloud target: AWS. Checked (fmt, validate) in CI, never applied: the project runs locally for free.
#
# Shape: a private VPC; Postgres 16 on RDS (pgvector is built in); three Fargate services that each log in as
# their own database role (gateway, chat front door with the agent, payments worker). Nothing is public: the clinic's
# website reaching the chat service, and staff reaching the review page, go through whatever private entry the clinic
# uses (not modelled here). Secrets live in Secrets Manager and reach tasks as environment secrets, never in this code.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.80" }
  }
}

provider "aws" {
  region = var.region
}

data "aws_availability_zones" "up" {
  state = "available"
}

locals {
  name = "unattended-${var.env}"
  azs  = slice(data.aws_availability_zones.up.names, 0, 2)
  services = {
    gateway  = { cmd = ["python", "-m", "unattended.gateway", "--port", "8780"], port = 8780 }
    chat     = { cmd = ["python", "-m", "unattended.chat", "--port", "8790"], port = 8790 }
    payments = { cmd = ["python", "-m", "unattended.payments", "--name", "pay-aws"], port = 0 }
  }
}

# ---------------------------------------------------------------- network: nothing has a public IP
resource "aws_vpc" "main" {
  cidr_block           = "10.40.0.0/16"
  enable_dns_hostnames = true
  tags                 = { Name = local.name }
}

resource "aws_subnet" "private" {
  count             = 2
  vpc_id            = aws_vpc.main.id
  cidr_block        = cidrsubnet(aws_vpc.main.cidr_block, 4, count.index)
  availability_zone = local.azs[count.index]
  tags              = { Name = "${local.name}-private-${count.index}" }
}

resource "aws_subnet" "public" {
  count                   = 2
  vpc_id                  = aws_vpc.main.id
  cidr_block              = cidrsubnet(aws_vpc.main.cidr_block, 4, count.index + 8)
  availability_zone       = local.azs[count.index]
  map_public_ip_on_launch = false
  tags                    = { Name = "${local.name}-public-${count.index}" }
}

resource "aws_internet_gateway" "igw" {
  vpc_id = aws_vpc.main.id
}

resource "aws_eip" "nat" {
  domain = "vpc"
}

resource "aws_nat_gateway" "nat" {
  allocation_id = aws_eip.nat.id
  subnet_id     = aws_subnet.public[0].id
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.igw.id
  }
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.main.id
  route {
    cidr_block     = "0.0.0.0/0"
    nat_gateway_id = aws_nat_gateway.nat.id # outbound only: Stripe and the model API
  }
}

resource "aws_route_table_association" "public" {
  count          = 2
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_route_table_association" "private" {
  count          = 2
  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private.id
}

# ---------------------------------------------------------------- security groups: who may talk to whom
resource "aws_security_group" "tasks" {
  name_prefix = "${local.name}-tasks-"
  vpc_id      = aws_vpc.main.id
  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = [aws_vpc.main.cidr_block]
  }
  egress {
    from_port   = 8780
    to_port     = 8780
    protocol    = "tcp"
    cidr_blocks = [aws_vpc.main.cidr_block]
  }
}

resource "aws_security_group_rule" "gateway_from_tasks_and_lb" {
  type                     = "ingress"
  security_group_id        = aws_security_group.tasks.id
  from_port                = 8780
  to_port                  = 8780
  protocol                 = "tcp"
  source_security_group_id = aws_security_group.tasks.id
}

resource "aws_security_group_rule" "chat_from_tasks" {
  type                     = "ingress"
  security_group_id        = aws_security_group.tasks.id
  from_port                = 8790
  to_port                  = 8790
  protocol                 = "tcp"
  source_security_group_id = aws_security_group.tasks.id
}

resource "aws_security_group" "db" {
  name_prefix = "${local.name}-db-"
  vpc_id      = aws_vpc.main.id
  ingress {
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.tasks.id]
  }
}

# ---------------------------------------------------------------- database
resource "aws_db_subnet_group" "db" {
  name       = local.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_parameter_group" "pg16" {
  name   = local.name
  family = "postgres16"
  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
  parameter {
    name  = "log_statement"
    value = "ddl"
  }
}

resource "aws_db_instance" "pg" {
  identifier                   = local.name
  engine                       = "postgres"
  engine_version               = "16"
  instance_class               = var.db_class
  allocated_storage            = 20
  storage_encrypted            = true
  username                     = "ua_admin"
  manage_master_user_password  = true # RDS keeps it in Secrets Manager; nobody types it
  db_subnet_group_name         = aws_db_subnet_group.db.name
  vpc_security_group_ids       = [aws_security_group.db.id]
  parameter_group_name         = aws_db_parameter_group.pg16.name
  publicly_accessible          = false
  backup_retention_period      = 7
  deletion_protection          = var.env == "prod"
  skip_final_snapshot          = var.env != "prod"
  performance_insights_enabled = true
}

# ---------------------------------------------------------------- secrets (values are set outside Terraform)
resource "aws_secretsmanager_secret" "app" {
  for_each = toset(["stripe-test-key", "role-password", "admin-token", "model-api-key"])
  name     = "${local.name}/${each.key}"
}

# ---------------------------------------------------------------- compute
resource "aws_ecs_cluster" "main" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "svc" {
  for_each          = local.services
  name              = "/${local.name}/${each.key}"
  retention_in_days = 30
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "exec" {
  name               = "${local.name}-exec"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

data "aws_iam_policy_document" "read_secrets" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [for s in aws_secretsmanager_secret.app : s.arn]
  }
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = [for g in aws_cloudwatch_log_group.svc : "${g.arn}:*"]
  }
  statement {
    actions   = ["ecr:GetAuthorizationToken", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "exec" {
  role   = aws_iam_role.exec.id
  policy = data.aws_iam_policy_document.read_secrets.json
}

resource "aws_ecs_task_definition" "svc" {
  for_each                 = local.services
  family                   = "${local.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.exec.arn
  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }
  container_definitions = jsonencode([{
    name         = each.key
    image        = var.image
    command      = each.value.cmd
    essential    = true
    portMappings = each.value.port > 0 ? [{ containerPort = each.value.port }] : []
    environment = [
      { name = "UA_PG_HOST", value = aws_db_instance.pg.address },
      { name = "UA_DB", value = "unattended" },
      { name = "UA_NOW", value = "real" },
      { name = "UA_MODEL", value = var.model },
      { name = "UA_GATEWAY_URL", value = "http://gateway.${local.name}.internal:8780" },
    ]
    secrets = [
      { name = "UA_ROLE_PASSWORD", valueFrom = aws_secretsmanager_secret.app["role-password"].arn },
      { name = "STRIPE_SECRET_KEY", valueFrom = aws_secretsmanager_secret.app["stripe-test-key"].arn },
      { name = "UA_ADMIN_TOKEN", valueFrom = aws_secretsmanager_secret.app["admin-token"].arn },
      { name = "MODEL_API_KEY", valueFrom = aws_secretsmanager_secret.app["model-api-key"].arn },
    ]
    readonlyRootFilesystem = true
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.svc[each.key].name
        awslogs-region        = var.region
        awslogs-stream-prefix = each.key
      }
    }
  }])
}

resource "aws_service_discovery_private_dns_namespace" "ns" {
  name = "${local.name}.internal"
  vpc  = aws_vpc.main.id
}

resource "aws_service_discovery_service" "gateway" {
  name = "gateway"
  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.ns.id
    dns_records {
      ttl  = 10
      type = "A"
    }
  }
}

resource "aws_ecs_service" "svc" {
  for_each        = local.services
  name            = each.key
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.svc[each.key].arn
  desired_count   = var.replicas[each.key]
  launch_type     = "FARGATE"
  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = false
  }
  dynamic "service_registries" {
    for_each = each.key == "gateway" ? [1] : []
    content {
      registry_arn = aws_service_discovery_service.gateway.arn
    }
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
}
