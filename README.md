# Self-hosted applications

Application deployments and integrations on [Guaranine](https://github.com/klever-lab/guaranine).
Guaranine owns the Kubernetes platform. This repository owns the applications.

- **qBittorrent / VueTorrent:** private HTTPS administration, persistent downloads, and a dedicated
  Windscribe kernel WireGuard tunnel (`wg0` interface binding and kill switch).
- **Calibre-Web / K Books:** authenticated HTTPS library, EPUB/KEPUB support, and
  per-user Kobo sync. The library is available only through Tailscale.
- **SABnzbd:** private HTTPS Usenet downloader with verified TLS, temporary downloads,
  and Frugal primary/bonus server presets. Provider access and an NZB indexer are separate accounts.
  The `./althub` operator CLI searches the indexer, inspects file formats and manages its cart.
- **Books inbox:** both downloaders publish completed books to a private OVH bucket.
  Calibre-Web checks the inbox every two minutes. Torrent payloads stay available for seeding.
- **Jellyfin file gateway:** read-only access to download payloads for the separately
  managed Jellyfin integration. Original files remain on the download volume.
- **Gutenberg reading list:** a fixed selection of 200 English classics from
  The Greatest Books ranking, imported on demand into the same library.
- **Friends VPN:** public WireGuard access with a separate client profile per
  device, self-service enrollment at `vpn.klever.lol`, and a dedicated
  Windscribe tunnel for internet traffic.
- **TV Control Deck (`apps/tv`):** private Tailscale HTTPS web app, shared JSON API,
  and 24/7 alarm/timer scheduler (`tv.tail3a78b9.ts.net`), paired with the `tv` shell
  CLI/TUI (`apps/tv/cli.py`), sending Roku ECP commands through `grafana-pi`'s
  socket-activated proxy.
- **klever.lol Mail (`apps/mail`):** self-hosted [Stalwart Mail Server](https://stalw.art/)
  and [Roundcube](https://roundcube.net/) webmail for `@klever.lol` behind private
  Tailscale HTTPS (`:443` Roundcube, `:8443` Stalwart Admin/JMAP), receiving inbound
  mail through Cloudflare Email Routing + an HMAC-signed Cloudflare Tunnel bridge
  (`^/inbound$` only, zero open SMTP ports) and sending via Resend. Managed with `./mail`.

Each application has its own namespace, storage, access policies, and deployment.
Deployments use digest-pinned upstream images on existing workers.

Start with [SETUP.md](SETUP.md). See [media imports](docs/media-imports.md),
[Usenet operation](docs/usenet.md), [Kobo setup](docs/kobo.md), and
[operations and recovery](docs/operations.md).
See [Friends VPN operations](docs/friends-vpn.md) for client access and revocation,
and [klever.lol Mail operations](docs/mail.md) for mailbox minting, Cloudflare
inbound relay setup, Resend outbound verification, and Guaranine workload API access.
The initial [verification record](docs/verification.md) lists completed checks and
their limits. See [architecture separation](docs/architecture-separation.md) for the
ownership boundary between Guaranine, this repository, and standalone application repos,
and [music clients research](docs/music-clients-research.md) for an evaluation of
tag-based music streaming and self-hosted library options.

This repository contains configuration and an empty Calibre library template.
Credentials, VPN profiles, book collections, user databases, and backups live outside Git.
