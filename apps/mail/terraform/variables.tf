variable "zone_name" {
  description = "Cloudflare DNS zone name for mail."
  type        = string
  default     = "klever.lol"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]+[a-z0-9]$", var.zone_name))
    error_message = "zone_name must be a lowercase DNS domain."
  }
}

variable "inbound_subdomain" {
  description = "Subdomain routed through Cloudflare Tunnel to the Guaranine inbound bridge."
  type        = string
  default     = "mail-inbound"

  validation {
    condition     = can(regex("^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", var.inbound_subdomain))
    error_message = "inbound_subdomain must be a valid DNS label."
  }
}

variable "inbound_webhook_secret" {
  description = "Shared HMAC-SHA256 secret verified by apps/mail/bridge.py."
  type        = string
  sensitive   = true

  validation {
    condition     = length(trimspace(var.inbound_webhook_secret)) >= 32
    error_message = "inbound_webhook_secret must be at least 32 characters."
  }
}

variable "dmarc_record" {
  description = "DMARC TXT policy published at _dmarc.<zone_name>."
  type        = string
  default     = "v=DMARC1; p=quarantine; adkim=r; aspf=r; pct=100"
}

variable "outbound_dns_records" {
  description = "DNS-only outbound authentication records (e.g. Resend DKIM and send.<zone> SPF/MX). Apex MX is disallowed."
  type = list(object({
    key      = string
    name     = string
    type     = string
    content  = string
    priority = optional(number)
  }))
  default = []

  validation {
    condition = alltrue([
      for r in var.outbound_dns_records :
      !(lower(r.name) == lower(var.zone_name) && upper(r.type) == "MX")
      && !contains(["www.${lower(var.zone_name)}", "vpn.${lower(var.zone_name)}", "${lower(var.inbound_subdomain)}.${lower(var.zone_name)}"], lower(r.name))
      && (lower(r.name) == lower(var.zone_name) || endswith(lower(r.name), ".${lower(var.zone_name)}"))
    ])
    error_message = "outbound_dns_records must stay within zone_name and never overwrite apex MX or protected hostnames."
  }
}
