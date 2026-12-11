locals {
  inbound_hostname   = "${var.inbound_subdomain}.${var.zone_name}"
  inbound_url        = "https://${local.inbound_hostname}/inbound"
  worker_name        = "klever-mail-relay"
  worker_main_module = "relay.js"
  worker_path        = "${path.module}/../worker/relay.js"
  team_name          = split(".", data.cloudflare_zero_trust_organization.team.auth_domain)[0]
  outbound_records   = { for r in var.outbound_dns_records : r.key => r }
}

data "cloudflare_zone" "mail" {
  filter = {
    name   = var.zone_name
    status = "active"
  }
}

data "cloudflare_zero_trust_organization" "team" {
  account_id = data.cloudflare_zone.mail.account.id
}

# --- Cloudflare Email Routing (public MX at Cloudflare edge, zero port 25 on Guaranine) ---

resource "cloudflare_email_routing_dns" "mail" {
  zone_id = data.cloudflare_zone.mail.id
  name    = var.zone_name
}

resource "cloudflare_email_routing_settings" "mail" {
  zone_id = data.cloudflare_zone.mail.id

  depends_on = [cloudflare_email_routing_dns.mail]
}

# --- Zero Trust Access Service Token & non_identity Policy for mail-inbound.klever.lol ---

resource "cloudflare_zero_trust_access_service_token" "inbound" {
  account_id = data.cloudflare_zone.mail.account.id
  name       = "klever-mail-inbound-worker"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "inbound" {
  account_id = data.cloudflare_zone.mail.account.id
  name       = "Klever Mail Inbound Service Token"
  decision   = "non_identity"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.inbound.id
    }
  }]
}

resource "cloudflare_zero_trust_access_application" "inbound" {
  account_id                = data.cloudflare_zone.mail.account.id
  name                      = "Klever Mail Inbound Relay"
  domain                    = local.inbound_hostname
  type                      = "self_hosted"
  app_launcher_visible      = false
  auto_redirect_to_identity = false

  policies = [{
    id = cloudflare_zero_trust_access_policy.inbound.id
  }]
}

# --- Remotely Managed Cloudflare Tunnel locked strictly to ^/inbound$ -> bridge:8081 ---

resource "cloudflare_zero_trust_tunnel_cloudflared" "inbound" {
  account_id = data.cloudflare_zone.mail.account.id
  name       = "klever-mail-inbound"
  config_src = "cloudflare"
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "inbound" {
  account_id = data.cloudflare_zone.mail.account.id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.inbound.id
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "inbound" {
  account_id = data.cloudflare_zone.mail.account.id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.inbound.id

  config = {
    ingress = [
      {
        hostname = local.inbound_hostname
        path     = "^/inbound$"
        service  = "http://mail-inbound-bridge:8081"
        origin_request = {
          access = {
            required  = true
            team_name = local.team_name
            aud_tag   = [cloudflare_zero_trust_access_application.inbound.aud]
          }
        }
      },
      {
        service = "http_status:404"
      },
    ]
  }
}

resource "cloudflare_dns_record" "inbound_cname" {
  zone_id = data.cloudflare_zone.mail.id
  name    = local.inbound_hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.inbound.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "Guaranine Stalwart inbound tunnel (Service Token + HMAC gated)"
}

# --- Cloudflare Email Routing Relay Worker ---

resource "cloudflare_workers_script" "relay" {
  account_id         = data.cloudflare_zone.mail.account.id
  script_name        = local.worker_name
  main_module        = local.worker_main_module
  content_file       = local.worker_path
  content_sha256     = filesha256(local.worker_path)
  content_type       = "application/javascript+module"
  compatibility_date = "2026-05-20"

  bindings = [
    {
      name = "INBOUND_URL"
      type = "plain_text"
      text = local.inbound_url
    },
    {
      name = "INBOUND_WEBHOOK_SECRET"
      type = "secret_text"
      text = var.inbound_webhook_secret
    },
    {
      name = "CF_ACCESS_CLIENT_ID"
      type = "secret_text"
      text = cloudflare_zero_trust_access_service_token.inbound.client_id
    },
    {
      name = "CF_ACCESS_CLIENT_SECRET"
      type = "secret_text"
      text = cloudflare_zero_trust_access_service_token.inbound.client_secret
    },
  ]
}

resource "cloudflare_email_routing_catch_all" "mail" {
  zone_id = data.cloudflare_zone.mail.id
  name    = "Route ${var.zone_name} to Stalwart on Guaranine"
  enabled = true

  matchers = [{
    type = "all"
  }]

  actions = [{
    type  = "worker"
    value = [cloudflare_workers_script.relay.script_name]
  }]

  depends_on = [
    cloudflare_email_routing_settings.mail,
    cloudflare_workers_script.relay,
  ]
}

# --- Outbound Mail DNS (DMARC + Resend DKIM / return-path SPF & MX) ---

resource "cloudflare_dns_record" "dmarc" {
  zone_id = data.cloudflare_zone.mail.id
  name    = "_dmarc.${var.zone_name}"
  type    = "TXT"
  content = "\"${var.dmarc_record}\""
  ttl     = 1
  comment = "DMARC policy for ${var.zone_name}"
}

resource "cloudflare_dns_record" "outbound" {
  for_each = local.outbound_records

  zone_id  = data.cloudflare_zone.mail.id
  name     = each.value.name
  type     = upper(each.value.type)
  content  = upper(each.value.type) == "TXT" && !startswith(each.value.content, "\"") ? "\"${each.value.content}\"" : each.value.content
  priority = upper(each.value.type) == "MX" ? coalesce(each.value.priority, 10) : null
  proxied  = contains(["A", "AAAA", "CNAME"], upper(each.value.type)) ? false : null
  ttl      = 1
  comment  = "Managed outbound email auth record (${each.key})"
}
