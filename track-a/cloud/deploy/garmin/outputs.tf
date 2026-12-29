output "redirect_url" {
  description = "OAuth redirect URL for the Garmin app form. The $default stage adds no path prefix."
  value       = local.redirect_url
}

output "connect_url" {
  description = "The consent page. Give it to participants together with their enrolment code."
  value       = "${aws_apigatewayv2_api.garmin.api_endpoint}${local.connect_path}"
}

output "push_url_template" {
  description = "The push URL for every summary type in Garmin's endpoint tool: replace {token} with the value of the push-token secret."
  value       = "${aws_apigatewayv2_api.garmin.api_endpoint}${replace(local.push_path, "{token}", "<token>")}"
}

output "api_id" {
  value = aws_apigatewayv2_api.garmin.id
}

output "secrets" {
  description = "Secrets the operator fills in (README)."
  value = {
    client     = aws_secretsmanager_secret.client.name
    push_token = aws_secretsmanager_secret.push_token.name
  }
}

# What the loader and the operator commands need (`telehealth-cloud wearable`): the C5 stack takes this as
# `garmin` (which must be in the same region), and an operator's shell exports it as TELEHEALTH_WEARABLE_*
# with AWS_DEFAULT_REGION=<region>.
output "loader" {
  value = {
    region            = var.region
    bucket            = aws_s3_bucket.raw.id
    bucket_arn        = aws_s3_bucket.raw.arn
    table_name        = aws_dynamodb_table.link.name
    table_arn         = aws_dynamodb_table.link.arn
    token_prefix      = local.token_prefix
    token_secret_arn  = local.token_secret_arn
    client_secret_arn = aws_secretsmanager_secret.client.arn
  }
}
