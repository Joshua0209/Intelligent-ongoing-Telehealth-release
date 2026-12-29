# The entrance: the AWS counterpart of deploy/gateway.conf, plus the browser listener.
#
#   :8443  mTLS verify against the project CA. Serial and subject of the verified certificate reach the
#          services as X-Amzn-Mtls-Clientcert-* headers. Only the three device paths are routed.
#   :8444  TLS only, for the one pairing request that comes before the Pi has a certificate.
#   :8445  TLS only, the Query API: /api/* goes to it, and it authenticates bearer tokens itself.
#
# :8443 and :8444 present the `devices` certificate; :8445 presents the `app` one. Grafana for browsers is not here:
# it sits behind CloudFront, which presents a public certificate (grafana.tf).
#
# A request that matches no rule gets 404 from the listener, as `location / { return 404; }` does locally.
# A handshake without a verifiable certificate never reaches HTTP, so the Pi sees a closed connection and
# retries like after any outage instead of quarantining its batches.

resource "aws_s3_bucket" "trust" {
  bucket_prefix = "${var.name}-trust-"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "trust" {
  bucket                  = aws_s3_bucket.trust.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "trust" {
  bucket = aws_s3_bucket.trust.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_object" "trust_bundle" {
  bucket      = aws_s3_bucket.trust.id
  key         = "client-ca.pem"
  source      = "${local.pki_dir}/client-ca.pem"
  source_hash = filemd5("${local.pki_dir}/client-ca.pem")

  depends_on = [aws_s3_bucket_versioning.trust]
}

resource "aws_lb_trust_store" "devices" {
  name                                     = "${var.name}-devices"
  ca_certificates_bundle_s3_bucket         = aws_s3_bucket.trust.id
  ca_certificates_bundle_s3_key            = aws_s3_object.trust_bundle.key
  ca_certificates_bundle_s3_object_version = aws_s3_object.trust_bundle.version_id
}

# The server certificates are signed by the project CA, which the Pi already trusts (the root is what
# `enroll` pins), so no public certificate or domain is required.
#
# Two certificates, from the same intermediate, so the name Query API clients see can change without touching what
# enrolled Pis connect to: `devices` for 8443 and 8444, `app` for 8445. renew-server-cert.sh --role app replaces
# only app-server.*; --role device (a yearly renewal) only server.*.
resource "aws_acm_certificate" "devices" {
  private_key       = file("${local.pki_dir}/server.key")
  certificate_body  = file("${local.pki_dir}/server.crt")
  certificate_chain = file("${local.pki_dir}/server-chain.crt")

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_acm_certificate" "app" {
  private_key       = file("${local.pki_dir}/app-server.key")
  certificate_body  = file("${local.pki_dir}/app-server.crt")
  certificate_chain = file("${local.pki_dir}/app-server-chain.crt")

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_lb" "devices" {
  name                       = "${var.name}-devices"
  load_balancer_type         = "application"
  internal                   = false
  subnets                    = aws_subnet.public[*].id
  security_groups            = [aws_security_group.alb.id]
  drop_invalid_header_fields = true
  enable_deletion_protection = false
}

resource "aws_lb_target_group" "service" {
  for_each = { for name, service in local.services : name => service if service.balanced }

  name                 = "${var.name}-${each.key}"
  vpc_id               = aws_vpc.main.id
  target_type          = "ip"
  protocol             = "HTTP"
  port                 = each.value.port
  deregistration_delay = 10

  health_check {
    path                = each.value.health_path
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "device" {
  load_balancer_arn = aws_lb.devices.arn
  port              = var.device_port
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = aws_acm_certificate.devices.arn

  mutual_authentication {
    mode                             = "verify"
    trust_store_arn                  = aws_lb_trust_store.devices.arn
    ignore_client_certificate_expiry = false
    advertise_trust_store_ca_names   = "off"
  }

  default_action {
    type = "fixed-response"

    fixed_response {
      content_type = "application/json"
      message_body = "{\"status\":\"not_found\"}"
      status_code  = "404"
    }
  }
}

resource "aws_lb_listener" "provision" {
  load_balancer_arn = aws_lb.devices.arn
  port              = var.provision_port
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = aws_acm_certificate.devices.arn

  default_action {
    type = "fixed-response"

    fixed_response {
      content_type = "application/json"
      message_body = "{\"status\":\"not_found\"}"
      status_code  = "404"
    }
  }
}

resource "aws_lb_listener" "query" {
  load_balancer_arn = aws_lb.devices.arn
  port              = var.query_port
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = aws_acm_certificate.app.arn

  default_action {
    type = "fixed-response"

    fixed_response {
      content_type = "application/json"
      message_body = "{\"status\":\"not_found\"}"
      status_code  = "404"
    }
  }
}

locals {
  device_routes = {
    "/v1/telemetry/batches"  = { service = "ingest", priority = 10 }
    "/v1/heartbeat"          = { service = "device", priority = 20 }
    "/v1/certificates/renew" = { service = "provisioning", priority = 30 }
  }
}

resource "aws_lb_listener_rule" "device" {
  for_each = local.device_routes

  listener_arn = aws_lb_listener.device.arn
  priority     = each.value.priority

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.service[each.value.service].arn
  }

  condition {
    path_pattern {
      values = [each.key]
    }
  }
}

resource "aws_lb_listener_rule" "provision" {
  listener_arn = aws_lb_listener.provision.arn
  priority     = 10

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.service["provisioning"].arn
  }

  condition {
    path_pattern {
      values = ["/v1/provision"]
    }
  }
}

resource "aws_lb_listener_rule" "query" {
  listener_arn = aws_lb_listener.query.arn
  priority     = 10

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.service["query"].arn
  }

  condition {
    path_pattern {
      values = ["/api/*"]
    }
  }
}

resource "aws_route53_record" "device" {
  for_each = local.custom_domain ? { device = "device.${var.domain}", provision = "provision.${var.domain}" } : {}

  zone_id = var.route53_zone_id
  name    = each.value
  type    = "A"

  alias {
    name                   = aws_lb.devices.dns_name
    zone_id                = aws_lb.devices.zone_id
    evaluate_target_health = false
  }
}

resource "aws_route53_record" "app" {
  count = local.custom_domain ? 1 : 0

  zone_id = var.route53_zone_id
  name    = "app.${var.domain}"
  type    = "A"

  alias {
    name                   = aws_lb.devices.dns_name
    zone_id                = aws_lb.devices.zone_id
    evaluate_target_health = false
  }
}
