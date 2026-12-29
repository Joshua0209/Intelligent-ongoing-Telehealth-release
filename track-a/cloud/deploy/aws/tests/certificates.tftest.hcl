# Offline checks of which certificate each listener presents. The device and pairing listeners keep the
# certificate enrolled Pis connect to; the browser and Query API listeners have their own, so renewing it
# (renew-server-cert.sh --role app) cannot reach device enrollment. Run with `sh tests/run.sh`.

mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = {
      names = ["ap-east-2a", "ap-east-2b", "ap-east-2c"]
    }
  }

  mock_data "aws_ssm_parameter" {
    defaults = {
      insecure_value = "ami-0123456789abcdef0"
    }
  }

  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }

  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-east-2:123456789012:loadbalancer/app/mock/1" }
  }

  mock_resource "aws_lb_trust_store" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-east-2:123456789012:truststore/mock/1" }
  }

  mock_resource "aws_lb_listener" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-east-2:123456789012:listener/app/mock/1/1" }
  }

  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-east-2:123456789012:targetgroup/mock/1" }
  }

  mock_resource "aws_service_discovery_service" {
    defaults = { arn = "arn:aws:servicediscovery:ap-east-2:123456789012:service/srv-mock" }
  }
}

mock_provider "random" {}

# The two certificates must have different ARNs, or the comparisons below could not tell them apart.
override_resource {
  target = aws_acm_certificate.devices
  values = { arn = "arn:aws:acm:ap-east-2:123456789012:certificate/devices" }
}

override_resource {
  target = aws_acm_certificate.app
  values = { arn = "arn:aws:acm:ap-east-2:123456789012:certificate/app" }
}

variables {
  image_tag = "test"
}

run "device_and_pairing_listeners_keep_the_device_certificate" {
  command = apply

  assert {
    condition     = aws_lb_listener.device.certificate_arn == aws_acm_certificate.devices.arn
    error_message = "the mTLS listener presents the certificate enrolled Pis already accept"
  }

  assert {
    condition     = aws_lb_listener.provision.certificate_arn == aws_acm_certificate.devices.arn
    error_message = "the pairing listener presents the same certificate as the mTLS listener"
  }

  assert {
    condition     = aws_acm_certificate.devices.certificate_body == file("${var.pki_dir}/server.crt") && aws_acm_certificate.devices.certificate_chain == file("${var.pki_dir}/server-chain.crt")
    error_message = "the device certificate comes from server.crt and server-chain.crt, which the app certificate renewal never writes"
  }
}

run "the_query_listener_uses_its_own_certificate" {
  command = apply

  assert {
    condition     = aws_lb_listener.query.certificate_arn == aws_acm_certificate.app.arn
    error_message = "the Query API listener presents the app certificate"
  }

  assert {
    condition     = aws_acm_certificate.app.arn != aws_acm_certificate.devices.arn
    error_message = "rotating the app certificate must be a different ACM resource from the device certificate"
  }

  assert {
    condition     = aws_acm_certificate.app.certificate_body == file("${var.pki_dir}/app-server.crt") && aws_acm_certificate.app.certificate_chain == file("${var.pki_dir}/app-server-chain.crt")
    error_message = "the app certificate comes from the app-server.* files that renew-server-cert.sh --role app writes"
  }
}

run "the_trust_store_belongs_to_the_device_listener_alone" {
  command = apply

  assert {
    condition     = one(aws_lb_listener.device.mutual_authentication).trust_store_arn == aws_lb_trust_store.devices.arn
    error_message = "the device listener verifies clients against the trust store built from client-ca.pem"
  }

  assert {
    condition     = alltrue([for l in [aws_lb_listener.provision, aws_lb_listener.query] : length(l.mutual_authentication) == 0 || one(l.mutual_authentication).mode != "verify"])
    error_message = "only the device listener verifies client certificates"
  }
}
