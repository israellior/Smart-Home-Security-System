# ---------------------------------------------------------------------
# Redis: the noticeboard the two servers share while the backend is
# rewritten (docs/backend-rewrite-plan.md, "Live connections").
#
# The Python server publishes live news for the browsers' sockets, which
# Node holds and passes on, and orders for the live connections Node
# still keeps; its copies also take leases, so that one copy does a job
# meant to be done once (the hourly clean-up, the update round). None of
# it is kept: a message is gone once delivered and a lease ends on its
# own, so there is nothing to back up.
#
# ElastiCache Serverless for Valkey: billed for what it holds (100 MB at
# least, about $6.86 a month in Ireland) and the work it does, which at a
# few messages a minute is cents. Encrypted in transit always.
#
# Each server signs in as its own Redis user with its AWS role, as each
# signs in to the database: the password is a pass the server signs
# itself, good for 15 minutes (porchlight-server/src/porchlight/shared/
# redis.py and porchlight-backend/src/signaling/awsPass.js). No password
# exists to be kept, leaked or changed. The Python server's worker
# (worker.tf) is a third user with the same access. The bench gives the
# api and Node the same access (porchlight-server/contract-tests/bench/
# compose.yaml), so a command this access refuses fails there first.
# ---------------------------------------------------------------------

locals {
  redis_cache = "porchlight"
  # Only porchlight: keys and channels, and no command Valkey counts as
  # dangerous (INFO, KEYS, FLUSHALL, CONFIG, CLIENT KILL, ...). The leases
  # are SET on porchlight:lease:*, the news SPUBLISH/SSUBSCRIBE on
  # porchlight:browsers. Written as AWS stores it: resetchannels (no
  # channels but those listed) is Valkey's default, and AWS adds it.
  redis_access = "on ~porchlight:* resetchannels &porchlight:* +@all -@dangerous"
  redis_url    = "${aws_elasticache_serverless_cache.main.endpoint[0].address}:${aws_elasticache_serverless_cache.main.endpoint[0].port}"
}

# IAM sign-in needs the user's name and ID to be the same.
resource "aws_elasticache_user" "server" {
  user_id       = "porchlight-server"
  user_name     = "porchlight-server"
  engine        = "valkey"
  access_string = local.redis_access

  authentication_mode {
    type = "iam"
  }
}

resource "aws_elasticache_user" "api" {
  user_id       = "porchlight-api"
  user_name     = "porchlight-api"
  engine        = "valkey"
  access_string = local.redis_access

  authentication_mode {
    type = "iam"
  }
}

# The Python worker (worker.tf, step 4, module 8).
resource "aws_elasticache_user" "worker" {
  user_id       = "porchlight-worker"
  user_name     = "porchlight-worker"
  engine        = "valkey"
  access_string = local.redis_access

  authentication_mode {
    type = "iam"
  }
}

# A Valkey user group needs no "default" user, and with one attached the
# cache has none: nobody gets in without signing in as one of these.
resource "aws_elasticache_user_group" "main" {
  user_group_id = "porchlight"
  engine        = "valkey"
  user_ids = [
    aws_elasticache_user.server.user_id, aws_elasticache_user.api.user_id, aws_elasticache_user.worker.user_id,
  ]
}

resource "aws_security_group" "redis" {
  name        = "porchlight-redis"
  description = "Redis: only the two servers may connect"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "porchlight-redis" }
}

resource "aws_vpc_security_group_ingress_rule" "redis_from_server" {
  security_group_id            = aws_security_group.redis.id
  referenced_security_group_id = aws_security_group.server.id
  ip_protocol                  = "tcp"
  from_port                    = 6379
  to_port                      = 6379
}

resource "aws_vpc_security_group_ingress_rule" "redis_from_api" {
  security_group_id            = aws_security_group.redis.id
  referenced_security_group_id = aws_security_group.api.id
  ip_protocol                  = "tcp"
  from_port                    = 6379
  to_port                      = 6379
}

# The Python worker's. (The group's description still says "the two
# servers": AWS can't change a description, so Terraform would replace
# the group, which the cache is using.)
resource "aws_vpc_security_group_ingress_rule" "redis_from_worker" {
  security_group_id            = aws_security_group.redis.id
  referenced_security_group_id = aws_security_group.worker.id
  ip_protocol                  = "tcp"
  from_port                    = 6379
  to_port                      = 6379
}

resource "aws_elasticache_serverless_cache" "main" {
  name                 = local.redis_cache
  description          = "Live news and leases between the servers"
  engine               = "valkey"
  major_engine_version = "9"
  user_group_id        = aws_elasticache_user_group.main.user_group_id
  # In the database's private subnets: no route to or from the internet.
  subnet_ids         = [aws_subnet.private_a.id, aws_subnet.private_b.id]
  security_group_ids = [aws_security_group.redis.id]
  # Nothing in it is worth a backup.
  snapshot_retention_limit = 0

  # A ceiling on the bill, far above the load: 1 GB is the smallest
  # storage cap allowed (it holds a few kilobytes), and 1,000 ECPUs a
  # second, the smallest work cap, is some thousand times a busy minute's
  # news. At both caps all month it would still be under $80.
  cache_usage_limits {
    data_storage {
      maximum = 1
      unit    = "GB"
    }
    ecpu_per_second {
      maximum = 1000
    }
  }
}

# Signing in: each role may connect to this cache as its own user only.
resource "aws_iam_role_policy" "server_task_redis" {
  name = "redis"
  role = aws_iam_role.server_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "SignInToRedis"
      Effect   = "Allow"
      Action   = "elasticache:Connect"
      Resource = [aws_elasticache_serverless_cache.main.arn, aws_elasticache_user.server.arn]
    }]
  })
}

resource "aws_iam_role_policy" "worker_task_redis" {
  name = "redis"
  role = aws_iam_role.worker_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "SignInToRedis"
      Effect   = "Allow"
      Action   = "elasticache:Connect"
      Resource = [aws_elasticache_serverless_cache.main.arn, aws_elasticache_user.worker.arn]
    }]
  })
}

resource "aws_iam_role_policy" "api_redis" {
  name = "redis"
  role = aws_iam_role.api.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "SignInToRedis"
      Effect   = "Allow"
      Action   = "elasticache:Connect"
      Resource = [aws_elasticache_serverless_cache.main.arn, aws_elasticache_user.api.arn]
    }]
  })
}

# Node's two settings, read at each release (deploy.sh). The Python
# server's are in its task definition (server.tf). Neither is a secret.
resource "aws_ssm_parameter" "redis_url" {
  name  = "${local.param_prefix}/app/REDIS_URL"
  type  = "String"
  value = "rediss://${aws_elasticache_user.api.user_name}@${local.redis_url}"
}

resource "aws_ssm_parameter" "redis_iam_cache" {
  name  = "${local.param_prefix}/app/REDIS_IAM_CACHE"
  type  = "String"
  value = aws_elasticache_serverless_cache.main.name
}
