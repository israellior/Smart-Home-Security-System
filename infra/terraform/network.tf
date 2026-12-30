# A VPC of our own rather than the account's default one, so everything
# the server depends on is declared here and a `terraform destroy` leaves
# nothing behind.
#
# The server's copies (ECS, server.tf and worker.tf) sit in the two public
# subnets, this one and loadbalancer.tf's, with public addresses and
# nothing let in but the ALB's requests. Private subnets would need a NAT
# gateway to reach the push services and the rest - about $32 a month, more
# than a copy - to protect copies that already accept nothing else.
#
# The database is different: it never needs to reach out, so its two
# private subnets (database.tf) need no NAT gateway at all.

data "aws_availability_zones" "available" {
  state = "available"
}

resource "aws_vpc" "main" {
  cidr_block           = "10.20.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "porchlight-prod" }
}

resource "aws_internet_gateway" "main" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "porchlight-prod" }
}

resource "aws_subnet" "public" {
  vpc_id            = aws_vpc.main.id
  cidr_block        = "10.20.1.0/24"
  availability_zone = data.aws_availability_zones.available.names[0]
  tags              = { Name = "porchlight-prod-public" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.main.id
  }

  tags = { Name = "porchlight-prod-public" }
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}
