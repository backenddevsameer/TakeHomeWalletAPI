resource "aws_vpc" "wallet" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
}

resource "aws_internet_gateway" "wallet" { vpc_id = aws_vpc.wallet.id }

resource "aws_subnet" "public" {
  for_each          = local.zone_index
  vpc_id            = aws_vpc.wallet.id
  availability_zone = each.key
  cidr_block        = cidrsubnet(var.vpc_cidr, 3, each.value)
}

resource "aws_subnet" "tasks" {
  for_each          = local.zone_index
  vpc_id            = aws_vpc.wallet.id
  availability_zone = each.key
  cidr_block        = cidrsubnet(var.vpc_cidr, 3, each.value + 2)
}

resource "aws_subnet" "database" {
  for_each          = local.zone_index
  vpc_id            = aws_vpc.wallet.id
  availability_zone = each.key
  cidr_block        = cidrsubnet(var.vpc_cidr, 3, each.value + 4)
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.wallet.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.wallet.id
  }
}

resource "aws_route_table_association" "public" {
  for_each       = aws_subnet.public
  subnet_id      = each.value.id
  route_table_id = aws_route_table.public.id
}

resource "aws_eip" "nat" {
  for_each = local.zone_index
  domain   = "vpc"
}

resource "aws_nat_gateway" "wallet" {
  for_each      = local.zone_index
  allocation_id = aws_eip.nat[each.key].id
  subnet_id     = aws_subnet.public[each.key].id
  depends_on    = [aws_internet_gateway.wallet, aws_route_table_association.public]
}

resource "aws_route_table" "tasks" {
  for_each = local.zone_index
  vpc_id   = aws_vpc.wallet.id
  route {
    cidr_block     = "0.0.0.0/0"
    nat_gateway_id = aws_nat_gateway.wallet[each.key].id
  }
}

resource "aws_route_table_association" "tasks" {
  for_each       = aws_subnet.tasks
  subnet_id      = each.value.id
  route_table_id = aws_route_table.tasks[each.key].id
}

resource "aws_route_table" "database" { vpc_id = aws_vpc.wallet.id }

resource "aws_route_table_association" "database" {
  for_each       = aws_subnet.database
  subnet_id      = each.value.id
  route_table_id = aws_route_table.database.id
}

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.wallet.id
  service_name      = "com.amazonaws.${var.aws_region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [for table in aws_route_table.tasks : table.id]
}

resource "aws_security_group" "alb" {
  name   = "${var.name}-alb"
  vpc_id = aws_vpc.wallet.id
}

resource "aws_security_group" "api" {
  name   = "${var.name}-api"
  vpc_id = aws_vpc.wallet.id
}

resource "aws_security_group" "jobs" {
  name   = "${var.name}-jobs"
  vpc_id = aws_vpc.wallet.id
}

resource "aws_security_group" "database" {
  name   = "${var.name}-database"
  vpc_id = aws_vpc.wallet.id
}

resource "aws_vpc_security_group_ingress_rule" "client_https" {
  for_each          = var.client_cidrs
  security_group_id = aws_security_group.alb.id
  cidr_ipv4         = each.value
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_egress_rule" "alb_to_api" {
  security_group_id            = aws_security_group.alb.id
  referenced_security_group_id = aws_security_group.api.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

resource "aws_vpc_security_group_ingress_rule" "api_from_alb" {
  security_group_id            = aws_security_group.api.id
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

locals {
  workload_groups = { api = aws_security_group.api.id, jobs = aws_security_group.jobs.id }
}

resource "aws_vpc_security_group_egress_rule" "workload_https" {
  for_each          = local.workload_groups
  security_group_id = each.value
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_egress_rule" "workload_to_database" {
  for_each                     = local.workload_groups
  security_group_id            = each.value
  referenced_security_group_id = aws_security_group.database.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

resource "aws_vpc_security_group_ingress_rule" "database_from_workload" {
  for_each                     = local.workload_groups
  security_group_id            = aws_security_group.database.id
  referenced_security_group_id = each.value
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}
