output "account_id" {
  value = data.cloudflare_zone.mail.account.id
}

output "zone_id" {
  value = data.cloudflare_zone.mail.id
}

output "issuer" {
  value = "https://${data.cloudflare_zero_trust_organization.team.auth_domain}"
}

output "application_id" {
  value = cloudflare_zero_trust_access_application.inbound.id
}

output "policy_id" {
  value = cloudflare_zero_trust_access_policy.inbound.id
}

output "audience" {
  value = cloudflare_zero_trust_access_application.inbound.aud
}

output "tunnel_id" {
  value = cloudflare_zero_trust_tunnel_cloudflared.inbound.id
}

output "worker_name" {
  value = cloudflare_workers_script.relay.script_name
}

output "inbound_url" {
  value = local.inbound_url
}

output "service_token_id" {
  value = cloudflare_zero_trust_access_service_token.inbound.id
}

output "service_token_client_id" {
  value     = cloudflare_zero_trust_access_service_token.inbound.client_id
  sensitive = true
}

output "service_token_client_secret" {
  value     = cloudflare_zero_trust_access_service_token.inbound.client_secret
  sensitive = true
}

output "tunnel_token" {
  value     = data.cloudflare_zero_trust_tunnel_cloudflared_token.inbound.token
  sensitive = true
}
