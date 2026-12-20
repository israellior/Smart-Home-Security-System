# The load balancer in front of the API: step 4, phase B of the backend
# rewrite. While the backend moves from Node to Python a module at a time,
# this is what sends each route to the server that owns it. Today
# everything goes to Node, through Caddy on the server; a listener rule
# per module will send that module's paths to the Python service when it
# moves.
#
# TLS ends here, with an ACM certificate (free, renewed by AWS). Caddy
# takes the ALB's traffic as plain HTTP on 8080, which only the ALB can
# reach, and adds the security headers and compression as before. Caddy's
# own HTTPS site on the Elastic IP stays up as the way back: set
# api_via_load_balancer to false and the DNS record points at it again.
#
# About $27 a month: the ALB's hours, a fraction of an LCU, and the two
# public IPv4 addresses it holds.

# An ALB needs subnets in two availability zones. The server stays in the
# first; this one holds only the ALB's second node. It shares the public
# route table, so it reaches the internet the same way.
resource "aws_subnet" "public_b" {
  vpc_id            = aws_vpc.main.id
  cidr_block        = "10.20.2.0/24"
  availability_zone = data.aws_availability_zones.available.names[1]
  tags              = { Name = "porchlight-prod-public-b" }
}

resource "aws_route_table_association" "public_b" {
  subnet_id      = aws_subnet.public_b.id
  route_table_id = aws_route_table.public.id
}

# ---------------------------------------------------------------------
# Who may talk to whom: anyone to the ALB on 80 and 443; the ALB only to
# the server's internal port.
# ---------------------------------------------------------------------

resource "aws_security_group" "alb" {
  name        = "porchlight-alb"
  description = "HTTP and HTTPS in from anywhere; out only to the API's internal port"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "porchlight-alb" }
}

# 80 only redirects to HTTPS (the listener below).
resource "aws_vpc_security_group_ingress_rule" "alb_http" {
  security_group_id = aws_security_group.alb.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_ingress_rule" "alb_https" {
  security_group_id = aws_security_group.alb.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

# Requests and health checks, to Caddy's plain-HTTP site.
resource "aws_vpc_security_group_egress_rule" "alb_to_api" {
  security_group_id            = aws_security_group.alb.id
  referenced_security_group_id = aws_security_group.api.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

# Plain HTTP, so only from the ALB: nothing on the internet reaches 8080,
# and nothing reaches Node without TLS on the way in.
resource "aws_vpc_security_group_ingress_rule" "api_from_alb" {
  security_group_id            = aws_security_group.api.id
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

# ---------------------------------------------------------------------
# The certificate, validated through Cloudflare like the web app's.
# ---------------------------------------------------------------------

resource "aws_acm_certificate" "api" {
  domain_name       = local.api_host
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true
  }
}

resource "cloudflare_dns_record" "api_cert_validation" {
  for_each = {
    for o in aws_acm_certificate.api.domain_validation_options : o.domain_name => o
  }

  zone_id = var.cloudflare_zone_id
  name    = trimsuffix(each.value.resource_record_name, ".")
  type    = each.value.resource_record_type
  content = trimsuffix(each.value.resource_record_value, ".")
  ttl     = 300
  proxied = false
}

resource "aws_acm_certificate_validation" "api" {
  certificate_arn         = aws_acm_certificate.api.arn
  validation_record_fqdns = [for r in cloudflare_dns_record.api_cert_validation : r.name]
}

# ---------------------------------------------------------------------
# The load balancer
# ---------------------------------------------------------------------

resource "aws_lb" "api" {
  name               = "porchlight-api"
  load_balancer_type = "application"
  internal           = false
  subnets            = [aws_subnet.public.id, aws_subnet.public_b.id]
  security_groups    = [aws_security_group.alb.id]

  # The browsers' /signal socket pings every 30 seconds, inside this.
  idle_timeout = 60

  # A header whose name isn't letters, digits and hyphens is dropped
  # rather than passed on, so no oddly spelled header can reach the
  # servers. The app and the doorbell send only standard names.
  drop_invalid_header_fields = true

  # Like the server's termination protection: a stray delete is refused,
  # Terraform's included, until this is turned off on purpose.
  enable_deletion_protection = true

  tags = { Name = "porchlight-api" }
}

# Node, through Caddy's plain-HTTP site. Health is Node's own check, so a
# Node that's down shows as unhealthy here (and in the alarm below).
resource "aws_lb_target_group" "node" {
  name        = "porchlight-node"
  vpc_id      = aws_vpc.main.id
  target_type = "instance"
  protocol    = "HTTP"
  port        = 8080

  # Node's deploys stop and start the one copy; there's nothing to drain
  # to, so waiting the default five minutes would only slow a rebuild.
  deregistration_delay = 30

  health_check {
    path                = "/api/health"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  tags = { Name = "porchlight-node" }
}

resource "aws_lb_target_group_attachment" "node" {
  target_group_arn = aws_lb_target_group.node.arn
  target_id        = aws_instance.api.id
  port             = 8080
}

# TLS 1.2 and 1.3 with forward-secret AES-GCM only, and post-quantum key
# exchange where the client offers it: the same as Caddy gives today.
resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.api.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-Res-PQ-2025-09"
  certificate_arn   = aws_acm_certificate_validation.api.certificate_arn

  # Everything to Node until a module moves; a moved module gets a rule.
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.node.arn
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.api.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "redirect"

    redirect {
      protocol    = "HTTPS"
      port        = "443"
      status_code = "HTTP_301"
    }
  }
}

# No healthy Node behind the ALB for two minutes running. With a single
# target the ALB still sends to it (it fails open), so this is the only
# place an unhealthy Node shows up.
resource "aws_cloudwatch_metric_alarm" "node_unhealthy" {
  alarm_name        = "porchlight-node-unhealthy"
  alarm_description = "The load balancer sees no healthy Node API for two minutes. Check the server and its last deploy (Caddy's 8080 site, then Node's /api/health)."

  namespace   = "AWS/ApplicationELB"
  metric_name = "HealthyHostCount"
  dimensions = {
    LoadBalancer = aws_lb.api.arn_suffix
    TargetGroup  = aws_lb_target_group.node.arn_suffix
  }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 2
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"

  alarm_actions = [aws_sns_topic.alerts.arn]
  ok_actions    = [aws_sns_topic.alerts.arn]
}
