# Offline checks of the C5 module against a mocked AWS provider: nothing is created anywhere.
# Run with `sh tests/run.sh` from the module; no AWS credentials are needed.

mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = {
      names = ["ap-southeast-2a", "ap-southeast-2b", "ap-southeast-2c"]
    }
  }

  mock_data "aws_ssm_parameter" {
    defaults = {
      insecure_value = "ami-0123456789abcdef0"
    }
  }

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }

  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }

  # The provider validates ARN attributes even when mocked, so the ARNs other resources consume need a shape.
  mock_resource "aws_acm_certificate" {
    defaults = { arn = "arn:aws:acm:ap-southeast-2:123456789012:certificate/mock" }
  }

  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }

  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-southeast-2:123456789012:loadbalancer/app/mock/1" }
  }

  mock_data "aws_ec2_managed_prefix_list" {
    defaults = { id = "pl-0123456789abcdef0" }
  }

  mock_resource "aws_lb_trust_store" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-southeast-2:123456789012:truststore/mock/1" }
  }

  mock_resource "aws_lb_listener" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-southeast-2:123456789012:listener/app/mock/1/1" }
  }

  mock_resource "aws_service_discovery_service" {
    defaults = { arn = "arn:aws:servicediscovery:ap-southeast-2:123456789012:service/srv-mock" }
  }

  mock_resource "aws_ecs_cluster" {
    defaults = { arn = "arn:aws:ecs:ap-southeast-2:123456789012:cluster/mock" }
  }

  mock_resource "aws_ecs_task_definition" {
    defaults = {
      arn                  = "arn:aws:ecs:ap-southeast-2:123456789012:task-definition/mock:1"
      arn_without_revision = "arn:aws:ecs:ap-southeast-2:123456789012:task-definition/mock"
    }
  }
}

# Target groups must stay distinguishable: the routing checks compare which group a rule forwards to.
override_resource {
  target = aws_lb_target_group.service["ingest"]
  values = { arn = "arn:aws:elasticloadbalancing:ap-southeast-2:123456789012:targetgroup/ingest/1" }
}

override_resource {
  target = aws_lb_target_group.service["device"]
  values = { arn = "arn:aws:elasticloadbalancing:ap-southeast-2:123456789012:targetgroup/device/1" }
}

override_resource {
  target = aws_lb_target_group.service["provisioning"]
  values = { arn = "arn:aws:elasticloadbalancing:ap-southeast-2:123456789012:targetgroup/provisioning/1" }
}

override_resource {
  target = aws_lb_target_group.grafana
  values = { arn = "arn:aws:elasticloadbalancing:ap-southeast-2:123456789012:targetgroup/grafana/1" }
}

override_resource {
  target = aws_lb_target_group.service["query"]
  values = { arn = "arn:aws:elasticloadbalancing:ap-southeast-2:123456789012:targetgroup/query/1" }
}

# The two log groups must stay distinguishable: the checks compare which one Grafana may read.
override_resource {
  target = aws_cloudwatch_log_group.services
  values = { arn = "arn:aws:logs:ap-southeast-2:123456789012:log-group:/telehealth" }
}

override_resource {
  target = aws_cloudwatch_log_group.admin
  values = { arn = "arn:aws:logs:ap-southeast-2:123456789012:log-group:/telehealth-admin" }
}

# The roles must stay distinguishable: the checks compare which task may do what.
override_resource {
  target = aws_iam_role.grafana_task
  values = { arn = "arn:aws:iam::123456789012:role/telehealth-grafana-task" }
}

override_resource {
  target = aws_iam_role.admin
  values = { arn = "arn:aws:iam::123456789012:role/telehealth-admin" }
}

mock_provider "random" {}

variables {
  image_tag = "test"
}

run "devices_must_present_a_certificate_the_project_ca_signed" {
  command = apply

  assert {
    condition     = aws_lb_listener.device.port == 8443 && aws_lb_listener.device.protocol == "HTTPS"
    error_message = "the device listener is HTTPS on 8443, as in compose"
  }

  assert {
    condition     = one(aws_lb_listener.device.mutual_authentication).mode == "verify"
    error_message = "the device listener must verify client certificates, not pass them through"
  }

  assert {
    condition     = one(aws_lb_listener.device.mutual_authentication).ignore_client_certificate_expiry == false
    error_message = "expired client certificates must be refused at the handshake"
  }

  assert {
    condition     = one(aws_lb_listener.device.mutual_authentication).trust_store_arn == aws_lb_trust_store.devices.arn
    error_message = "the listener must verify against the module's trust store"
  }

  assert {
    condition     = aws_lb_listener.device.default_action[0].type == "fixed-response" && aws_lb_listener.device.default_action[0].fixed_response[0].status_code == "404"
    error_message = "a path nobody routed answers 404"
  }

  assert {
    condition     = aws_lb.devices.drop_invalid_header_fields == true
    error_message = "malformed headers must be dropped before they can imitate the forwarded certificate headers"
  }
}

run "the_pairing_listener_asks_for_no_certificate_and_routes_only_pairing" {
  command = apply

  assert {
    condition     = aws_lb_listener.provision.port == 8444 && aws_lb_listener.provision.protocol == "HTTPS"
    error_message = "the pairing listener is HTTPS on 8444, as in compose"
  }

  assert {
    condition     = !contains([for m in aws_lb_listener.provision.mutual_authentication : m.mode], "verify")
    error_message = "a Pi without a certificate must be able to pair"
  }

  assert {
    condition     = one(one(aws_lb_listener_rule.provision.condition).path_pattern).values == toset(["/v1/provision"])
    error_message = "only /v1/provision is routed on the pairing listener"
  }

  assert {
    condition     = aws_lb_listener_rule.provision.action[0].target_group_arn == aws_lb_target_group.service["provisioning"].arn
    error_message = "pairing goes to the provisioning service"
  }
}

run "device_paths_reach_the_same_services_as_in_the_local_gateway" {
  command = apply

  assert {
    condition     = aws_lb_listener_rule.device["/v1/telemetry/batches"].action[0].target_group_arn == aws_lb_target_group.service["ingest"].arn
    error_message = "telemetry goes to ingest"
  }

  assert {
    condition     = aws_lb_listener_rule.device["/v1/heartbeat"].action[0].target_group_arn == aws_lb_target_group.service["device"].arn
    error_message = "heartbeat goes to the device API"
  }

  assert {
    condition     = aws_lb_listener_rule.device["/v1/certificates/renew"].action[0].target_group_arn == aws_lb_target_group.service["provisioning"].arn
    error_message = "renewal goes to provisioning"
  }

  # deploy/gateway.conf is the specification of what the entrance exposes: same exact paths, same upstream ports.
  assert {
    condition     = toset(concat(keys(aws_lb_listener_rule.device), ["/v1/provision"])) == toset(flatten(regexall("location = (/[^ ]+) ", file("../gateway.conf"))))
    error_message = "the ALB routes exactly the paths deploy/gateway.conf proxies"
  }

  assert {
    condition = { for name, group in aws_lb_target_group.service : name => group.port } == {
      for match in regexall("server ([a-z]+):([0-9]+);", file("../gateway.conf")) : match[0] => tonumber(match[1])
    }
    error_message = "target group ports must equal the gateway's upstream ports"
  }

  assert {
    condition     = alltrue([for name, group in aws_lb_target_group.service : group.health_check[0].path == "/healthz"])
    error_message = "every service behind the devices ALB answers /healthz"
  }
}

run "services_see_only_the_stores_they_open" {
  command = apply

  assert {
    condition = alltrue([
      for name in ["ingest", "reconciler", "query"] :
      length(setintersection(
        [for s in jsondecode(aws_ecs_task_definition.service[name].container_definitions)[0].secrets : s.name],
        ["TELEHEALTH_DATABASE_URL", "TELEHEALTH_CONTROL_DATABASE_URL"]
      )) == 2
    ])
    error_message = "ingest, the reconciler and the query API use both stores"
  }

  assert {
    condition = (
      contains([for s in jsondecode(aws_ecs_task_definition.service["admin"].container_definitions)[0].secrets : s.name], "TELEHEALTH_READER_PASSWORD")
      && !contains([for s in jsondecode(aws_ecs_task_definition.service["ingest"].container_definitions)[0].secrets : s.name], "TELEHEALTH_READER_PASSWORD")
      && length(setintersection(
        [for s in jsondecode(aws_ecs_task_definition.service["admin"].container_definitions)[0].secrets : s.name],
        ["TELEHEALTH_DATABASE_URL", "TELEHEALTH_CONTROL_DATABASE_URL"]
      )) == 2
    )
    error_message = "the one-off migrate/admin task has both stores and the reader's password; the running ingest service does not get the password"
  }

  assert {
    condition = alltrue([
      for name in ["device", "provisioning"] :
      [for s in jsondecode(aws_ecs_task_definition.service[name].container_definitions)[0].secrets : s.name if s.name == "TELEHEALTH_DATABASE_URL"] == []
      && contains([for s in jsondecode(aws_ecs_task_definition.service[name].container_definitions)[0].secrets : s.name], "TELEHEALTH_CONTROL_DATABASE_URL")
    ])
    error_message = "the device API and provisioning use only the control store"
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_ecs_task_definition.service["ca"].container_definitions)[0].secrets : !startswith(s.name, "TELEHEALTH_")
    ])
    error_message = "the CA gets no database credentials"
  }

  assert {
    condition = alltrue([
      for name in ["ingest", "device", "provisioning", "reconciler", "query"] :
      length(setintersection(
        [for e in jsondecode(aws_ecs_task_definition.service[name].container_definitions)[0].environment : e.name],
        ["TELEHEALTH_AUTH_CACHE_TTL_S", "TELEHEALTH_BACKFILL_WINDOW_S"]
      )) == 2
    ])
    error_message = "authorization settings reach every service, as in compose"
  }

  assert {
    condition = alltrue([
      for s in values(aws_ecs_task_definition.service) : s.runtime_platform[0].cpu_architecture == "ARM64"
    ])
    error_message = "tasks run on ARM64 (push-image.sh builds linux/arm64)"
  }

  assert {
    condition     = jsondecode(aws_ecs_task_definition.service["provisioning"].container_definitions)[0].image == "${aws_ecr_repository.cloud.repository_url}:test"
    error_message = "services run the pushed image tag"
  }
}

run "databases_are_private_and_reachable_only_from_the_tasks" {
  command = apply

  assert {
    condition     = aws_db_instance.control.publicly_accessible == false && aws_db_instance.control.storage_encrypted == true && aws_db_instance.control.multi_az == false
    error_message = "the control store is private, encrypted, single-AZ"
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.control_db.referenced_security_group_id == aws_security_group.tasks.id && aws_vpc_security_group_ingress_rule.control_db.cidr_ipv4 == null
    error_message = "only the tasks reach the control store"
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.telemetry_db.referenced_security_group_id == aws_security_group.tasks.id && aws_vpc_security_group_ingress_rule.telemetry_db.cidr_ipv4 == null
    error_message = "only the tasks reach the telemetry store"
  }

  assert {
    condition     = aws_ebs_volume.telemetry.encrypted == true && one(aws_instance.telemetry.metadata_options).http_tokens == "required"
    error_message = "telemetry volume encrypted, instance metadata v2 only"
  }

  assert {
    condition     = length(aws_dlm_lifecycle_policy.telemetry.policy_details[0].schedule) == 1
    error_message = "the telemetry volume is snapshotted"
  }
}

run "services_are_reachable_only_through_the_load_balancer" {
  command = apply

  assert {
    condition = alltrue([
      for rule in aws_vpc_security_group_ingress_rule.tasks_from_alb : rule.referenced_security_group_id == aws_security_group.alb.id && rule.cidr_ipv4 == null
    ])
    error_message = "service ports admit only the load balancer; the forwarded certificate headers are trusted because of it"
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.ca_from_tasks.referenced_security_group_id == aws_security_group.tasks.id && aws_vpc_security_group_ingress_rule.ca_from_tasks.from_port == 9000
    error_message = "the CA admits only the tasks"
  }

  assert {
    condition     = toset([for rule in aws_vpc_security_group_ingress_rule.alb_device : rule.from_port]) == toset([8443, 8444])
    error_message = "the load balancer admits only the two device ports"
  }

  assert {
    condition     = toset([for rule in aws_vpc_security_group_ingress_rule.alb_query : rule.from_port]) == toset([8445])
    error_message = "the load balancer admits the Query API port on top of the device ones, and nothing else: Grafana is not behind it"
  }

  assert {
    condition     = alltrue([for service in aws_ecs_service.service : length(service.network_configuration[0].subnets) == 1])
    error_message = "every service runs in one availability zone (no multi-AZ in C5)"
  }
}

run "grafana_is_reachable_only_through_cloudfront_and_only_reads_the_two_stores" {
  command = apply

  assert {
    condition     = aws_lb.grafana.internal == true && aws_lb.grafana.drop_invalid_header_fields == true
    error_message = "Grafana's load balancer has no public address"
  }

  assert {
    condition     = toset(aws_lb.grafana.subnets) == toset(aws_subnet.private[*].id) && length(aws_route_table.private.route) == 0
    error_message = "the load balancer sits in subnets with no route to the internet"
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.grafana_alb_from_cloudfront.cidr_ipv4 == null && aws_vpc_security_group_ingress_rule.grafana_alb_from_cloudfront.prefix_list_id == data.aws_ec2_managed_prefix_list.cloudfront.id && aws_vpc_security_group_ingress_rule.grafana_alb_from_cloudfront.from_port == 80
    error_message = "the load balancer admits only CloudFront's origin-facing ranges"
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.grafana_from_alb.referenced_security_group_id == aws_security_group.grafana_alb.id && aws_vpc_security_group_ingress_rule.grafana_from_alb.cidr_ipv4 == null
    error_message = "the Grafana task admits only its load balancer"
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.telemetry_db_from_grafana.referenced_security_group_id == aws_security_group.grafana.id && aws_vpc_security_group_ingress_rule.telemetry_db_from_grafana.cidr_ipv4 == null
    error_message = "Grafana reaches the telemetry store by security group, not by address range"
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.control_db_from_grafana.referenced_security_group_id == aws_security_group.grafana.id && aws_vpc_security_group_ingress_rule.control_db_from_grafana.cidr_ipv4 == null
    error_message = "Grafana reaches the control store by security group, not by address range"
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.grafana_to_telemetry_db.referenced_security_group_id == aws_security_group.telemetry_db.id
      && aws_vpc_security_group_egress_rule.grafana_to_control_db.referenced_security_group_id == aws_security_group.control_db.id
      && aws_vpc_security_group_egress_rule.grafana_https.from_port == 443
    )
    error_message = "Grafana may talk only to the two stores and out on 443"
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.control_db.referenced_security_group_id == aws_security_group.tasks.id && !contains(flatten([for task in aws_ecs_service.service : tolist(task.network_configuration[0].security_groups)]), aws_security_group.grafana.id)
    error_message = "the Grafana security group is not the tasks' one: the services' own rules do not extend to it"
  }

  assert {
    condition     = one(aws_cloudfront_vpc_origin.grafana.vpc_origin_endpoint_config).arn == aws_lb.grafana.arn
    error_message = "CloudFront's VPC origin is the internal load balancer"
  }

  assert {
    condition     = aws_cloudfront_distribution.grafana.default_cache_behavior[0].viewer_protocol_policy == "redirect-to-https" && aws_cloudfront_distribution.grafana.viewer_certificate[0].cloudfront_default_certificate == true
    error_message = "viewers always get HTTPS with CloudFront's own certificate"
  }

  assert {
    condition     = aws_cloudfront_distribution.grafana.default_cache_behavior[0].cache_policy_id == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    error_message = "nothing Grafana answers may be cached: every response is per user"
  }

  assert {
    condition     = output.grafana_url == "https://${aws_cloudfront_distribution.grafana.domain_name}"
    error_message = "the output is the address people open"
  }
}

run "grafana_gets_its_passwords_from_secrets_and_nobody_can_sign_up" {
  command = apply

  assert {
    condition = alltrue([
      for e in jsondecode(aws_ecs_task_definition.grafana.container_definitions)[0].environment : !strcontains(lower(e.name), "password")
    ])
    error_message = "no password is written into the task definition"
  }

  assert {
    condition     = toset([for s in jsondecode(aws_ecs_task_definition.grafana.container_definitions)[0].secrets : s.name]) == toset(["GF_SECURITY_ADMIN_PASSWORD", "TELEHEALTH_READER_PASSWORD"])
    error_message = "Grafana receives its admin password and the read-only role's password, and no other secret, no database URL"
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_ecs_task_definition.grafana.container_definitions)[0].secrets :
      contains([aws_secretsmanager_secret.generated["grafana-admin-password"].arn, aws_secretsmanager_secret.generated["reader-password"].arn], s.valueFrom)
    ])
    error_message = "Grafana never receives the administrator's database password or a connection string"
  }

  assert {
    condition = {
      for e in jsondecode(aws_ecs_task_definition.grafana.container_definitions)[0].environment : e.name => e.value
      if contains(["GF_SECURITY_COOKIE_SECURE", "GF_PATHS_PROVISIONING", "GF_SERVER_ROOT_URL"], e.name)
    } == { GF_SECURITY_COOKIE_SECURE = "true", GF_PATHS_PROVISIONING = "/etc/grafana/provisioning-aws", GF_SERVER_ROOT_URL = "${output.grafana_url}/" }
    error_message = "cookies only over HTTPS, the AWS provisioning set, and the CloudFront address as Grafana's own"
  }

  assert {
    condition     = jsondecode(aws_ecs_task_definition.grafana.container_definitions)[0].image == "${aws_ecr_repository.grafana.repository_url}:test"
    error_message = "Grafana runs the pushed Grafana image tag, which carries the dashboards"
  }

  assert {
    condition     = aws_ecs_task_definition.grafana.runtime_platform[0].cpu_architecture == "ARM64"
    error_message = "the Grafana task runs on ARM64 like the services"
  }

  assert {
    condition     = aws_ecs_task_definition.grafana.task_role_arn == aws_iam_role.grafana_task.arn
    error_message = "Grafana reads CloudWatch through its own task role"
  }
}

run "the_ca_keys_are_sent_but_not_kept_in_the_state" {
  command = apply

  assert {
    condition     = alltrue([for v in aws_secretsmanager_secret_version.ca : v.secret_string == null])
    error_message = "CA material must use write-only attributes"
  }

  assert {
    condition     = toset(keys(aws_secretsmanager_secret.ca)) == toset(["ca.json", "root_ca.crt", "intermediate_ca.crt", "intermediate_ca_key", "password", "provisioner.json"])
    error_message = "the root CA key is not among the secrets the cloud holds"
  }
}

run "a_hosted_zone_gives_devices_stable_names" {
  command = apply

  variables {
    domain          = "example.org"
    route53_zone_id = "Z0000000000000"
  }

  assert {
    condition     = output.device_url == "https://device.example.org:8443" && output.provision_url == "https://provision.example.org:8444"
    error_message = "device and pairing URLs use the names the certificate was issued for"
  }

  assert {
    condition     = length(aws_route53_record.device) == 2
    error_message = "both names point at the load balancer"
  }

  assert {
    condition     = output.query_url == "https://app.example.org:8445" && length(aws_route53_record.app) == 1
    error_message = "Query API clients use app.<domain>"
  }
}

run "without_a_hosted_zone_devices_use_the_load_balancer_name" {
  command = apply

  assert {
    condition     = output.device_url == "https://${aws_lb.devices.dns_name}:8443" && length(aws_route53_record.device) == 0
    error_message = "no zone: devices dial the load balancer's own DNS name"
  }

  assert {
    condition     = output.query_url == "https://${aws_lb.devices.dns_name}:8445" && length(aws_route53_record.app) == 0
    error_message = "no zone: Query API clients dial the load balancer's own DNS name"
  }
}

run "image_tag_is_required_and_allowed_cidrs_are_checked" {
  command = plan

  variables {
    allowed_device_cidrs = ["not-a-cidr"]
  }

  expect_failures = [var.allowed_device_cidrs]
}

run "without_the_garmin_stack_there_is_no_loader" {
  command = apply

  assert {
    condition     = length(aws_ecs_task_definition.wearable) == 0 && length(aws_scheduler_schedule.wearable) == 0 && length(aws_iam_role.wearable_task) == 0
    error_message = "the loader exists only when the receiver stack's outputs are given"
  }

  assert {
    condition     = output.wearable_run_task == null
    error_message = "run-task.sh must find no wearable task"
  }
}

run "the_loader_is_a_scheduled_task_with_its_own_role_and_only_the_telemetry_store" {
  command = apply

  variables {
    garmin = {
      region            = "ap-southeast-2"
      bucket            = "telehealth-garmin-raw-1"
      bucket_arn        = "arn:aws:s3:::telehealth-garmin-raw-1"
      table_name        = "telehealth-garmin-link"
      table_arn         = "arn:aws:dynamodb:ap-southeast-2:123456789012:table/telehealth-garmin-link"
      token_prefix      = "telehealth-garmin/token"
      token_secret_arn  = "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:telehealth-garmin/token/*"
      client_secret_arn = "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:telehealth-garmin/client-AbCdEf"
    }
  }

  assert {
    condition     = contains([for e in jsondecode(aws_ecs_task_definition.wearable[0].container_definitions)[0].environment : "${e.name}=${e.value}"], "AWS_DEFAULT_REGION=ap-southeast-2")
    error_message = "the task and the receiver stack are in the same region, so the loader's AWS calls are not cross-region"
  }

  assert {
    condition     = [for s in jsondecode(aws_ecs_task_definition.wearable[0].container_definitions)[0].secrets : s.name] == ["TELEHEALTH_DATABASE_URL"]
    error_message = "the loader opens the telemetry store and never the control store"
  }

  assert {
    condition     = alltrue([for name, s in aws_ecs_task_definition.service : name == "admin" || s.task_role_arn == null || s.task_role_arn == ""])
    error_message = "the services call no AWS API: besides the loader, only Grafana (grafana.tf) and the one-off admin task get a task role"
  }

  assert {
    condition     = toset(keys(aws_scheduler_schedule.wearable)) == toset(["load", "refresh-tokens"]) && jsondecode(aws_scheduler_schedule.wearable["load"].target[0].input).containerOverrides[0].command == ["telehealth-cloud", "wearable", "load"] && jsondecode(aws_scheduler_schedule.wearable["refresh-tokens"].target[0].input).containerOverrides[0].command == ["telehealth-cloud", "wearable", "refresh-tokens"]
    error_message = "one schedule loads the objects, one renews the tokens"
  }

  assert {
    condition     = aws_scheduler_schedule.wearable["load"].schedule_expression == "rate(1 hour)" && aws_scheduler_schedule.wearable["refresh-tokens"].schedule_expression == "rate(1 day)"
    error_message = "the loader runs hourly and the token renewal daily"
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.wearable_scheduler[0].policy).Statement[0].Action == ["ecs:RunTask"] && jsondecode(aws_iam_role_policy.wearable_scheduler[0].policy).Statement[0].Resource == "${aws_ecs_task_definition.wearable[0].arn_without_revision}:*"
    error_message = "the scheduler may start only the loader's task definition"
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.wearable_task[0].policy).Statement[0].Resource == "arn:aws:s3:::telehealth-garmin-raw-1/raw/garmin/*"
    error_message = "the loader's object access is limited to the raw prefix"
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.wearable_task[0].policy).Statement[3].Action == ["dynamodb:DeleteItem"] && jsondecode(aws_iam_role_policy.wearable_task[0].policy).Statement[3].Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["code#*"]
    error_message = "a withdrawal may delete enrolment codes and nothing else in the registry"
  }

  assert {
    condition     = !contains(flatten([for s in jsondecode(aws_iam_role_policy.wearable_task[0].policy).Statement : s.Action if !can(s.Condition)]), "dynamodb:DeleteItem")
    error_message = "an unconditioned statement never grants DeleteItem on the registry"
  }

  assert {
    condition     = output.wearable_run_task.container == "wearable"
    error_message = "run-task.sh runs the loader's container"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.wearable_alarm[0].pattern == "ALARM" && aws_cloudwatch_metric_alarm.wearable[0].metric_name == "WearableAlarm"
    error_message = "the loader's ALARM log lines raise an alarm"
  }
}

run "a_receiver_stack_in_another_region_is_rejected" {
  command = plan

  variables {
    garmin = {
      region            = "ap-east-2"
      bucket            = "telehealth-garmin-raw-1"
      bucket_arn        = "arn:aws:s3:::telehealth-garmin-raw-1"
      table_name        = "telehealth-garmin-link"
      table_arn         = "arn:aws:dynamodb:ap-east-2:123456789012:table/telehealth-garmin-link"
      token_prefix      = "telehealth-garmin/token"
      token_secret_arn  = "arn:aws:secretsmanager:ap-east-2:123456789012:secret:telehealth-garmin/token/*"
      client_secret_arn = "arn:aws:secretsmanager:ap-east-2:123456789012:secret:telehealth-garmin/client-AbCdEf"
    }
  }

  expect_failures = [var.garmin]
}

run "without_risk_forecast_there_is_no_forecast_task_and_no_model_bucket" {
  command = apply

  assert {
    condition     = length(aws_s3_bucket.risk_model) == 0 && length(aws_ecs_task_definition.risk) == 0 && length(aws_scheduler_schedule.risk) == 0 && length(aws_iam_role.risk_task) == 0
    error_message = "the forecast and its model file exist only when risk_forecast is given"
  }

  assert {
    condition     = output.risk_run_task == null
    error_message = "run-task.sh must find no forecast task"
  }
}

run "the_forecast_is_a_daily_task_whose_role_reads_only_the_model_file" {
  command = apply

  variables {
    risk_forecast = {
      model_file       = "tests/risk_model_stub.json"
      min_history_days = 3
    }
  }

  override_resource {
    target = aws_s3_bucket.risk_model
    values = { id = "telehealth-risk-model-1", arn = "arn:aws:s3:::telehealth-risk-model-1" }
  }

  override_resource {
    target = aws_iam_role.risk_task
    values = { arn = "arn:aws:iam::123456789012:role/telehealth-risk-task" }
  }

  assert {
    condition     = jsondecode(aws_ecs_task_definition.risk[0].container_definitions)[0].command == ["telehealth-cloud", "wearable", "predict", "--min-history-days", "3"]
    error_message = "the task forecasts, relaxing the history it needs only as risk_forecast says"
  }

  assert {
    condition     = contains([for e in jsondecode(aws_ecs_task_definition.risk[0].container_definitions)[0].environment : "${e.name}=${e.value}"], "TELEHEALTH_RISK_MODEL_FILE=s3://telehealth-risk-model-1/risk_model.json")
    error_message = "the task reads the model file the apply uploaded"
  }

  assert {
    condition     = aws_s3_object.risk_model[0].bucket == "telehealth-risk-model-1" && aws_s3_object.risk_model[0].key == "risk_model.json" && aws_s3_object.risk_model[0].source_hash == filemd5("tests/risk_model_stub.json")
    error_message = "the apply uploads the given model file, again whenever it changes"
  }

  assert {
    condition     = [for s in jsondecode(aws_ecs_task_definition.risk[0].container_definitions)[0].secrets : s.name] == ["TELEHEALTH_DATABASE_URL"]
    error_message = "the forecast opens the telemetry store and never the control store"
  }

  assert {
    condition     = aws_ecs_task_definition.risk[0].task_role_arn == "arn:aws:iam::123456789012:role/telehealth-risk-task" && length(jsondecode(aws_iam_role_policy.risk_task[0].policy).Statement) == 1 && jsondecode(aws_iam_role_policy.risk_task[0].policy).Statement[0].Action == ["s3:GetObject"] && jsondecode(aws_iam_role_policy.risk_task[0].policy).Statement[0].Resource == "arn:aws:s3:::telehealth-risk-model-1/risk_model.json"
    error_message = "the forecast's role reads the model file and nothing else"
  }

  assert {
    condition     = aws_s3_bucket_public_access_block.risk_model[0].block_public_acls && aws_s3_bucket_public_access_block.risk_model[0].block_public_policy && aws_s3_bucket_public_access_block.risk_model[0].ignore_public_acls && aws_s3_bucket_public_access_block.risk_model[0].restrict_public_buckets
    error_message = "the model file's bucket is never public"
  }

  assert {
    condition     = jsondecode(aws_s3_bucket_policy.risk_model[0].policy).Statement[0].Effect == "Deny" && jsondecode(aws_s3_bucket_policy.risk_model[0].policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false"
    error_message = "the model file travels only over TLS"
  }

  assert {
    condition     = aws_scheduler_schedule.risk[0].schedule_expression == "cron(0 7 * * ? *)" && aws_scheduler_schedule.risk[0].schedule_expression_timezone == "Asia/Taipei" && aws_scheduler_schedule.risk[0].target[0].input == null
    error_message = "the forecast runs every morning in Taipei with the task definition's own command"
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.risk_scheduler[0].policy).Statement[0].Resource == "${aws_ecs_task_definition.risk[0].arn_without_revision}:*" && contains(jsondecode(aws_iam_role_policy.risk_scheduler[0].policy).Statement[1].Resource, "arn:aws:iam::123456789012:role/telehealth-risk-task")
    error_message = "the scheduler may start only the forecast's task definition and hand it its role"
  }

  assert {
    condition     = output.risk_run_task.container == "risk" && tolist(output.risk_run_task.command) == tolist(jsondecode(aws_ecs_task_definition.risk[0].container_definitions)[0].command)
    error_message = "run-task.sh risk runs what the schedule runs"
  }
}

run "without_min_history_days_the_forecast_keeps_the_rule_its_model_was_trained_with" {
  command = plan

  variables {
    risk_forecast = { model_file = "tests/risk_model_stub.json" }
  }

  assert {
    condition     = jsondecode(aws_ecs_task_definition.risk[0].container_definitions)[0].command == ["telehealth-cloud", "wearable", "predict"]
    error_message = "nothing is relaxed unless asked"
  }
}

run "min_history_days_below_one_day_is_rejected" {
  command = plan

  variables {
    risk_forecast = { model_file = "tests/risk_model_stub.json", min_history_days = 0 }
  }

  expect_failures = [var.risk_forecast]
}

run "min_history_days_that_is_not_whole_days_is_rejected" {
  command = plan

  variables {
    risk_forecast = { model_file = "tests/risk_model_stub.json", min_history_days = 2.5 }
  }

  expect_failures = [var.risk_forecast]
}

run "allowed_query_cidrs_are_checked" {
  command = plan

  variables {
    allowed_query_cidrs = ["not-a-cidr"]
  }

  expect_failures = [var.allowed_query_cidrs]
}

run "query_clients_present_no_client_certificate_and_only_api_paths_are_routed" {
  command = apply

  assert {
    condition     = aws_lb_listener.query.port == 8445 && aws_lb_listener.query.protocol == "HTTPS"
    error_message = "the Query API listener is HTTPS on 8445, as in compose"
  }

  assert {
    condition     = !contains([for m in aws_lb_listener.query.mutual_authentication : m.mode], "verify")
    error_message = "Query API clients authenticate with a bearer token, not a certificate"
  }

  assert {
    condition     = aws_lb_listener.query.certificate_arn == aws_acm_certificate.app.arn && aws_lb_listener.device.certificate_arn == aws_acm_certificate.devices.arn
    error_message = "the Query API presents the app certificate and the device listener keeps its own"
  }

  assert {
    condition     = aws_lb_listener.query.default_action[0].type == "fixed-response" && aws_lb_listener.query.default_action[0].fixed_response[0].status_code == "404"
    error_message = "a path nobody routed answers 404"
  }

  assert {
    condition     = one(one(aws_lb_listener_rule.query.condition).path_pattern).values == toset(["/api/*"]) && aws_lb_listener_rule.query.action[0].target_group_arn == aws_lb_target_group.service["query"].arn
    error_message = "only /api/* is routed on the Query API listener, to the query service"
  }
}

run "only_grafana_reads_aws_and_only_read_only" {
  command = apply

  assert {
    condition     = alltrue([for name, td in aws_ecs_task_definition.service : (td.task_role_arn != null && td.task_role_arn != "") == (name == "admin")])
    error_message = "of the services' task definitions only the one-off admin task has a task role (Grafana's and the loader's are their own definitions)"
  }

  assert {
    condition = alltrue([
      for action in flatten(data.aws_iam_policy_document.grafana_cloudwatch.statement[*].actions) :
      can(regex("^(cloudwatch:(List|Get|Describe)|logs:(Describe|Get|StartQuery$|FilterLogEvents$)|ec2:Describe)", action))
    ])
    error_message = "Grafana's role may only read CloudWatch metrics and logs (and not stop queries)"
  }

  assert {
    condition = (
      toset(one([for s in data.aws_iam_policy_document.grafana_cloudwatch.statement : s.resources if s.sid == "ReadLogs"]))
      == toset(concat(
        [aws_cloudwatch_log_group.services.arn, "${aws_cloudwatch_log_group.services.arn}:*"],
        ["arn:aws:logs:ap-southeast-2:123456789012:log-group:/aws/lambda/telehealth-garmin-*", "arn:aws:logs:ap-southeast-2:123456789012:log-group:/aws/lambda/telehealth-garmin-*:*"],
      ))
    )
    error_message = "Grafana reads logs only in the service group and the Garmin Lambda groups"
  }

  # The one logs action that takes no resource and is allowed is listing group names; every other logs action names a group.
  assert {
    condition = alltrue([
      for s in data.aws_iam_policy_document.grafana_cloudwatch.statement :
      !contains(s.resources, "*") || length([for action in s.actions : action if startswith(action, "logs:") && action != "logs:DescribeLogGroups"]) == 0
    ])
    error_message = "no Grafana statement puts a logs action other than DescribeLogGroups on resource *"
  }

  assert {
    condition = alltrue([
      for s in data.aws_iam_policy_document.grafana_cloudwatch.statement :
      !contains(s.resources, aws_cloudwatch_log_group.admin.arn) && !contains(s.resources, "${aws_cloudwatch_log_group.admin.arn}:*")
    ]) && !contains(flatten(data.aws_iam_policy_document.grafana_cloudwatch.statement[*].actions), "logs:StopQuery")
    error_message = "no Grafana statement reaches the admin log group, and Grafana cannot stop queries"
  }

  assert {
    condition = (
      jsondecode(aws_ecs_task_definition.service["admin"].container_definitions)[0].logConfiguration.options["awslogs-group"] == aws_cloudwatch_log_group.admin.name
      && jsondecode(aws_ecs_task_definition.service["ingest"].container_definitions)[0].logConfiguration.options["awslogs-group"] == aws_cloudwatch_log_group.services.name
      && jsondecode(aws_ecs_task_definition.grafana.container_definitions)[0].logConfiguration.options["awslogs-group"] == aws_cloudwatch_log_group.services.name
      && aws_cloudwatch_log_group.admin.name != aws_cloudwatch_log_group.services.name
      && output.run_task.log_group == aws_cloudwatch_log_group.admin.name
    )
    error_message = "the one-off task's output goes to a log group apart from the service logs Grafana reads"
  }
}

run "issued_tokens_go_to_secrets_manager_and_cannot_be_read_back" {
  command = apply

  assert {
    condition = (
      aws_ecs_task_definition.service["admin"].task_role_arn == aws_iam_role.admin.arn
      && aws_iam_role.admin.arn != aws_iam_role.grafana_task.arn
    )
    error_message = "the admin task has its own role, distinct from Grafana's"
  }

  assert {
    condition = (
      toset(flatten(data.aws_iam_policy_document.admin_issued_secrets.statement[*].actions)) == toset(["secretsmanager:CreateSecret"])
      && toset(flatten(data.aws_iam_policy_document.admin_issued_secrets.statement[*].resources))
      == toset(["arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:telehealth/issued/*"])
    )
    error_message = "the admin task role may only create secrets under <name>/issued/: no read, overwrite or delete, and no * resource"
  }

  assert {
    condition = alltrue([
      for action in flatten(data.aws_iam_policy_document.admin_issued_secrets.statement[*].actions) :
      !can(regex("Get|Describe|List|Put|Update|Delete|Restore|BatchGet", action))
    ])
    error_message = "the admin task role has no read or modify action on secrets"
  }

  assert {
    condition = (
      output.run_task.issued_secret_prefix == "telehealth/issued/"
      && startswith(trimprefix(one(flatten(data.aws_iam_policy_document.admin_issued_secrets.statement[*].resources)), "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:"), output.run_task.issued_secret_prefix)
    )
    error_message = "run-task.sh is told the same prefix the role is limited to"
  }

  assert {
    condition = (
      contains([for e in jsondecode(aws_ecs_task_definition.service["admin"].container_definitions)[0].environment : e.name], "TELEHEALTH_TOKENS_TO_SECRET_ONLY")
      && !contains([for e in jsondecode(aws_ecs_task_definition.service["ingest"].container_definitions)[0].environment : e.name], "TELEHEALTH_TOKENS_TO_SECRET_ONLY")
    )
    error_message = "the admin task refuses to print a token; the running services do not carry the switch"
  }

  # Issued secrets are not Terraform's: the execution role (which reads the secrets tasks start with) never lists them,
  # and nothing in the module creates one, so no token is in the state.
  assert {
    condition = alltrue([
      for arn in flatten(data.aws_iam_policy_document.execution_secrets.statement[*].resources) : !strcontains(arn, "/issued/")
    ])
    error_message = "the execution role does not read issued secrets"
  }

  assert {
    condition     = alltrue([for name, secret in aws_secretsmanager_secret.generated : !startswith(secret.name, "telehealth/issued/")]) && alltrue([for name, secret in aws_secretsmanager_secret.ca : !startswith(secret.name, "telehealth/issued/")])
    error_message = "Terraform manages no secret under the issued prefix"
  }
}

run "grafana_runs_one_replica_and_a_rollout_stops_the_old_task_first" {
  command = apply

  variables {
    service_desired_count = 2
  }

  assert {
    condition     = aws_ecs_service.grafana.desired_count == 1 && aws_ecs_service.service["ingest"].desired_count == 2
    error_message = "Grafana keeps its state on the task's disk, so it never runs two replicas"
  }

  assert {
    condition     = aws_ecs_service.grafana.deployment_maximum_percent == 100 && aws_ecs_service.grafana.deployment_minimum_healthy_percent == 0 && aws_ecs_service.grafana.availability_zone_rebalancing == "DISABLED"
    error_message = "a Grafana rollout stops the old task first (two tasks would be two independent copies behind one load balancer), and ECS rejects that setting while it rebalances across zones"
  }
}
