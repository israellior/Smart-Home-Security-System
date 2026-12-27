# ---------------------------------------------------------------------
# The database: Amazon DocumentDB since 2026-12-05 (MongoDB Atlas before
# that, deleted 2026-12-27).
#
# It lives in two private subnets: no route to the internet at all, and
# no NAT gateway either, because a database never starts a connection -
# it only answers the API server, inside the VPC. DocumentDB wants
# subnets in at least two zones, so that it could place a replica in the
# second if the first one failed.
#
# The subnets, the security group, its rule and the subnet group were
# created in the console and imported, while the account was on the Free
# Plan and could not create DocumentDB itself. The cluster came with the
# Paid Plan (2026-12-05).
#
# Serverless, because the smallest fixed instance (db.t4g.medium) costs
# about twice its floor: 0.5 DCU is roughly $33 a month in eu-west-1, and
# this workload idles there. It cannot scale to zero.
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

# The cluster: storage, endpoints and settings. One serverless instance
# below does the work.
#
# Nobody types the admin password and it is in no file: AWS makes it and
# keeps it in Secrets Manager (manage_master_user_password), so Terraform's
# state holds only the secret's ARN. The API never uses it - it logs in
# with its own IAM role (MONGODB-AWS, see the README), so its MONGODB_URI
# carries no secret at all. The admin account is for creating that user
# and for restores.
#
# TLS is on through the default parameter group; clients verify the
# server against AWS's CA bundle, which the API image carries.
resource "aws_docdb_cluster" "main" {
  cluster_identifier = "porchlight"
  engine             = "docdb"
  engine_version     = "8.0.0"

  master_username             = "porchadmin"
  manage_master_user_password = true

  db_subnet_group_name   = aws_docdb_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.docdb.id]

  # The ceiling is a cost cap as much as a capacity: a runaway query can
  # cost at most 4 DCU, about $0.36 an hour. The floor is the minimum
  # DocumentDB allows.
  serverless_v2_scaling_configuration {
    min_capacity = 0.5
    max_capacity = 4
  }

  storage_encrypted = true
  # Standard, not I/O-optimized: I/O is $0.22 a million here, and this
  # workload's I/O is a rounding error next to the 10% higher DCU price.
  storage_type = "standard"

  # Backups up to the cluster's own size are free. Times in UTC, clear of
  # the doorbells' 3-4 am update window (01:00-02:00 UTC in Israel).
  backup_retention_period      = 7
  preferred_backup_window      = "22:00-23:00"
  preferred_maintenance_window = "sat:23:00-sun:00:00"

  # Deleting the database takes two deliberate steps, and leaves a
  # snapshot behind even then.
  deletion_protection       = true
  skip_final_snapshot       = false
  final_snapshot_identifier = "porchlight-final"
}

resource "aws_docdb_cluster_instance" "main" {
  identifier         = "porchlight-1"
  cluster_identifier = aws_docdb_cluster.main.id
  instance_class     = "db.serverless"
}
