# Offline checks against a mocked AWS provider: nothing is created anywhere and no credentials are needed.
# The archive provider is real, so the Lambda package is built from the module sources.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }

  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:ap-southeast-2:123456789012:log-group:/aws/lambda/mock" }
  }

  mock_resource "aws_lambda_function" {
    defaults = {
      arn        = "arn:aws:lambda:ap-southeast-2:123456789012:function:mock"
      invoke_arn = "arn:aws:apigateway:ap-southeast-2:lambda:path/2015-03-31/functions/arn:aws:lambda:ap-southeast-2:123456789012:function:mock/invocations"
    }
  }

  mock_resource "aws_apigatewayv2_api" {
    defaults = {
      api_endpoint  = "https://abc123.execute-api.ap-southeast-2.amazonaws.com"
      execution_arn = "arn:aws:execute-api:ap-southeast-2:123456789012:abc123"
    }
  }

  mock_resource "aws_s3_bucket" {
    defaults = {
      id  = "telehealth-garmin-raw-mock"
      arn = "arn:aws:s3:::telehealth-garmin-raw-mock"
    }
  }

  mock_resource "aws_dynamodb_table" {
    defaults = { arn = "arn:aws:dynamodb:ap-southeast-2:123456789012:table/telehealth-garmin-link" }
  }

  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:mock-AbCdEf" }
  }
}

run "garmin_reaches_the_consent_callback_and_push_routes" {
  command = apply

  assert {
    condition     = output.redirect_url == "https://abc123.execute-api.ap-southeast-2.amazonaws.com/garmin/callback"
    error_message = "the registered redirect URL must be the API endpoint plus the callback path, with no stage prefix"
  }

  assert {
    condition     = aws_apigatewayv2_stage.default.name == "$default" && toset([for route in aws_apigatewayv2_route.callback : route.route_key]) == toset(["GET /garmin/callback", "GET /garmin/connect", "POST /garmin/connect"])
    error_message = "the consent page, its form and Garmin's redirect are served on the prefix-less default stage"
  }

  assert {
    condition     = aws_apigatewayv2_route.push.route_key == "POST /garmin/push/{token}" && output.push_url_template == "https://abc123.execute-api.ap-southeast-2.amazonaws.com/garmin/push/<token>"
    error_message = "pushes arrive on a path that carries the secret token"
  }

  assert {
    condition     = aws_lambda_function.callback.handler == "telehealth_cloud.garmin_callback.lambda_handler" && aws_lambda_function.receiver.handler == "telehealth_cloud.garmin_receiver.lambda_handler"
    error_message = "each handler must name a module of the zipped package"
  }

  assert {
    condition     = aws_lambda_function.callback.environment[0].variables.REDIRECT_URI == output.redirect_url
    error_message = "the callback sends Garmin the same redirect URL the app is registered with"
  }
}

run "each_route_may_invoke_only_its_own_function" {
  command = apply

  assert {
    condition     = aws_lambda_permission.callback["callback"].source_arn == "arn:aws:execute-api:ap-southeast-2:123456789012:abc123/$default/GET/garmin/callback" && aws_lambda_permission.callback["connect_consent"].source_arn == "arn:aws:execute-api:ap-southeast-2:123456789012:abc123/$default/POST/garmin/connect"
    error_message = "API Gateway may invoke the callback function only through its three routes"
  }

  assert {
    condition     = aws_lambda_permission.receiver.source_arn == "arn:aws:execute-api:ap-southeast-2:123456789012:abc123/$default/POST/garmin/push/*"
    error_message = "API Gateway authorizes the receiver against the real request path, so the route's {token} must be a wildcard, and no other route may match"
  }
}

run "the_receiver_can_store_but_not_read_what_it_stores" {
  command = apply

  assert {
    condition     = contains(flatten([for s in jsondecode(aws_iam_role_policy.receiver_data.policy).Statement : s.Action]), "s3:PutObject") && !anytrue([for a in flatten([for s in jsondecode(aws_iam_role_policy.receiver_data.policy).Statement : s.Action]) : startswith(a, "s3:Get") || startswith(a, "s3:List") || startswith(a, "s3:Delete")])
    error_message = "a stolen receiver role must not read or delete raw health data"
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.receiver_data.policy).Statement[0].Resource == "arn:aws:s3:::telehealth-garmin-raw-mock/raw/garmin/*"
    error_message = "the receiver writes only under the raw prefix"
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.receiver_data.policy).Statement[1].Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["link#garmin_health#*"]
    error_message = "the receiver reaches only the periods in the registry, not the enrolment codes or authorizations in progress"
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.receiver_data.policy).Statement[3].Resource == "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:telehealth-garmin/token/*"
    error_message = "the receiver may delete only the stored Garmin tokens"
  }

  assert {
    condition     = !contains(flatten([for s in jsondecode(aws_iam_role_policy.callback_data.policy).Statement : s.Action]), "secretsmanager:GetSecretValue") || jsondecode(aws_iam_role_policy.callback_data.policy).Statement[1].Resource == aws_secretsmanager_secret.client.arn
    error_message = "the consent function reads only the Garmin client secret and can write, not read, the tokens"
  }
}

run "every_function_writes_only_its_own_log_group_and_nothing_logs_urls" {
  command = apply

  assert {
    condition     = jsondecode(aws_iam_role_policy.callback_logs.policy).Statement[0].Action == ["logs:CreateLogStream", "logs:PutLogEvents"] && jsondecode(aws_iam_role_policy.callback_logs.policy).Statement[0].Resource == "${aws_cloudwatch_log_group.callback.arn}:*" && jsondecode(aws_iam_role_policy.receiver_logs.policy).Statement[0].Resource == "${aws_cloudwatch_log_group.receiver.arn}:*"
    error_message = "functions may only write to their own log group, which has a retention"
  }

  assert {
    condition     = length(aws_apigatewayv2_stage.default.access_log_settings) == 0
    error_message = "access logs would record the authorization code and the push token"
  }

  assert {
    condition     = one(aws_apigatewayv2_stage.default.default_route_settings).throttling_rate_limit > 0 && one(aws_apigatewayv2_stage.default.default_route_settings).throttling_burst_limit > 0
    error_message = "the public API must be throttled"
  }

  assert {
    condition     = one(aws_apigatewayv2_stage.default.route_settings).route_key == "POST /garmin/push/{token}"
    error_message = "the push route has its own throttle"
  }
}

run "raw_data_is_private_encrypted_and_short_lived" {
  command = apply

  assert {
    condition     = aws_s3_bucket_public_access_block.raw.block_public_acls && aws_s3_bucket_public_access_block.raw.block_public_policy && aws_s3_bucket_public_access_block.raw.ignore_public_acls && aws_s3_bucket_public_access_block.raw.restrict_public_buckets
    error_message = "health data must never be public"
  }

  assert {
    condition     = one(one(aws_s3_bucket_server_side_encryption_configuration.raw.rule).apply_server_side_encryption_by_default).sse_algorithm == "AES256"
    error_message = "raw objects are encrypted at rest"
  }

  assert {
    condition     = one(one(aws_s3_bucket_lifecycle_configuration.raw.rule).expiration).days == 30 && one(one(aws_s3_bucket_lifecycle_configuration.raw.rule).filter).prefix == "raw/garmin/"
    error_message = "raw objects expire after the 30 days the privacy policy promises"
  }

  assert {
    condition     = jsondecode(aws_s3_bucket_policy.raw.policy).Statement[0].Effect == "Deny" && jsondecode(aws_s3_bucket_policy.raw.policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false"
    error_message = "plain-HTTP access is refused"
  }
}

run "the_registry_is_the_durable_record_of_consent" {
  command = apply

  assert {
    condition     = aws_dynamodb_table.link.deletion_protection_enabled && one(aws_dynamodb_table.link.point_in_time_recovery).enabled
    error_message = "the registry records who consented and when: it keeps recovery and refuses deletion"
  }

  assert {
    condition     = aws_dynamodb_table.link.hash_key == "pk" && aws_dynamodb_table.link.range_key == "sk" && one(aws_dynamodb_table.link.ttl).attribute_name == "ttl"
    error_message = "the table shape is what garmin_registry.py reads and writes"
  }
}

run "the_receiver_knows_where_garmin_pushes_from_and_alarms_on_what_it_cannot_store" {
  command = apply

  assert {
    condition     = length(split(",", aws_lambda_function.receiver.environment[0].variables.GARMIN_CIDRS)) == 7
    error_message = "the receiver is given Garmin's seven published ranges"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.alarm.pattern == "ALARM" && aws_cloudwatch_metric_alarm.push.metric_name == "PushAlarm"
    error_message = "the receiver's ALARM log lines raise the alarm"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.gateway_errors.metric_name == "5xx" && aws_cloudwatch_metric_alarm.gateway_errors.namespace == "AWS/ApiGateway"
    error_message = "a push the function never saw (too large, crashed, timed out) still raises an alarm"
  }
}

run "raw_objects_may_not_outlive_the_privacy_policy" {
  command = plan

  variables {
    raw_retention_days = 31
  }

  expect_failures = [var.raw_retention_days]
}

run "the_receiver_refuses_to_run_without_garmin_ranges" {
  command = plan

  variables {
    garmin_cidrs = []
  }

  expect_failures = [var.garmin_cidrs]
}

run "a_withdrawal_waits_long_enough_for_the_receiver_cache" {
  command = plan

  variables {
    auth_cache_ttl_s = 91
  }

  expect_failures = [var.auth_cache_ttl_s]
}
