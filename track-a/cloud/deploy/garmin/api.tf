# The redirect URL registered with Garmin contains this API's ID. A Starter licensee has one client ID,
# so replacing the API could strand the app on a dead URL: Terraform refuses to destroy it.
resource "aws_apigatewayv2_api" "garmin" {
  name          = var.name
  protocol_type = "HTTP"

  lifecycle {
    prevent_destroy = true
  }
}

# No access log: the callback's URL carries the OAuth authorization code and the push URL its path token.
resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.garmin.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_rate_limit  = var.throttle_rate_per_s
    throttling_burst_limit = var.throttle_burst
  }

  # Garmin's pushes come in bursts (one per summary type and user per sync) and are resent for a week when
  # refused, so this route may carry more than the human-facing pages.
  route_settings {
    route_key              = aws_apigatewayv2_route.push.route_key
    throttling_rate_limit  = var.push_throttle_rate_per_s
    throttling_burst_limit = var.push_throttle_burst
  }
}

resource "aws_apigatewayv2_integration" "callback" {
  api_id                 = aws_apigatewayv2_api.garmin.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.callback.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_integration" "receiver" {
  api_id                 = aws_apigatewayv2_api.garmin.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.receiver.invoke_arn
  payload_format_version = "2.0"
}

locals {
  callback_routes = {
    callback        = "GET ${local.callback_path}"
    connect_page    = "GET ${local.connect_path}"
    connect_consent = "POST ${local.connect_path}"
  }
}

# The deployed API has these as single resources: keep them rather than recreate them.
moved {
  from = aws_apigatewayv2_route.callback
  to   = aws_apigatewayv2_route.callback["callback"]
}

moved {
  from = aws_lambda_permission.callback
  to   = aws_lambda_permission.callback["callback"]
}

resource "aws_apigatewayv2_route" "callback" {
  for_each = local.callback_routes

  api_id    = aws_apigatewayv2_api.garmin.id
  route_key = each.value
  target    = "integrations/${aws_apigatewayv2_integration.callback.id}"
}

resource "aws_apigatewayv2_route" "push" {
  api_id    = aws_apigatewayv2_api.garmin.id
  route_key = "POST ${local.push_path}"
  target    = "integrations/${aws_apigatewayv2_integration.receiver.id}"
}

resource "aws_lambda_permission" "callback" {
  for_each = local.callback_routes

  statement_id  = "api-gateway-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.callback.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.garmin.execution_arn}/${aws_apigatewayv2_stage.default.name}/${replace(each.value, " ", "")}"
}

resource "aws_lambda_permission" "receiver" {
  statement_id  = "api-gateway-push"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.receiver.function_name
  principal     = "apigateway.amazonaws.com"
  # API Gateway authorizes the invocation against the real request path, not the route's `{token}`.
  source_arn = "${aws_apigatewayv2_api.garmin.execution_arn}/${aws_apigatewayv2_stage.default.name}/POST${replace(local.push_path, "{token}", "*")}"
}
