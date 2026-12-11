# klever.lol Mail (Mailflare on Guaranine)

Self-hosted email server and webmail for `@klever.lol`, running upstream
[Mailflare](https://github.com/hieunc229/mailflare) (`ghcr.io/hieunc229/mailflare`)
in the `mail` namespace on Guaranine with:

- **Private webmail UI (Tailscale only):** `https://mail.<your-tailnet>.ts.net`
  served through `components/edge` (`tag:guaranine-app-gateway`, Funnel disabled).
  Never exposed on the public internet.
- **Locked-down inbound mail behind Cloudflare (zero open SMTP ports):**
  Cloudflare Email Routing handles public MX ingestion for `klever.lol` (up to
  25 MiB per message), invokes the `klever-mail-relay` Email Worker
  (`apps/mail/worker/relay.js`), and POSTs HMAC-SHA256-signed raw RFC 5322 mail
  to `https://mail-inbound.klever.lol/api/inbound` through a dedicated
  `cloudflared` tunnel (`mail-inbound-tunnel`).
- **Defense in depth on inbound:**
  1. `mail-inbound.klever.lol` is protected by a Cloudflare Access
     `non_identity` Service Auth policy allowing only the dedicated
     `klever-mail-inbound-worker` Service Token. Browser requests are blocked
     at Cloudflare's edge.
  2. The Cloudflare Tunnel ingress rule matches **only** `path: ^/api/inbound$`;
     every other path returns `404` before reaching Guaranine.
  3. Mailflare enforces `INBOUND_REQUIRE_SIGNED_HEADERS=1` (HMAC-SHA256 v2 with
     5-minute anti-replay timestamp) and disables its raw SMTP listener
     (`SMTP_INBOUND_PORT=0`).
  4. Reject rules return SMTP `550` at Cloudflare's edge. If Guaranine is
     restarting or offline, the Worker throws so Cloudflare returns a temporary
     `4xx` SMTP deferral and remote mail servers retry automatically.
- **Deliverable outbound mail via Resend (pluggable):**
  Outbound messages send through Resend (`RESEND_API_KEY` +
  `SMTP_URL=smtps://resend:<key>@smtp.resend.com:465`) using DKIM
  (`resend._domainkey.klever.lol`), return-path SPF/MX (`send.klever.lol`), and
  DMARC (`_dmarc.klever.lol`) without colliding with Cloudflare Email Routing's
  apex MX records. You can switch to any TLS SMTP relay later via `./mail setup-smtp`.

## Operator state and secrets boundary

All operator secrets live outside Git under
`~/.local/state/self-hosted/mail/` (mode `0700`, files mode `0600`):

- `secrets.json` — generated `INBOUND_WEBHOOK_SECRET`, `MCP_ENCRYPTION_KEY`,
  and `BACKUP_RECOVERY_SECRET`
- `cloudflare-api-token` — scoped Cloudflare account token (stays on the
  operator machine; never deployed into Kubernetes)
- `cloudflare.json` — provisioned Cloudflare Tunnel, Access Application,
  Service Token, and Worker metadata
- `cloudflare-tunnel-token` — `cloudflared` connector token synced to
  `Secret/mail-tunnel`
- `resend-api-key` — Resend API key (stays on operator machine; synced into
  `Secret/mail-secrets` as `RESEND_API_KEY` and `SMTP_URL`)
- `outbound.json` — active outbound provider configuration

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
| `klever.lol` zone | DNS | Edit |
| `klever.lol` zone | Zone | Read |

## Setup sequence

1. Deploy Mailflare and its private Tailscale gateway:

   ```bash
   ./mail deploy
   ./mail status
   ```

2. Open `https://mail.<your-tailnet>.ts.net/setup` over Tailscale, create your
   administrator account, add `klever.lol` as your domain (manual DNS / relay),
   and create your first `@klever.lol` mailbox.
3. Save the scoped Cloudflare API token and provision Email Routing, the
   `klever-mail-relay` Worker, Access Service Token, and Tunnel:

   ```bash
   install -m 0600 /dev/null ~/.local/state/self-hosted/mail/cloudflare-api-token
   # paste token into ~/.local/state/self-hosted/mail/cloudflare-api-token
   ./mail setup-cloudflare
   ```

4. Create a free [Resend](https://resend.com) account and API key, save it to
   `~/.local/state/self-hosted/mail/resend-api-key` (mode `0600`), sync the
   DKIM/SPF/DMARC records into Cloudflare, and verify the domain:

   ```bash
   install -m 0600 /dev/null ~/.local/state/self-hosted/mail/resend-api-key
   # paste Resend API key into ~/.local/state/self-hosted/mail/resend-api-key
   ./mail setup-resend
   ```

   *(If you use a sending-only Resend key after adding DNS records manually,
   pass `--skip-dns`.)*

5. Redeploy to mount `mail-tunnel` and updated `mail-secrets`, then verify DNS
   and live inbound delivery:

   ```bash
   ./mail deploy
   ./mail dns-status
   ./mail test-inbound --to your-mailbox@klever.lol
   ```

## Minting new `@klever.lol` addresses

Mailflare Community (AGPL-3.0) allows unlimited **personal mailboxes** and
**aliases** owned by your administrator account with no commercial license
needed:

- **Dedicated inbox per address:** In the webmail UI, add a new personal
  mailbox (for example `shopping@klever.lol` or `github@klever.lol`). It gets
  its own inbox in the mailbox switcher and can send and receive independently.
- **Aliases on an existing mailbox:** Add aliases to any mailbox to receive and
  send from multiple `@klever.lol` addresses inside one inbox.
- **Rejecting spammy addresses:** Disable a mailbox or add a **Reject** routing
  rule; Mailflare returns `{ "action": "reject" }` to the Cloudflare Email
  Worker so Cloudflare issues SMTP `550` at the edge.

## Sending and reading from other Guaranine workloads

The `mail` namespace `NetworkPolicy` allows cluster pods in other namespaces to
reach `http://mail.mail.svc.cluster.local:3000` **only** when the caller pod
carries the label:

```yaml
metadata:
  labels:
    mail.klever.lol/client: "true"
```

Create a scoped API key in Mailflare (**Settings -> API keys** for `send`,
`read`, `jmap`, or `mcp`; **Admin -> API keys** for `mailboxes`), then call
Mailflare's native endpoints:

- **Send email:** `POST http://mail.mail.svc.cluster.local:3000/api/v1/send`
  with `Authorization: Bearer <key>` and JSON body
  `{"mailboxId": "...", "from": "alerts@klever.lol", "to": "...", "subject": "...", "text": "..."}`.
- **Read messages:** `GET http://mail.mail.svc.cluster.local:3000/api/v1/messages?q=...`
- **AI agent MCP server:** `http://mail.mail.svc.cluster.local:3000/mcp`
  (Streamable HTTP with `Authorization: Bearer <key>`).

## Backups and upgrades

- `./self-hosted backup` snapshots the `mail` PVC (`/data`, containing
  `mailflare.sqlite`, attachments, and Mailflare's own daily backups) along
  with `tailscale-state`, `mail-secrets`, and `mail-tunnel`.
- Mailflare SQLite schema migrations move forward only. Always run
  `./self-hosted backup` before bumping the pinned image digest in
  `apps/mail/stack.yaml`.
