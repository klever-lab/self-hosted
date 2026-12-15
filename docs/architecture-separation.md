# Architecture Separation: Platform, Deployment Config, and Application Code

This document defines the ownership boundary between **Guaranine** (Kubernetes platform), **Self-hosted** (service deployment catalog and cluster glue), and standalone **first-party application repositories**, and proposes a staged extraction path starting with `apps/tv`.

## 1. Three-layer ownership boundary

| Layer | Owns | Does Not Own |
| --- | --- | --- |
| **Guaranine** ([`klever-lab/guaranine`](https://github.com/klever-lab/guaranine)) | OVH control-plane VM and Kairos/Hadron laptop workers; K3s installation (`traefik`/`servicelb`/`local-storage` disabled); Tailscale node mesh and tailnet ACLs (`tag:guaranine-app-gateway`, `tag:guaranine-kobo`); `openebs-hostpath` (`Retain`) StorageClass; host `nftables` firewalls and opt-in controller public UDP `31820` ingress (`kairos/public-vpn.yaml`); OVH Books S3 bucket/IAM Terraform; cluster admission hardening, monitoring, Flux, Kairos operator | Per-application Kustomize manifests, app Secrets, app-specific `NetworkPolicy` rules, app build/release pipelines, or app business logic |
| **Self-hosted** (this repository) | Per-service Kustomize stacks under `apps/<service>/`; `restricted` PodSecurity compliance and `ValidatingAdmissionPolicy` exceptions (`apps/qbittorrent/security.yaml`); per-namespace `NetworkPolicy` isolation; shared Tailscale `edge` gateway (`components/edge/`); version/digest pins (`@sha256:...`, `release.json`, `vuetorrent.json`); operator deploy, render, admission, and backup CLIs (`./self-hosted`, `./friends-vpn`, `./mail`, `./althub`); external service Terraform (`apps/mail/terraform/`) | Long-term first-party application source code, app unit/UI test suites, or container/binary build & release CI |
| **First-party app repos** (standalone) | Application source code (`server.py`, Go packages, static web UI), app-owned CLI/TUI, app unit/integration tests, `Dockerfile` / build scripts, and GitHub Actions CI publishing immutable versioned OCI images (GHCR `@sha256:...`) or signed/checksummed artifacts | Cluster `kubeconfig`, `tailscale-state`, operator state (`~/.local/state/self-hosted`), namespace `NetworkPolicy`, PVCs, or production credentials |

### Cross-layer interface rules

1. **Credentials never cross into Git or app repos:** Cluster `kubeconfig` stays in `${GUARANINE_OPERATOR_DIR:-~/.local/state/guaranine-kairos}`; app secrets, VPN profiles, Terraform state, and backups stay in `${SELF_HOSTED_OPERATOR_DIR:-~/.local/state/self-hosted}` (`0700` dir, `0600` files) and are synced into Kubernetes `Secret`s at deploy time.
2. **Cluster build isolation:** Guaranine workers pull immutable pinned artifacts from registries or operator-verified releases—never compile application code inside cluster pods or on worker hosts.
3. **One-way consumption:** `self-hosted` pins and consumes released versions from first-party app repos using the same immutable digest discipline applied to upstream images. First-party app repos carry zero cluster-specific secrets or Guaranine node assumptions.

---

## 2. Complete repository inventory & classification

Every directory and script under `apps/`, `components/`, `integrations/`, `scripts/`, and `.github/workflows/` falls into one of three classes:

- **App code:** First-party application source/UI/build candidate for extraction.
- **Deploy config:** Service Kustomize manifests, container bootstrap/proxy glue, admission policies, and cloud IaC that stay in `self-hosted`.
- **Operator tooling:** Shared deployment, admission, recovery, or operator CLI tooling (stays in `self-hosted` unless explicitly split with an app CLI).

### Inventory

| Path | Contents | Class | Disposition & Notes |
| --- | --- | --- | --- |
| `apps/tv/` (`server.py`, `index.html`, `app.css`, `app.js`, `favicon.svg`, `LUCIDE-LICENSE.txt`, `cli.py`) | Python HTTP/API/scheduler server, static UI, Lucide license, CLI/TUI client | **App code** | **Stage 1 pilot extraction** to standalone repo + GHCR OCI image |
| `apps/tv/` (`kustomization.yaml`, `stack.yaml`) | Namespace, `PVC/data` (1Gi), `Service/tv`, `NetworkPolicy` (`tv`, `edge-upstream`), `Deployment/tv` | **Deploy config** | Stays in `self-hosted`; switches from `configMapGenerator` (`tv-app`) to pinned GHCR image |
| `apps/friends-vpn/live/` (`Dockerfile`, `LICENSE`, `build.sh`, `*.go`, `go.mod`, `go.sum`, `sing-box.patch`, `web/`) | Go WireGuard gateway + Access-protected web portal + patched `sing-box` build | **App code** | **Stage 2 extraction** building on existing `release.json` + release workflow |
| `apps/friends-vpn/` (`kustomization.yaml`, `stack.yaml`, `release.json`, `portal/kustomization.yaml`, `portal/stack.yaml`) | Gateway `NodePort` (`31820`), RBAC, `cloudflared` portal pod, `NetworkPolicy`, binary SHA-256 pin | **Deploy config** | Stays in `self-hosted`; consumes released binary or future GHCR image |
| `apps/calibre-web/` (`kustomization.yaml`, `stack.yaml`, `edge-proxy.yaml`, `Caddyfile`, `bootstrap.py`, `empty-library.db`, `empty-library.LICENSE`) | Upstream `calibre-web` + `caddy` proxy + `sabnzbd` inbox sidecar, DB bootstrap | **Deploy config** | Stays in `self-hosted` (upstream image + cluster glue) |
| `apps/qbittorrent/` (`kustomization.yaml`, `stack.yaml`, `security.yaml`, `files.yaml`, `book-importer.yaml`, `bootstrap.py`, `install_webui.py`, `network.sh`, `nginx.conf`, `vuetorrent.json`) | Upstream `docker-qbittorrent-nox` + `wireguard` init + `nginx-unprivileged` file server, `ValidatingAdmissionPolicy`, VueTorrent pin | **Deploy config** | Stays in `self-hosted` (upstream images + admission guard + VPN glue) |
| `apps/sabnzbd/` (`kustomization.yaml`, `stack.yaml`, `bootstrap.py`) | Upstream `sabnzbd` + config bootstrap + `books-inbox` sidecar | **Deploy config** | Stays in `self-hosted` |
| `apps/mail/` (`kustomization.yaml`, `stack.yaml`, `inbound-tunnel.yaml`, `roundcube-klever.inc.php`, `terraform/*.tf`) | Upstream `stalwart` + `roundcube` + `cloudflared`, Cloudflare Email Routing/Tunnel/Worker Terraform | **Deploy config** | Stays in `self-hosted` |
| `apps/mail/` (`bridge.py`, `worker/relay.js`) | HMAC HTTP-to-SMTP inbound bridge + Cloudflare Email Worker | **App code** | **Stage 3 keep-vs-extract** (~250 lines tightly coupled to `stack.yaml` and `terraform/main.tf`) |
| `components/edge/` (`kustomization.yaml`, `edge.yaml`) | Shared Tailscale Serve `Deployment/edge`, `ServiceAccount/edge`, `Secret/tailscale-state`, `Role`/`RoleBinding`, `default-deny` & `edge-transport` `NetworkPolicy` | **Operator tooling** | Stays in `self-hosted` (shared gateway component) |
| `integrations/books/` (`kustomization.yaml`, `import_books.py`, `book_storage.py`, `usenet_cart.py`, `althub_api.py`, `restore_books.py`, `greatest-200.json`) | Shared `ConfigMap/books-tools` component (OVH S3, Calibre upload, altHUB cart/API) + Gutenberg manifest | **App code** / **Deploy config** | **Stage 3 keep-vs-extract**; shared across 3 namespaces (`calibre-web`, `qbittorrent`, `sabnzbd`) and `scripts/` |
| `integrations/kobo/` (`bootstrap.sh`, `maintenance.sh`, `status.sh`, `nickelmenu`) | Kobo Clara BW NickelMenu + shell helpers pinned to `books.*.ts.net` | **Deploy config** | Stays in `self-hosted` (device-side cluster integration) |
| `scripts/manage.py` (`./self-hosted`), `scripts/check_admission.py`, `scripts/test-vpn-network.py` | Multi-app render/deploy/enroll/admission/backup CLI and VPN/admission verification | **Operator tooling** | Stays in `self-hosted` |
| `scripts/books_recovery.py`, `scripts/gutenberg.py`, `scripts/althub.py` (`./althub`) | OVH Books snapshot/restore, Gutenberg batch importer, altHUB CLI | **Operator tooling** | Stays in `self-hosted` (reuses `integrations/books/` + `manage.py`) |
| `scripts/friends_vpn.py` (`./friends-vpn`), `scripts/friends_vpn_cloudflare.py`, `scripts/friends_vpn_inventory.py`, `scripts/friends_vpn_release.py` | Friends VPN init, Cloudflare Access/Tunnel setup, device inventory, release staging | **Operator tooling** | `release.py` + deploy stay in `self-hosted`; device/user commands could stay or co-locate with extracted CLI |
| `scripts/mail.py` (`./mail`), `scripts/mail_cloudflare.py`, `scripts/mail_resend.py` | Mail deploy, Terraform wrapper, Stalwart bootstrap/`mint`, Cloudflare/Resend DNS | **Operator tooling** | Stays in `self-hosted` |
| `.github/workflows/test.yml` | ShellCheck, Python unittest suite (`tests/`), disposable netns VPN check | **Operator tooling** | Stays in `self-hosted` |
| `.github/workflows/friends-vpn-release.yml` | Builds `apps/friends-vpn/live` binary and publishes GitHub Release | **App code** (CI) | Moves to standalone `friends-vpn` repo in Stage 2 |

### Prioritized extraction order

1. **Priority 1 — `apps/tv` (Pilot):** Zero external PyPI dependencies, zero Cloudflare/Terraform coupling, zero cross-namespace dependencies, single `1Gi` PVC, and single `components/edge` gateway. Lowest blast radius for validating the GHCR OCI image workflow.
2. **Priority 2 — `apps/friends-vpn/live`:** Already an isolated Go module with its own `Dockerfile`, `build.sh`, `release.json`, and `.github/workflows/friends-vpn-release.yml`. Medium coupling via Kubernetes `Secret/friends-vpn-peers` + `ConfigMap/friends-vpn-active` and Cloudflare Access JWT validation.
3. **Priority 3 (Evaluate, likely keep) — `integrations/books` and `apps/mail` custom runtime (`bridge.py`, `worker/relay.js`):** `integrations/books` spans three namespaces and operator recovery scripts; `apps/mail` custom code is small and directly referenced by `apps/mail/terraform/main.tf` (`filesha256`) and `apps/mail/stack.yaml`.

---

## 3. Self-hosted service entry contract

Every `apps/<service>/` directory declares its deployment contract directly in Kustomize manifests (`kustomization.yaml`, `stack.yaml`, and optional sibling YAML/JSON files) enforced by `scripts/manage.py` and `scripts/check_admission.py`:

- **Kustomize entrypoint:** `apps/<service>/kustomization.yaml` sets `namespace: <service>`, includes `stack.yaml` (and `../../components/edge` for private Tailscale services or `../../integrations/books` for Books services), and defines any local `configMapGenerator` or patches (such as `apps/calibre-web/edge-proxy.yaml`).
- **Image & artifact pinning:** Every container and initContainer image uses an immutable `@sha256:...` digest. External binary/asset downloads use checksummed manifest pins (`apps/friends-vpn/release.json` for `tag`/`sha256`/`size`, `apps/qbittorrent/vuetorrent.json` for `version`/`url`/`sha256`).
- **Namespace & PodSecurity:** `Namespace` enforces `pod-security.kubernetes.io/enforce: restricted` (`latest`, plus `audit` and `warn`). Workloads set `automountServiceAccountToken: false`, `runAsNonRoot: true`, explicit non-zero UID/GID (`1000` or `2000`/`33`), `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities: {drop: [ALL]}`, and `seccompProfile: {type: RuntimeDefault}`. The sole exception (`apps/qbittorrent`) pairs `enforce: privileged` with `apps/qbittorrent/security.yaml` (`ValidatingAdmissionPolicy` + `Deny` binding `self-hosted-qbittorrent-security`) restricting root + `NET_ADMIN` to the single pinned short-lived `vpn` initContainer.
- **Placement, strategy & resources:** Stateful services declare `replicas: 1` and `strategy: {type: Recreate}`. Every container sets CPU/memory `requests` and `limits`, and `emptyDir` volumes set `sizeLimit`. Node placement uses `tolerations` (e.g., `dedicated=torrenting:NoSchedule` in `qbittorrent`) or `calibre_worker` `nodeSelector` injected by `manage.py`.
- **Storage & backup ownership:** Persistent volumes declare `ReadWriteOnce` PVCs provisioned by `openebs-hostpath` (`Retain`), using `fsGroup` + `fsGroupChangePolicy: OnRootMismatch` + `supplementalGroupsPolicy: Strict`. Services register PVC volume keys (`config`, `library`, `data`, `db`) and Secret names in `scripts/manage.py` `backup()` (and `scripts/books_recovery.py` for OVH snapshots).
- **Dependencies & NetworkPolicy boundaries:** Namespaces include `default-deny` (via `components/edge/edge.yaml` or `stack.yaml`) and allow only required DNS (`kube-dns` TCP/UDP `53`), explicit `edge-upstream` (`app: edge` -> app port), explicit in-cluster peers (e.g., `roundcube` -> `stalwart`, `book-importer` -> `qbittorrent:8080`, `jellyfin/edge` -> `download-files:8080`), or explicit external targets (e.g., `tv` -> `100.82.17.107/32:8060` Roku proxy, `qbittorrent` `wireguard-egress`). Private services use `components/edge` (`AllowFunnel: false` in `ConfigMap/edge-config`); public endpoints use either `cloudflared` (`friends-vpn-portal`, `mail-inbound-tunnel`) or Guaranine's opt-in UDP `31820` NodePort (`friends-vpn`).
- **Operator state & secrets:** All operator inputs live under `${SELF_HOSTED_OPERATOR_DIR:-~/.local/state/self-hosted}` (`config.json`, `access.json`, `books-s3.json`, `usenet.json`, `friends-vpn/`, `mail/`, `backups/`) and are never committed to Git. `Secret/tailscale-state` is declared empty in `components/edge/edge.yaml` and populated once on enrollment (`enroll()`), never overwritten on redeploy.

---

## 4. Release consumption, upgrades, and independent rollback

### First-party release consumption: GHCR OCI images vs. `release.json`

Extracted first-party applications should publish **multi-arch or amd64 immutable OCI images to GHCR** (`ghcr.io/klever-lab/<app>:<version>@sha256:<digest>`), consumed identically to upstream images (`stalwart`, `roundcube`, `calibre-web`, `sabnzbd`). For comparison, `apps/friends-vpn` currently uses `apps/friends-vpn/release.json` + `.github/workflows/friends-vpn-release.yml` + `scripts/friends_vpn_release.py`:

| Aspect | Digest-pinned GHCR OCI image (Preferred) | `release.json` + ConfigMap staging (`friends-vpn`) |
| --- | --- | --- |
| **Delivery mechanism** | Kubelet pulls `ghcr.io/klever-lab/<app>:<tag>@sha256:...` directly | Operator CLI fetches `.gz` from GitHub Releases, checks SHA-256, splits into 768 KiB immutable `ConfigMap`s (`friends-vpn-release-...`), and unpacks in an `initContainer` |
| **Manifest & GitOps compatibility** | Standard `kustomize` (`./self-hosted render` produces complete, runnable manifests); works natively with `ValidatingAdmissionPolicy` digest checks | Requires custom staging (`scripts/friends_vpn_release.py`) outside `kubectl kustomize`; `render` omits staged binary parts |
| **Cluster resource overhead** | Zero etcd overhead; kubelet caches image layers on workers | Stores up to 16 MiB across immutable `ConfigMap`s in etcd; old `ConfigMap`s accumulate unless pruned |
| **Runtime & arch flexibility** | Bundles runtime (`python`, static assets, certs) in one tested artifact; supports multi-arch manifests | Assumes pinned base image (`alpine:3.24.4`) provides compatible runtime; currently pins `kubernetes.io/arch: amd64` |
| **When to use** | Default for `apps/tv` (Stage 1) and all newly extracted services | Acceptable legacy/binary-only pattern for `friends-vpn` until migrated in Stage 2 |

### Independent deploy, upgrade, and rollback

1. **Per-service deploy:** `./self-hosted deploy <app>` (or `./friends-vpn deploy`, `./mail deploy`) renders only `apps/<app>/`, syncs Secrets/ConfigMaps, preserves `Secret/tailscale-state`, runs pod-level admission dry runs, and server-side applies workloads with a `self-hosted/config-sha256` rollout annotation. Other namespaces are untouched.
2. **Single-service upgrade:** Bump the image `@sha256:...` digest in `apps/<app>/stack.yaml` (or `release.json` for `friends-vpn`), commit to `self-hosted`, and run `./self-hosted deploy <app>`.
3. **Instant rollback without data loss:** `git revert <commit>` in `self-hosted` and re-run `./self-hosted deploy <app>`. Because server-side apply only updates the `Deployment` Pod template (with `strategy: Recreate`) and never deletes namespaces, `PersistentVolumeClaim`s (`Retain`), or `Secret/tailscale-state`, prior application data and Tailscale device identity remain intact.

---

## 5. Staged extraction proposal & pilot candidate (`apps/tv`)

### Staged roadmap

- **Stage 0 — Stabilize contract & runtime boundary:** Keep `apps/tv/server.py` configured purely via its existing environment variables (`TV_PROXY_HOST`, `TV_PROXY_PORT`, `TV_HOST_HEADER`, `TV_DATA_DIR=/data`, `TV_APP_DIR=/app`, `TZ`, `PYTHONDONTWRITEBYTECODE`) and `/api/health` endpoint so an `/app`-baked OCI image behaves identically to `ConfigMap/tv-app`.
- **Stage 1 — Pilot extraction of `apps/tv`:** Move `server.py`, `index.html`, `app.css`, `app.js`, `favicon.svg`, `LUCIDE-LICENSE.txt`, `cli.py`, and `tests/test_tv.py` to `klever-lab/tv`. Add a non-root `Dockerfile` (`FROM docker.io/library/python:3.13-slim@sha256:...`, `USER 1000:1000`, `COPY` app files to `/app`, `ENTRYPOINT ["python3", "-u", "/app/server.py"]`) and GitHub Actions release workflow pushing `ghcr.io/klever-lab/tv:<tag>@sha256:<digest>`. Update `apps/tv/` in `self-hosted` to consume that image.
- **Stage 2 — Extract `apps/friends-vpn/live`:** Move Go source, `sing-box.patch`, `Dockerfile`, `build.sh`, and `.github/workflows/friends-vpn-release.yml` to `klever-lab/friends-vpn`. Keep `apps/friends-vpn/stack.yaml`, `portal/stack.yaml`, and `release.json` (or switch to GHCR image) in `self-hosted`, preserving the `Secret/friends-vpn-peers` and `ConfigMap/friends-vpn-active` schema contract. Decide whether `./friends-vpn` device/user subcommands stay in `scripts/` or move to the app repo while `deploy`/`render`/`setup-portal` remain in `self-hosted`.
- **Stage 3 — Decide keep-vs-extract for `integrations/books` and `apps/mail` custom code:** Evaluate after Stages 1–2. Default recommendation: **keep both in `self-hosted`** because `integrations/books` is shared across three namespaces and `scripts/` recovery tools, and `apps/mail` custom code (`bridge.py`, `worker/relay.js`) is ~250 lines tightly bound to `apps/mail/terraform/main.tf` and `apps/mail/stack.yaml`.

### `apps/tv` pilot migration & rollback checklist

1. **Baseline & backup before cutover:** Run `./self-hosted status tv` and `./self-hosted backup` (captures `PVC/data` + `Secret/tailscale-state` outside Git). Record the current `edge` Tailscale IP/hostname (`https://tv.tail3a78b9.ts.net`).
2. **Stand up `klever-lab/tv`:** Copy `server.py`, `index.html`, `app.css`, `app.js`, `favicon.svg`, `LUCIDE-LICENSE.txt`, `cli.py`, and `tests/test_tv.py`. Verify `python3 -m unittest` passes in the new repo. Publish first immutable GHCR image `ghcr.io/klever-lab/tv:<version>@sha256:<digest>` running as UID/GID `1000` with read-only rootfs compatibility.
3. **Update `self-hosted` (`apps/tv/` & `scripts/manage.py`):**
   - In `apps/tv/kustomization.yaml`: remove `configMapGenerator` for `tv-app`; keep `namespace: tv` and `resources: [stack.yaml, ../../components/edge]`.
   - In `apps/tv/stack.yaml`: replace `image: docker.io/library/python:3.13-slim@sha256:...` and `command` with `image: ghcr.io/klever-lab/tv:<version>@sha256:<digest>`; remove the `app` `ConfigMap` volume and `/app` volumeMount while keeping `PVC/data` (`/data`), `tmp` (`emptyDir`), `TV_*` env vars, `securityContext`, probes, `Service/tv`, and both `NetworkPolicy` objects (`tv` including `100.82.17.107/32:8060` Roku ECP egress, and `edge-upstream`).
   - In `scripts/manage.py` (`deploy()` `app == 'tv'` branch): replace the `ROOT / 'apps/tv'` file read (`server.py`, `index.html`, `app.css`, `app.js`) in `fingerprints['tv']` with a hash of `domain` and the rendered `apps/tv` deployment image/manifest so `deploy tv` no longer expects source files in `apps/tv/`.
   - Preserve CLI compatibility: ensure `tv` CLI (`TV_API_URL` and `${SELF_HOSTED_OPERATOR_DIR:-~/.local/state/self-hosted}/config.json` hostname lookup) remains installable from `klever-lab/tv` (e.g., `uv tool install`) or via a thin wrapper if `./tv` / `apps/tv/cli.py` is kept during transition.
   - Remove migrated `apps/tv/` app source files and `tests/test_tv.py` from `self-hosted` only after the image cutover is verified.
4. **Validate & deploy cutover:** Run `./self-hosted render tv`, the test suite, and `./self-hosted deploy tv`. Confirm `Secret/tailscale-state` and `PVC/data` were not recreated (`kubectl -n tv get pvc,secret,pod`).
5. **Post-cutover verification:**
   - `curl -fsS https://tv.tail3a78b9.ts.net/api/health` succeeds over Tailscale (Funnel remains disabled).
   - Existing alarms, timers, presets, and Spotify state from `PVC/data` are intact in the web UI and via the `tv` CLI.
   - Roku ECP command/power query reaches `100.82.17.107:8060` through the existing `NetworkPolicy/tv` rule.
6. **Zero-data-loss rollback:** If any issue occurs, run `git revert <cutover-commit>` in `self-hosted` and `./self-hosted deploy tv` (restores `ConfigMap/tv-app` + `python:3.13-slim` pod spec without touching `PVC/data` or `Secret/tailscale-state`). If `PVC/data` contents were altered by a schema bug, restore `tv.tar.gz` from the pre-cutover `./self-hosted backup` snapshot.
