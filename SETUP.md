# Setup

Requires Python 3.12+, `uv`, `kubectl`, and Tailscale on the operator computer.
Use the existing Guaranine kubeconfig. The cluster needs a Ready worker, the
`openebs-hostpath` default StorageClass, MagicDNS/HTTPS, and the cluster-owned
`tag:guaranine-app-gateway` policy. The operator's Tailscale API token remains in
the Guaranine operator directory and is used only for single-use gateway enrollment.

1. Save a **separate** WireGuard profile for qBittorrent outside the checkout with
   mode `0600`. Choose a [P2P-enabled Windscribe location](https://windscribe.com/knowledge-base/articles/does-windscribe-allow-peer-to-peer-p2p-traffic);
   some locations, including Boston - MIT, block torrent traffic.
   Never run the same WireGuard private key in two clients.
2. Check for a Ready worker with `kubectl get nodes` and initialize:

   ```bash
   ./self-hosted init --wireguard-profile /private/path/qbittorrent.conf
   ```

   Initialization uses `klever` for both administrator usernames and generates
   separate random application passwords. Override the name with `--username`.
   Protected settings live in `~/.local/state/self-hosted` by default; select another location
   with `SELF_HOSTED_OPERATOR_DIR`. Use `GUARANINE_OPERATOR_DIR` for a nondefault
   Guaranine operator directory.
3. Configure [Books object storage](#books-object-storage), then inspect and deploy:

   ```bash
   ./self-hosted render > /tmp/self-hosted.yaml
   ./self-hosted deploy
   ./self-hosted status
   ./self-hosted credentials
   ```

   `render` contains application manifests and the empty library template, without
   credential values. Deployment creates credentials as Secrets, generates the VPN
   endpoint policy, enrolls isolated gateway identities, checks admission, and applies
   the manifests. qBittorrent first installs and type-checks its admission policy
   and enforcing binding; this requires cluster-level admission administration.
   Deployment verifies an unsafe Pod is rejected and each workload's actual Pod
   template is accepted before applying controllers. Images and new storage can
   take several minutes on first boot.

The default hostnames are `qbittorrent`, `books`, `usenet`, `tv`, and `mail` under your tailnet's `.ts.net`
domain. Change them in the protected `config.json` **before initial enrollment**.
Applications are available only to the existing authorized tailnet operator;
Funnel is disabled for every gateway. Calibre-Web also requires authentication,
with anonymous browsing and public registration disabled. Its login is configured before startup.
The gateways have no grant to administer other tailnet devices.
The separately deployed Friends VPN has its own public WireGuard endpoint; it
does not publish any of these application gateways.

qBittorrent serves VueTorrent at its existing HTTPS address, using the same login.
The WebUI initializer downloads the pinned release through the VPN, verifies its
SHA-256, and places it in a temporary disk volume shared with qBittorrent. Pod
replacement downloads it again; torrent/session state stays in the configuration volume. Its pin is
`apps/qbittorrent/vuetorrent.json`; update the version, release URL and checksum
together before redeploying. VueTorrent's display settings include transfer graphs
and bits-per-second speed units.

The read-only download-file service accepts connections only from Jellyfin's edge
pod. Jellyfin's own repository owns its category mapping, import schedule, library
configuration and HTTPS playback route; deploy that integration there after
deploying qBittorrent. Directory listings and symlink access are disabled.

To deploy an application independently:

```bash
./self-hosted deploy qbittorrent
./self-hosted deploy calibre-web
./self-hosted deploy sabnzbd
./self-hosted deploy tv
./mail deploy
```

Each application can deploy independently against the same Books bucket.
Set up credentials before the first deploy. The shared `components/edge`
directory contains the userspace Tailscale gateway resources.

## Books object storage

Use the [Guaranine storage Terraform root](https://github.com/klever-lab/guaranine/blob/main/SETUP.md#scoped-ovh-storage-users)
to provision the private, encrypted, versioned Books bucket and its scoped app
user. Save its sensitive `books_credentials` output as `books-s3.json` in the
private operator directory with mode `0600`. The JSON has these fields:

```json
{
  "bucket": "YOUR_DEDICATED_BOOKS_BUCKET",
  "region": "bhs",
  "access_key": "YOUR_ACCESS_KEY",
  "secret_key": "YOUR_SECRET_KEY"
}
```

Use this bucket only for book files, receipts and Books snapshots. All three
deploy commands require this configuration. The deploy command copies it into
the application namespaces as a Kubernetes Secret.

## Public Friends VPN

Friends use the standard WireGuard app and do not need Tailscale accounts. Read
[VPN behavior and limits](docs/friends-vpn.md) before distributing profiles.
Manage it independently with `./friends-vpn`; `./self-hosted deploy` and
`./self-hosted backup` continue to manage the media applications.

1. Install `wireguard-tools` on the operator computer. Generate a **fresh**
   Windscribe WireGuard configuration, for example Toronto on UDP 443. Keep the
   Jellyfin and qBittorrent keys separate. Save the new profile outside Git at
   `~/.local/state/self-hosted/friends-wireguard.conf` with mode `0600`.
2. Initialize with the cloud controller's public IPv4 address and fixed UDP
   NodePort `31820`, then create one client per device:

   ```bash
   ./friends-vpn init \
     --windscribe-profile ~/.local/state/self-hosted/friends-wireguard.conf \
     --endpoint YOUR_CONTROLLER_PUBLIC_IPV4:31820
   ./friends-vpn device add kian
   ./friends-vpn render
   ./friends-vpn deploy
   ./friends-vpn status
   ```

3. Guaranine must activate its opt-in
   [`kairos/public-vpn.yaml`](https://github.com/klever-lab/guaranine/blob/main/kairos/public-vpn.yaml)
   profile on the controller; see its [public ingress procedure](https://github.com/klever-lab/guaranine/blob/main/SETUP.md#public-wireguard-ingress).
   This permits only public IPv4 traffic DNATed from UDP `31820` to the VPN Pod's
   UDP `51820`. Worker host firewalls keep their existing rules. The cloud
   network must also allow that public UDP port.
4. Import the generated private `kian.conf` from the protected `friends-vpn/`
   operator directory into the WireGuard app. Enable it and verify its public
   IPv4 address belongs to Windscribe. Client files are credentials; transfer
   each directly to its intended recipient.

Keep server configuration and exported profiles in protected operator storage.
Initialization refuses to overwrite the existing server identity; deployment
preserves client keys. The first deployment of the live peer updater replaces
the gateway Pod once and migrates the existing profiles. Later device additions
and revocations take effect on the running WireGuard interface. See
[client management and recovery](docs/friends-vpn.md).

### Friends VPN portal

The portal runs beside the gateway on Guaranine. Its `cloudflared` container
publishes `https://vpn.klever.lol` and Cloudflare Access sends one-time email
codes to approved addresses. WireGuard clients keep using UDP `31820` on the
controller. The CLI downloads the executable from the public repository's
GitHub Releases, verifies its pinned SHA-256, and stages it in Kubernetes.
The gateway and portal run that executable in a digest-pinned Alpine image.

1. Confirm that the Cloudflare account owns the active `klever.lol` DNS zone
   and its Zero Trust team has the One-time PIN login method. Create a scoped
   account API token using the following dashboard permissions.

   | Scope | Permission | Access |
   | --- | --- | --- |
   | Account | Cloudflare One Connector: cloudflared or Argo Tunnel (Legacy) | Edit |
   | Account | Access: Apps and Policies | Edit |
   | Account | Access: Policies, when listed separately | Edit |
   | Account | Access: Organizations, Identity Providers, and Groups | Edit |
   | `klever.lol` zone | DNS | Edit |
   | `klever.lol` zone | Zone | Read |

2. Save the token in `cloudflare-api-token` in the protected `friends-vpn/`
   operator directory with mode `0600`, then run these commands.

   ```bash
   ./friends-vpn deploy
   ./friends-vpn setup-portal
   ./friends-vpn deploy-portal
   ./friends-vpn status
   ```

   `setup-portal` provisions the dedicated Access application, reusable email
   policy, Tunnel, and proxied DNS record. It starts with an empty invitation list.
   `deploy-portal` installs the website, Kubernetes permissions, and connector.
   The API token stays on the operator machine. The connector runs with its own
   tunnel token.
3. Invite the first email and share the printed link.

   ```bash
   ./friends-vpn user add friend@example.com
   ```

   Test sign-in with the invited address and verify that an unlisted address is
   rejected. Create a profile, import it into WireGuard, verify a Windscribe IP,
   and revoke the test device. See [Friends VPN operation](docs/friends-vpn.md).

## Usenet setup

SABnzbd is served at `https://usenet.YOUR_TAILNET.ts.net` by default. It uses a
separate generated administrator password, available through `./self-hosted credentials`.
Its configuration, queue, completed downloads, and gateway identity survive deployments.

Enter provider credentials in **Config → Servers**, or save `usenet.json` under the
protected operator directory with mode `0600` before deploying SABnzbd:

```json
{"frugal_username": "YOUR_USERNAME", "frugal_password": "YOUR_PASSWORD"}
```

The initializer configures `news.frugalusenet.com` at priority 0 and
`bonus.frugalusenet.com` at priority 1, both with verified TLS on port 563.
Without local provider credentials these presets remain disabled until configured
in the UI. Saved provider and RSS settings are retained on restart. When
`usenet.json` is present it is authoritative for the two Frugal logins.
Save `althub_api_key` and `althub_cart_rss_url` in the same private file
for the Books sidecar. Use the cart RSS URL copied from the authenticated altHUB
page. The sidecar reads the feed and removes entries after checking OVH receipts.
See [CLI usage](docs/usenet.md#operator-cli).

Deploy and check SABnzbd independently with:

```bash
./self-hosted render sabnzbd > /tmp/sabnzbd.yaml
./self-hosted deploy sabnzbd
./self-hosted status sabnzbd
```

Select books through the altHUB cart or manually add an NZB under the `books`
category. Successful, unpacked books reach Calibre-Web through OVH. The first
deployment over an existing retained download claim checks that the SABnzbd queue
has drained and publishes completed books before switching to temporary storage.
See [Usenet operation](docs/usenet.md) for details.

To change qBittorrent's VPN server, replace the profile referenced by
`wireguard_profile` in the protected `config.json`, keeping it outside the checkout
with mode `0600`, then run `./self-hosted deploy qbittorrent`. Deployment refreshes
the cached endpoint address when the profile names a different endpoint and updates
the VPN and its egress policy together. The restart preserves torrents, downloads
and the gateway identity. An HTTPS check alone does not establish P2P connectivity;
check that peers connect and download progress advances.

For an incoming-peer port trial, reserve a **Matching Port** under the Windscribe
Pro account's **Port Forwarding** page. Add `qbittorrent_forwarded_port` with that
integer port to the protected `config.json`, then run
`./self-hosted deploy qbittorrent`. Both the VPN firewall and qBittorrent's
bound `wg0` peer listener use that number. Port 8080 is reserved for the WebUI.
Keep the WireGuard profile
and account credentials outside Git.
Ephemeral reservations expire after seven days; record the deadline in
`qbittorrent_forward_expires_at` (UTC ISO 8601) in the same protected file. This
deadline is an operator reminder, not an automatic renewal. Request the next
reservation through Windscribe and update the port before redeploying. To stop
forwarding incoming peers, remove those two fields and deploy qBittorrent again.
The [seeding operations guide](docs/seeding.md) covers validation and the planned
move to a static IP if the trial is effective.

The administrator username/password are retained in protected
`access.json`. If you change qBittorrent's password through its UI, update that file
and deploy again so the importer can authenticate. Redeployment preserves user
accounts, session data, books, and enrolled gateway identities.

To rename an existing administrator, use the application's user/account settings,
then update the matching username in `access.json` and deploy again. Renaming the
Calibre-Web account preserves its user ID, library access, and Kobo token.

See [Kobo setup](docs/kobo.md) to pair a reader, and [operations](docs/operations.md)
to back up state before substantial changes.

## Kobo Tailscale source

The Clara BW installation uses our fork, [klever-lab/kobo-tailscale](https://github.com/klever-lab/kobo-tailscale),
pinned to commit `e5039bc5504ef0c9d5bff67f12968039c8c2a002`:

```bash
git clone https://github.com/klever-lab/kobo-tailscale.git "$HOME/kobo-tailscale"
git -C "$HOME/kobo-tailscale" checkout --detach e5039bc5504ef0c9d5bff67f12968039c8c2a002
```

Follow the fork's `clara-bw/README.md` for installation. It pins and verifies the
official Tailscale archive. Check the reader's firmware and back up its settings
before copying an installer to it; NickelMenu currently does not support firmware
5.x. Verify installation and a complete sync on the reader; see the recorded
[physical checks](docs/verification.md#clara-bw-installation-and-pairing).

Apply Guaranine's reviewed policy for `tag:guaranine-kobo` before enrollment. Its
only service grant is Books HTTPS. Issue a single-use, preauthorized enrollment
key for that tag, expiring within one hour; keep the operator API token off the
reader. Preserve an existing reader identity when reinstalling.

For a stock reader, stage the verified NickelMenu package as `.kobo/KoboRoot.tgz`,
the pinned fork's Clara BW scripts and official ARM archive under
`kobo-tailscale/clara-bw/`, and the shell scripts from `integrations/kobo/` under
`.adds/self-hosted-kobo/`. That directory also takes a temporary `auth.key` and a
`books-host` file containing the gateway's Tailscale IPv4 address and full HTTPS
hostname on separate lines. Keep these generated files outside Git.

Copy `integrations/kobo/nickelmenu` into `.adds/nm/self-hosted-tailscale`.
It provides **Set up Tailscale**, live **Tailscale status**, **Setup result**,
**Storage status**, and the laptop-access controls described in [Kobo operations](docs/kobo.md#direct-laptop-maintenance).
Eject, unplug, wait for NickelMenu to install, enable Wi-Fi, then run setup. The
bootstrap consumes the key into private system storage before authentication,
deletes it on success and checks private Books HTTPS without bypassing certificate
validation. Reconnect USB to read `status.log` and the selected firewall-backend
messages in `backend-check.log`. Verify native backend initialization and private
HTTPS connectivity; netfilter mode `off` alone does not establish backend support.

Keep downloaded archives, prepared device files, enrollment keys and identity
backups under the protected operator directory, outside both checkouts. When
updating the fork, validate it and update the pinned commit here together.

## klever.lol Mail

Manage the Stalwart + Roundcube deployment, `@klever.lol` mailbox minting,
Cloudflare Email Routing relay, and Resend outbound DNS records with `./mail`.
See [klever.lol Mail operations](docs/mail.md) for required Cloudflare token
permissions, outbound Resend relay setup in Stalwart, and in-cluster SMTP/JMAP
access for Guaranine workloads.

```bash
./mail deploy
./mail capture-admin
./mail mint kian
./mail setup-cloudflare
./mail setup-resend
./mail deploy
./mail status
```

## Tests

On Linux, install `bubblewrap`, `shellcheck` and an `awk` implementation, then run:

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --with-requirements requirements.txt python -m unittest discover -s tests -v
shellcheck integrations/kobo/*.sh apps/qbittorrent/network.sh
```

Also run the [isolated VPN packet fixture](docs/seeding.md#local-initializer-verification-2026-11-17)
with its listed tools installed:

```bash
uv run --no-project --with-requirements requirements.txt python scripts/test-vpn-network.py
```

The Kobo tests enforce NickelMenu 0.6.0's timeout limits and execute the shipped
menu commands and status helper in isolated namespaces with synthetic Wi-Fi,
daemon and HTTPS responses. They cover missing setup results, stalled commands,
live connectivity, storage output and laptop-access controls. They fail if bubblewrap is unavailable;
they do not use a reader, credentials or network access.

The test workflow runs the full suite on pushes and pull requests using a standard
GitHub-hosted runner. These tests do not replace physical checks of the Kobo UI,
firmware behavior, reconnects or book downloads.

After deploying qBittorrent, exercise the live admission policy with:

```bash
uv run --no-project --with-requirements requirements.txt python scripts/check_admission.py
```

This uses server dry runs against the existing cluster, including debug-container
updates. It creates no workloads. See [seeding operations](docs/seeding.md#vpn-routing-and-pod-security)
for the VPN exception and image-pin maintenance.
