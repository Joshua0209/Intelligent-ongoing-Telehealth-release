locals {
  pki_dir = var.pki_dir != null ? var.pki_dir : "${path.module}/.pki"

  # The same ports the compose stack uses, and the ports the gateway's upstreams name.
  service_ports = {
    ingest       = 8080
    device       = 8082
    provisioning = 8081
    query        = 8083
  }
  ca_port = 9000

  internal_domain = "${var.name}.internal"
  ca_url          = "https://ca.${local.internal_domain}:${local.ca_port}"

  # Devices dial the load balancer by name; with a hosted zone, by the stable names the CA certificate
  # was issued for. Query API clients use app.<domain> in the same way; that name is in the separate app
  # certificate (app-server.crt), so it can be added to an environment that predates it.
  custom_domain  = var.domain != null && var.route53_zone_id != null
  device_host    = local.custom_domain ? "device.${var.domain}" : aws_lb.devices.dns_name
  provision_host = local.custom_domain ? "provision.${var.domain}" : aws_lb.devices.dns_name
  app_host       = local.custom_domain ? "app.${var.domain}" : aws_lb.devices.dns_name
}
