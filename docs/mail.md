# klever.lol Mail (Stalwart + Roundcube on Guaranine)

Self-hosted email server and webmail for `@klever.lol`, built strictly from
established, official open-source upstream images pinned by digest:

- **Mail server:** [Stalwart Mail Server](https://stalw.art/)
  (`docker.io/stalwartlabs/stalwart:v1.2.4-alpine`, Stalwart Labs LLC, Rust,
  AGPL-3.0, NLnet / EU NGI0 funded) — provides mailbox storage (RocksDB),
  IMAP, JMAP, ManageSieve, authenticated SMTP submission (`:587`), Resend
  outbound relay, and the web admin UI.
- **Browser webmail:** [Roundcube](https://roundcube.net/)
  (`docker.io/roundcube/roundcubemail:1.7.7-apache-nonroot`, official Roundcube
  Webmail Project, GPL-3.0) — battle-tested webmail with SQLite state,
  remote-image tracking protection (`show_images = 0`), ManageSieve filters,
  and unrestricted alias sender identities (`identities_level = 0`).
- **Private access only (Tailscale `edge`):**
  - Roundcube webmail: `https://mail.<your-tailnet>.ts.net` (port `443`, Funnel disabled)
  - Stalwart Admin UI & JMAP: `https://mail.<your-tailnet>.ts.net:8443/admin` (port `8443`, Funnel disabled)
  - Neither Roundcube nor Stalwart is ever exposed on the public internet.
- **Locked-down inbound behind Cloudflare (zero open SMTP ports):**
  Cloudflare Email Routing handles public MX traffic for `klever.lol` (up to
  25 MiB per message). Its Email Worker (`apps/mail/worker/relay.js`) signs
  each raw RFC 5322 message with HMAC-SHA256 + timestamp and Cloudflare Access
  Service Token headers, posting to `https://mail-inbound.klever.lol/inbound`
  through a dedicated `cloudflared` tunnel (`mail-inbound-tunnel`).
- **Defense in depth on inbound:**
  1. `mail-inbound.klever.lol` is gated by a Cloudflare Access `non_identity`
     Service Auth policy allowing only the `klever-mail-inbound-worker`
     Service Token. Browser requests are rejected at Cloudflare's edge.
  2. The Cloudflare Tunnel ingress rule matches **only** `path: ^/inbound$` and
     forwards **only** to `mail-inbound-bridge:8081` (every other path returns
     `404`; `cloudflared` has zero network policy access to Stalwart or Roundcube).
  3. Our auditable ~130-line Python bridge (`apps/mail/bridge.py`) verifies the
     HMAC-SHA256 signature and 5-minute anti-replay window, then delivers over
     internal SMTP to `stalwart:25`.
  4. Unminted or disabled `@klever.lol` addresses are rejected by Stalwart with
     SMTP `550`, which the Worker enforces at Cloudflare's edge. Temporary
     pod/laptop downtime causes the Worker to throw so Cloudflare issues a
     temporary SMTP `4xx` deferral and sending servers retry automatically.
- **Deliverable outbound via Resend (pluggable):**
  Stalwart relays outbound mail over implicit TLS (`smtp.resend.com:465`,
  username `resend`) using DKIM (`resend._domainkey.klever.lol`), return-path
  SPF/MX (`send.klever.lol`), and DMARC (`_dmarc.klever.lol`). Direct outbound
  port `25` egress is blocked by `NetworkPolicy`.

## Operator state and secrets boundary

All operator secrets live outside Git under
`~/.local/state/self-hosted/mail/` (mode `0700`, files mode `0600`):

- `secrets.json` — generated `inbound_webhook_secret` and 24-char `roundcube_des_key`
- `stalwart-admin.json` — verified Stalwart admin credentials used by `./mail mint`
- `cloudflare-api-token` — scoped Cloudflare account token (stays on the
  operator machine; never deployed into Kubernetes)
- `cloudflare.json` — provisioned Cloudflare Tunnel, Access Application,
  Service Token, and Worker metadata
- `cloudflare-tunnel-token` — `cloudflared` connector token synced to `Secret/mail-tunnel`
- `terraform.tfstate` and `terraform.tfvars.json` — local Terraform state and
  generated input variables for `apps/mail/terraform/` (mode `0600`, outside Git)
- `resend-api-key` — Resend API key (stays on operator machine)
- `outbound.json` — Resend verification status and SMTP relay details

## Cloudflare API token permissions

Create a dedicated scoped Cloudflare Account API Token (keep it separate from
`friends-vpn`) and save it at
`~/.local/state/self-hosted/mail/cloudflare-api-token` with mode `0600`:

| Scope | Permission | Access |
| --- | --- | --- |
| Account | Cloudflare One Connector: cloudflared (or Cloudflare Tunnel) | Edit |
| Account | Access: Apps and Policies | Edit |
| Account | Access: Policies (if listed separately) | Edit |
| Account | Access: Organizations, Identity Providers, and Groups | Read |
| Account | Access: Service Tokens | Edit |
| Account | Workers Scripts | Edit |
| `klever.lol` zone | Email Routing Rules | Edit |
| `klever.lol` zone | Zone Settings | Edit |
| `klever.lol` zone | DNS | Edit |
| `klever.lol` zone | Zone | Read |

## Setup sequence

1. Deploy Stalwart, Roundcube, the inbound bridge, and the Tailscale gateway:

   ```bash
   ./mail deploy
   ./mail status
   ```

2. Bootstrap Stalwart programmatically for `klever.lol` (sets RocksDB storage,
   stdout logging, internal IMAP `:143` / submission `:587` listeners, auth,
   and edge-delegated SPF/DMARC verification) and mint your first `@klever.lol`
   mailbox:

   ```bash
   ./mail bootstrap
   ./mail mint kian
   ```

   Open Roundcube at `https://mail.<your-tailnet>.ts.net` and sign in with the
   printed `@klever.lol` address and password (or open Stalwart Admin at
   `https://mail.<your-tailnet>.ts.net:8443/admin`).

3. Save your scoped Cloudflare API token and free [Resend](https://resend.com)
   API key outside Git with mode `0600`:

   ```bash
   install -m 0600 /dev/null ~/.local/state/self-hosted/mail/cloudflare-api-token
   install -m 0600 /dev/null ~/.local/state/self-hosted/mail/resend-api-key
   # paste each token into its file
   ```

4. Plan and apply the Cloudflare + Resend infrastructure via Terraform
   (`apps/mail/terraform/`, pinned `cloudflare/cloudflare = 5.30.0`):

   ```bash
   ./mail tf-plan
   ./mail tf-apply
   ```

   `./mail tf-apply` registers `klever.lol` in Resend, applies Cloudflare Email
   Routing, the `klever-mail-relay` Worker, Access Service Token, path-locked
   Tunnel (`^/inbound$`), DMARC, and Resend DKIM/SPF/return-path DNS records,
   deploys the `mail-inbound-tunnel` pod on Guaranine, verifies `klever.lol` in
   Resend, and wires the Resend SMTP relay (`smtp.resend.com:465`) into Stalwart
   automatically.

   (If you need to rotate only the Resend API key in Stalwart later, run
   `./mail configure-resend-relay`. Non-Terraform API fallbacks remain available
   as `./mail setup-cloudflare` and `./mail setup-resend`.)

5. Verify DNS and live inbound delivery through Cloudflare Tunnel:

   ```bash
   ./mail dns-status
   ./mail test-inbound --to kian@klever.lol
   ```

## Minting new `@klever.lol` addresses

- **Dedicated inbox (separate account + login + SMTP credential):**

  ```bash
  ./mail mint shopping
  ./mail mint --random
  ```

- **Alias on an existing inbox (single Roundcube login, send-as supported):**

  ```bash
  ./mail mint github --alias-of kian
  ./mail mint --random --alias-of kian
  ```

  In Roundcube, add the alias under **Settings -> Identities** to compose and
  reply from it, and optionally add a **Settings -> Filters** (ManageSieve)
  rule to sort mail per recipient address into its own folder.

- **List all minted addresses:**

  ```bash
  ./mail addresses
  ```

## Sending from other Guaranine workloads

The `stalwart` `NetworkPolicy` allows pods in other Guaranine namespaces to
reach `stalwart.mail.svc.cluster.local` on port `587` (authenticated SMTP
submission) and port `8080` (authenticated JMAP) **only** when the caller pod
carries the label:

```yaml
metadata:
  labels:
    mail.klever.lol/client: "true"
```

Mint a dedicated `@klever.lol` address for each workload (for example
`./mail mint alerts` or `./mail mint hermes`), store its generated password in
that workload's Kubernetes `Secret`, and authenticate over standard SMTP
(`stalwart.mail.svc.cluster.local:587`) or JMAP
(`http://stalwart.mail.svc.cluster.local:8080/jmap`).

## Backups and upgrades

- `./self-hosted backup` stops both `stalwart` and `roundcube`, snapshots both
  PVCs (`stalwart-data` and `roundcube-data`) along with `tailscale-state`,
  `mail-secrets`, and `mail-tunnel`, and restores replicas cleanly.
- Always run `./self-hosted backup` before bumping pinned image digests in
  `apps/mail/stack.yaml`.
