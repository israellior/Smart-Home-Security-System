# ---------------------------------------------------------------------
# The database: Amazon DocumentDB (MongoDB Atlas until the move to AWS).
#
# It lives in two private subnets: no route to the internet at all, and
# no NAT gateway either, because a database never starts a connection -
# it only answers the API server, inside the VPC. DocumentDB wants
# subnets in at least two zones, so that it could place a replica in the
# second if the first one failed.
#
# The subnets, the security group, its rule and the subnet group were
# created in the console and imported. The cluster itself waits: a Free
# Plan account may not create DocumentDB at all, so it comes when the
# account moves to the Paid Plan. Until then the database is still Atlas,
# and these cost nothing.
# ---------------------------------------------------------------------

# No route table of their own: they fall to the VPC's main one, which
# knows nothing but the VPC itself (`local`). That is what makes a subnet
# private - not a setting on the subnet, but having no route to an
# internet gateway.
resource "aws_subnet" "private_a" {
  vpc_id            = aws_vpc.main.id
  cidr_block        = "10.20.11.0/24"
  availability_zone = data.aws_availability_zones.available.names[0]
  tags              = { Name = "porchlight-prod-private-a" }
}

resource "aws_subnet" "private_b" {
  vpc_id            = aws_vpc.main.id
  cidr_block        = "10.20.12.0/24"
  availability_zone = data.aws_availability_zones.available.names[1]
  tags              = { Name = "porchlight-prod-private-b" }
}

resource "aws_security_group" "docdb" {
  name        = "porchlight-docdb"
  description = "DocumentDB: only the API server may connect"
  vpc_id      = aws_vpc.main.id
}

# The one rule. The source is the API server's security group rather
# than an address: an instance that is replaced keeps the same group, and
# with it its access. No egress rules at all - the database never opens a
# connection of its own.
resource "aws_vpc_security_group_ingress_rule" "docdb_from_api" {
  security_group_id            = aws_security_group.docdb.id
  referenced_security_group_id = aws_security_group.api.id
  ip_protocol                  = "tcp"
  from_port                    = 27017
  to_port                      = 27017
}

# Which subnets DocumentDB may place the cluster in.
resource "aws_docdb_subnet_group" "main" {
  name        = "porchlight-docdb"
  description = "Private subnets for DocumentDB"
  subnet_ids  = [aws_subnet.private_a.id, aws_subnet.private_b.id]
}
