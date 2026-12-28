# People sign in with Amazon Cognito. Only an administrator can add people; there is no public sign-up.
# Free for the first 10,000 active users a month. A company login (Google, Okta, Microsoft) can be added to this pool
# later as an identity provider, without changing the gateway.

resource "aws_cognito_user_pool" "main" {
  name                     = var.name
  user_pool_tier           = "ESSENTIALS"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  mfa_configuration        = var.login_mfa
  deletion_protection      = var.env == "prod" ? "ACTIVE" : "INACTIVE"

  admin_create_user_config { allow_admin_create_user_only = true }
  software_token_mfa_configuration { enabled = true }
  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }
  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = false
    temporary_password_validity_days = 3
  }
}

resource "random_string" "login_domain" {
  length  = 8
  special = false
  upper   = false
}

resource "aws_cognito_user_pool_domain" "main" {
  domain                = "${var.name}-${random_string.login_domain.result}"
  user_pool_id          = aws_cognito_user_pool.main.id
  managed_login_version = 2
}

# MCP clients ask for a token for this exact address (RFC 8707); it becomes the token's audience.
resource "aws_cognito_resource_server" "gateway" {
  identifier   = "${aws_apigatewayv2_api.http.api_endpoint}/mcp"
  name         = var.name
  user_pool_id = aws_cognito_user_pool.main.id
}

locals {
  login_clients = {
    mcp = ["http://localhost:${var.login_callback_port}/callback"] # Claude Code on the person's own computer
    web = ["${aws_apigatewayv2_api.http.api_endpoint}/connect"]
  }
}

# Public clients: they run on people's computers, so there is no secret. PKCE protects the sign-in instead.
resource "aws_cognito_user_pool_client" "login" {
  for_each                             = local.login_clients
  name                                 = "${var.name}-${each.key}"
  user_pool_id                         = aws_cognito_user_pool.main.id
  generate_secret                      = false
  callback_urls                        = each.value
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid"]
  supported_identity_providers         = ["COGNITO"]
  explicit_auth_flows                  = ["ALLOW_REFRESH_TOKEN_AUTH"] # sign-in only through the login page
  prevent_user_existence_errors        = "ENABLED"
  enable_token_revocation              = true
  access_token_validity                = 60
  id_token_validity                    = 60
  refresh_token_validity               = 30
  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }
}

# Login pages return an error until the client has a style.
resource "aws_cognito_managed_login_branding" "login" {
  for_each                    = local.login_clients
  client_id                   = aws_cognito_user_pool_client.login[each.key].id
  user_pool_id                = aws_cognito_user_pool.main.id
  use_cognito_provided_values = true
}

# A group gives the gateway role with the same name. Everyone also gets the "default" role.
resource "aws_cognito_user_group" "role" {
  for_each     = toset(["engineer", "admin"])
  name         = each.key
  user_pool_id = aws_cognito_user_pool.main.id
}
