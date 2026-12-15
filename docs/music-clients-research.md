# Tag-Based Music Clients & Platforms Research

Evaluation of paid streaming services, hybrid clients, and self-hosted stacks for playing music by **multi-dimensional tags** (main category + subcategory, e.g., `rap AND Chinese` or `blues AND acoustic`) rather than manual playlists, assessed against this repository's downloaders and [Guaranine architecture](architecture-separation.md).

## 1. Executive Summary & Recommendations

| Use Case | Top Pick | Why It Fits | Key Tradeoffs / Blockers |
| --- | --- | --- | --- |
| **Paid / Hybrid (Streaming + Owned)** | **Apple Music** *(pragmatic)* or **Roon + Qobuz/TIDAL** *(audiophile)* | **Apple Music** supports true nested boolean `AND`/`OR` Smart Playlists (`Genre` + `Grouping`/`Comments`) syncing across desktop and iPhone. **Roon** unifies local files + Qobuz/TIDAL with rich Focus filters. | **Apple Music:** Smart Playlists can only be created/edited on macOS/Windows; no FLAC (ALAC uploads transcode to 256 kbps AAC in iCloud). **Roon:** ~$15/mo + streaming sub; Focus multi-tag selects `OR` within Tags; requires `hostNetwork: true` (blocked by Guaranine restricted PodSecurity). |
| **Pure Self-Hosted (Reusing Existing Jellyfin)** | **Jellyfin** (`streams.tail3a78b9.ts.net`) + **Symfonium** *(Android)* / **Feishin** *(Desktop)* | Zero new server deployment; reuses the existing Jellyfin pod already wired to qBittorrent's `download-files` gateway. **Symfonium** builds a local DB for true `AND`/`OR` Smart Filters + shuffle. | **Metadata & iOS gap:** Native Jellyfin ignores `MOOD`/`STYLE`/`GROUPING` without `jellyfin-musictags-plugin`; Finamp & Jellyfin Web lack ad-hoc multi-tag `AND` + shuffle; Symfonium is Android-only and proprietary; `download-files` is read-only HTTP (cannot retag seeding torrents in place). |
| **Dedicated Self-Hosted Tag-First Stack** | **Navidrome** (OpenSubsonic) + **Beets / Picard** + **Feishin** *(Desktop)* + **Symfonium** *(Android)* / **Amperfy** *(iOS)* | Purpose-built for tag-first libraries: post-BFR (v0.55+) natively indexes multi-value `GENRE`/`MOOD`/`GROUPING` and custom `navidrome.toml` tags (`TXXX:SUBGENRE`), with `.nsp` JSON boolean `AND` Smart Playlists + Feishin rule editor. Fits Guaranine `restricted` PodSecurity cleanly (`runAsNonRoot`, `readOnlyRootFilesystem`, ~150–300 MiB RAM, `components/edge`). | Adds a new namespace/PVC on Guaranine (`openebs-hostpath` `ReadWriteOnce`). Owned files only (no Spotify/Qobuz/TIDAL mix). Navidrome's own Web UI lacks a Smart Playlist rule editor (requires Feishin or `.nsp` JSON files). |

**Next step if proceeding:**
1. **If you need streaming catalog + owned tracks today:** Test **Apple Music** Smart Playlists (`Genre` = main category, `Grouping` = subcategory) before paying for Roon, or accept separate streaming + owned apps.
2. **If you prefer zero new cluster services first:** Check whether your primary mobile client is Android (**Symfonium** against existing Jellyfin + `jellyfin-musictags-plugin`) or iOS (**Finamp** falls short for ad-hoc `AND` queries).
3. **If you want clean multi-dimensional tags across desktop + mobile on Guaranine:** Deploy **Navidrome** (`apps/navidrome/` behind `components/edge`) fed by a seeding-safe **Beets / MusicBrainz Picard** pipeline from `apps/sabnzbd` and `apps/qbittorrent` after approving the indie OSS dependencies in Section 4.

---

## 2. Paid Streaming Services & Hybrid Clients

### Comparison Matrix

| Platform | Multi-Tag Boolean `AND` Playback | Save Dynamic View & Shuffle | Owned + Streaming Mix | Mobile + Desktop Parity | Cost & Platform Notes |
| --- | --- | --- | --- | --- | --- |
| **Roon (+ Roon ARC)** | **Partial** (Cross-facet `AND`; within Tags is `OR`, requires `-Tag` inversion workaround) | Yes (Bookmarks + Focus + Shuffle) | **Yes** (Local files + Qobuz and/or TIDAL) | High (Desktop/tablet full Focus; ARC mobile focuses on synced bookmarks/tags) | ~$14.99/mo, ~$12.49/mo annual, or $829.99 lifetime + Qobuz/TIDAL sub; x86_64 server, 4+ GB RAM, not K8s-restricted friendly |
| **Apple Music** | **Yes** (`Match all` + Option/Alt nested rules on `Genre`, `Grouping`, `Comments`) | Yes (Smart Playlists + Shuffle) | **Yes** (`Sync Library` / iCloud Music Library) | **Asymmetric** (Create/edit Smart Playlists on macOS/Windows only; play/shuffle on iOS/Android) | $10.99/mo individual; no FLAC (use ALAC/AAC/MP3; unmatched cloud uploads convert to 256 kbps AAC) |
| **Spotify** | **No** (Single-playlist/liked-song text filter; no user multi-tag schema) | No (Algorithmic "Daylist"/Mixes or manual playlists only) | **Poor** (Local files sync per-device via Wi-Fi; cannot tag/mix globally) | High for playlists; no tag workflow | Paid Premium; forces manual playlists |
| **YouTube Music** | **No** (Mood/activity chips on Home only; no custom track tags or boolean rules) | No | **Partial** (Cloud locker uploads up to 100k tracks, isolated from YT catalog tags) | High for playlists; no tag workflow | Paid Premium; manual playlists only |
| **TIDAL** | **No** (Static genre/mood browse pages; no custom multi-tag filtering) | No | **No** (Streaming only; **Plex + TIDAL integration was discontinued**) | Mobile/desktop apps only | HiRes lossless; no user tag engine |
| **Qobuz** | **No** (Genre browse + album editorial tags; no multi-tag `AND` rules) | No | **No** (Streaming + purchased downloads; **use Roon** to mix with owned files) | Mobile/desktop apps only | Lossless HiRes; no dynamic tag engine |
| **Deezer** | **No** ("Flow" mood wheel + genre channels; no boolean tag queries) | No | **No** (Legacy MP3 upload effectively deprecated) | Mobile/desktop apps only | Streaming only; manual playlists |
| **Bandcamp** | **Partial (Discovery only)** (Web/app tag browse, not a personal multi-tag `AND` shuffle player) | No | **Owned purchases only** (Download FLAC/MP3 to self-host) | Minimal streaming player | Free / pay-per-release; best treated as an acquisition source |

### Key Takeaways (Paid & Hybrid)

- **Mainstream streaming services force playlist workflows:** Spotify, YouTube Music, TIDAL, Qobuz, and Deezer do not expose user-editable multi-value `Genre`/`Subgenre`/`Mood` fields or boolean `AND` smart views. Because **Plex discontinued its TIDAL integration**, Plexamp can no longer bridge owned libraries with commercial streaming.
- **Roon (+ Roon ARC):** Best-in-class metadata graph merging local FLACs with **Qobuz** and **TIDAL**, backed by **Roon Labs** (owned by **Harman International / Samsung**). Two caveats apply: (1) Focus applies `AND` *across* categories (`Genre` + `Format` + `Year`) but `OR` *within* custom Tags unless you exclude tags via `-Tag` inversion; (2) Roon Server requires x86_64 Linux, >=4 GB RAM, SSD database storage, and local multicast/SSDP discovery (`hostNetwork: true` in Kubernetes)—violating Guaranine's `restricted` PodSecurity and running as a self-updating proprietary binary incompatible with `readOnlyRootFilesystem: true`. Roon ARC works remotely over Tailscale, but Roon Server itself would have to live on a dedicated host outside Guaranine's restricted pod sandbox.
- **Apple Music:** Surprisingly strong for the exact `main category + subcategory` pattern using desktop **Smart Playlists** (`Match all` + Option/Alt-nested rules, e.g., `Genre contains Rap` `AND` `Grouping contains Chinese`). Rules sync via **Sync Library** to iPhone/Android for live dynamic playback and shuffle. Limitations: rule editing requires macOS or Windows (on iOS you can only read/play synced Smart Playlists or build slower **Shortcuts** / third-party apps like **Miximum**), and FLAC files must be converted to ALAC before import (with unmatched cloud uploads transcoded to 256 kbps AAC).

---

## 3. Self-Hosted Servers & Tag-Capable Clients

### Server & Local-Manager Comparison Matrix

| Option | Multi-Tag (`Genre` + `Subcategory`) | Boolean `AND` + Dynamic Shuffle | Mobile + Desktop Clients | Guaranine `restricted` K8s Fit | Publisher / Governance |
| --- | --- | --- | --- | --- | --- |
| **Existing Jellyfin** (`streams.tail3a78b9.ts.net`) | **Weak natively** (Splits `GENRE`; needs `jellyfin-musictags-plugin` for `MOOD`/`STYLE`/`GROUPING`) | **Client-dependent** (Web/Finamp: no ad-hoc `AND`; Symfonium: yes; `jellyfin-smartlists-plugin` helps server-side) | Finamp (iOS/Android/Desktop), Symfonium (Android), Feishin (Desktop/Web) | **Already deployed** (Add-on plugins run inside Jellyfin config PVC) | **Jellyfin Project** (Community OSS, GPLv2; Open Collective); plugins are indie |
| **Navidrome** (OpenSubsonic) | **Strong** (BFR v0.55+ native multi-value `genre`/`mood`/`grouping` + custom `navidrome.toml` tags) | **Strong** (`.nsp` JSON `all`/`any`/`not` + Feishin visual rule editor + Symfonium Smart Filters) | Feishin (Desktop/Web), Symfonium (Android), Amperfy (iOS), Tempo/Tempus (Android) | **Excellent** (Single Go binary, `runAsNonRoot`, `readOnlyRootFilesystem: true`, `components/edge`) | **Indie OSS** (`deluan/navidrome`, GPLv3) |
| **Plex + Plexamp** | **Good** (Genres, Moods, Styles via MusicBrainz/Last.fm + user tags) | **Strong** (Smart Collections / Smart Playlists with `Match all` + Plexamp Sonic Sage/Radio) | Plexamp (iOS/Android/macOS/Windows/Linux) + Plex Web | **Fair** (Needs `TMPDIR`/writable `/config` + `/transcode`; closed-source + Plex cloud auth) | **Plex, Inc.** (Commercial company; proprietary; **Plex Pass** $6.99/mo, $69.99/yr, $249.99/5yr, $749.99 lifetime as of Jul 2026) |
| **Lyrion Music Server (LMS)** | **Strong** (Multi-value tags + *Custom Tag Importer* plugin) | **Strong** (*Dynamic Playlists* + *Dynamic Playlist Creator* SQLite rules) | Material Skin Web/PWA, Squeezer (Android), iPeng (iOS) | **Fair** (Perl server; Squeezebox ecosystem geared toward home LAN multi-room) | **LMS Community** (GPLv2, formerly Logitech) |
| **Funkwhale** | **Moderate** (Standard tags; designed around federated pods/channels) | **Weak** (Tag radios, no deep boolean expression builder) | Web UI, Otter/Dandelion (community mobile) | **Heavy** (Django + Celery + Redis + Postgres stack; overkill for single-user Guaranine) | **Funkwhale Collective** (French non-profit association, AGPLv3) |
| **Koel** | **Basic** (Single-string primary genre focus) | **Basic** (Flat smart playlist rules) | Web UI + paid Koel mobile app | **Moderate** (PHP/Laravel + DB; less tag-capable than Navidrome) | **Indie OSS + Commercial** (`phanan/koel`, MIT + paid Koel Plus) |
| **MusicBee / foobar2000** | **Elite** (Native multi-value Vorbis/ID3v2.4 + custom fields) | **Elite** (`foobar2000` query console; `MusicBee` UI + auto-playlists) | Desktop-first (`MusicBee`: Windows; `foobar2000`: Win/macOS/Linux + mobile UPnP) | **N/A** (Local desktop players; no self-hosted HTTPS server) | **Closed freeware** (Single authors: Steven Mayall / Peter Pawlowski) |
| **Strawberry / Swinsian** | **Moderate/Limited** (`Strawberry`: standard Qt; `Swinsian`: flattens multi-value tags to strings) | **Basic** (Smart playlists; Swinsian `Match all`) | Desktop-only (`Strawberry`: Linux/macOS/Win; `Swinsian`: macOS) | **N/A** (Local desktop players; no mobile remote sync) | `Strawberry`: Indie OSS (GPLv3); `Swinsian`: Indie commercial macOS app |

### Can Existing Jellyfin (`streams.tail3a78b9.ts.net`) Satisfy This Requirement?

1. **Where reusing Jellyfin works:** Jellyfin is already deployed, exposed privately, and connected to qBittorrent via `apps/qbittorrent/files.yaml` (`Deployment/download-files` read-only nginx gateway + `jellyfin-importer-api`). If you use **Android** as your mobile device and accept **Symfonium** (paid proprietary Android app), Symfonium syncs Jellyfin's catalog into a local SQLite cache and evaluates arbitrary multi-tag boolean `AND`/`OR` Smart Filters + instant shuffle on-device.
2. **Where Jellyfin's metadata & client model falls short:**
   - **Tag ingestion gaps:** Out of the box, Jellyfin 10.10+ splits delimited `GENRE` tags, but ignores `MOOD`, `STYLE`, `GROUPING`, and custom `TXXX` tags unless you install and maintain third-party plugins (**`jellyfin-musictags-plugin`** to map embedded tags into `Key:Value` Jellyfin tags, plus **`jellyfin-smartlists-plugin`** for server-side rule playlists).
   - **Mobile/desktop parity gaps:** **Finamp** (iOS/Android/Desktop, MPL-2.0) is clean for offline caching and genre browsing, but does not provide an ad-hoc `Genre = rap AND Tag = Chinese` boolean query builder. **Feishin** (Desktop/Web, GPLv3) connects to Jellyfin, yet its visual Smart Playlist rule builder targets **Navidrome's native API**, not Jellyfin.
   - **Torrent gateway mismatch:** Jellyfin's existing `download-files` gateway streams raw files over HTTP `GET` from qBittorrent's `/downloads` PVC. It cannot modify tags on seeding torrents, so badly tagged torrents still require a separate tagged copy or staging library.

### Why Navidrome + OpenSubsonic Is the Strongest Dedicated Self-Hosted Pick

- **Native multi-dimensional tag engine:** Starting with the v0.55 BFR release, Navidrome parses true multi-value Vorbis comments (`FLAC`/`Opus`) and ID3v2.4 frames (`MP3`)—or configurable delimiters (`Genre.Split`)—and lets `navidrome.toml` expose arbitrary custom tags (`[Tags.Subgenre]`, `Style`, `Mood`, `Language`) directly to Smart Playlists and OpenSubsonic clients.
- **Dynamic boolean `AND` playback:** You can store `.nsp` JSON playlists in the library (e.g., `{"all": [{"is": {"genre": "Rap"}}, {"is": {"language": "Chinese"}}], "sort": "random"}`) or build/edit them graphically in **Feishin** (desktop). On Android, **Symfonium** supports both `.nsp` playlists and ad-hoc client-side boolean Smart Filters; on iOS, **Amperfy** (GPLv3) syncs and shuffles server-side `.nsp` Smart Playlists offline (though iOS lacks an ad-hoc Symfonium equivalent). **Tempo / Tempus** (GPLv3) offers a lighter open-source Android client.
- **Guaranine compatibility:** Single Go binary with official multi-arch images, runs cleanly with `runAsNonRoot: true`, `readOnlyRootFilesystem: true` (writable `/data` PVC + `/tmp` `emptyDir`, music mounted `:ro`), `capabilities: {drop: [ALL]}`, low memory (~150–300 MiB), and `components/edge` private Tailscale Serve (`AllowFunnel: false`).

---

## 4. End-to-End Self-Hosted Ingestion & Tagging Workflow

### Repository Constraints That Shape the Pipeline

- **SABnzbd (`apps/sabnzbd`):** Runs `restricted` PodSecurity (`UID/GID 1000`, `readOnlyRootFilesystem: true`). Crucially, `/downloads` is an **ephemeral `20Gi` `emptyDir`** (`apps/sabnzbd/stack.yaml`), so completed Usenet audio **must** be moved/published off `/downloads` before pod restarts—mirroring how `books-inbox` (`integrations/books/import_books.py`) watches SABnzbd history and publishes completed files to OVH S3. `./althub` (`scripts/althub.py`, `integrations/books/althub_api.py`) already defines `audio` (`3000`), `audio-mp3` (`3010`), `audio-video` (`3020`), `audio-audiobook` (`3030`), `audio-lossless` (`3040`), and `audio-podcast` (`3050`).
- **qBittorrent (`apps/qbittorrent`):** Retains payloads on a `200Gi` `openebs-hostpath` PVC (`downloads`) and enforces seeding-safety: originals under `/downloads/complete` **must never be modified, moved, or retagged in place**.
- **Storage & node locality (`openebs-hostpath`):** PVCs are `ReadWriteOnce` pinned to a single Kairos worker node (`Retain` reclaim policy). Unless a music server is explicitly co-scheduled on qBittorrent's worker node, cross-pod ingestion should either stage via OVH S3 (like `books-s3`) or fetch over an authenticated/network-policied HTTP `GET` gateway (like `apps/qbittorrent/files.yaml`) into the music server's own `/music` PVC.

### Recommended Tagging Schema & Pipeline Architecture

Use a clean two-layer tag schema in **Vorbis Comments (FLAC/Opus)** and **ID3v2.4 (MP3)** so both Navidrome and Jellyfin+MusicTags read identical metadata:
- **`GENRE`** (multi-value): broad primary categories (`Rap`, `Blues`, `Electronic`, `Jazz`).
- **`STYLE` / `MOOD` / `GROUPING` or `TXXX:LANGUAGE`** (multi-value): independent subcategory dimensions (`Chinese`, `Acoustic`, `90s`, `Late Night`).

```text
  [Usenet] ./althub search --category audio-lossless "Artist Album"
      │  (manual NZB or cart add, category=music)
      ▼
  apps/sabnzbd (/downloads/complete/music, ephemeral 20Gi emptyDir)
      │                                          [Torrents] apps/qbittorrent
      │                                              │  (category=music, /downloads/complete/music
      │                                              │   on 200Gi PVC; originals stay untouched to seed)
      ▼                                              ▼
  music-inbox publisher (copy/stream bytes; never edit qBittorrent files in place)
      │  (via OVH S3 music-inbox or internal read-only HTTP gateway)
      ▼
  Tagger Stage: Beets (CLI/container, non-root) + MusicBrainz Picard (manual desktop edge cases)
      │  1. Lookup MusicBrainz/AcoustID; write multi-value GENRE + STYLE/MOOD/TXXX:LANGUAGE
      │  2. Move clean tagged tree -> /music/Artist/Album/Track.flac (PVC on music server)
      ▼
  Music Server (Navidrome w/ navidrome.toml custom tags + .nsp  OR  Jellyfin + MusicTags)
      │  (exposed privately via components/edge Tailscale HTTPS, AllowFunnel: false)
      ▼
  Clients: Feishin (Desktop/Web) │ Symfonium (Android) │ Amperfy / Finamp (iOS)
```

**Tool roles in the tagging stage:**
- **MusicBrainz Picard** (desktop GUI): Best for interactive curation and multi-value `GENRE`/`MOOD`/`STYLE` scripting (`ID3v2.4` / Vorbis) on tricky albums, compilations, or non-English releases (e.g., adding `Language=Chinese` or `Acoustic` tags accurately).
- **Beets** (CLI/Python): Best for automated post-download normalization (`lastgenre`, `fetchart`, `embedart`, custom flexible attributes written to FLAC/ID3). Supports non-root `readOnlyRootFilesystem` containers when `/config`, `/music`, and `/tmp` are mounted.
- **Lidarr** (optional automation): Handles automated artist monitoring + qBittorrent/SABnzbd dispatch (supports `PUID`/`PGID` + `read_only` with `tmpfs` `/tmp`/`/run`), **but** has weak custom multi-tag enrichment; if used, disable heavy retagging in Lidarr and pass downloads through Beets/Picard before library import.

### Supply-Chain & Governance Classification

> [!IMPORTANT]
> Per `self-hosted` policy, all images must be digest-pinned (`@sha256:...`) and non-root. **Indie / community-maintained projects** below require Kian's explicit approval before adding manifests or deploying workloads.

| Component | Role | Publisher / Governance | License / Model | Classification |
| --- | --- | --- | --- | --- |
| **Apple Music** | Hybrid streaming + owned | Apple Inc. | Commercial SaaS | **Accountable Company** |
| **Roon (+ Roon ARC)** | Hybrid audiophile server/client | Roon Labs (Harman International / Samsung) | Commercial proprietary | **Accountable Company** |
| **Plex + Plexamp** | Self-hosted server + player | Plex, Inc. | Proprietary + paid Plex Pass | **Accountable Company** |
| **Spotify / YouTube Music / TIDAL / Qobuz / Deezer / Bandcamp** | Streaming / store | Spotify AB / Google LLC / Block, Inc. / Xandrie SA / Deezer S.A. / Songtradr | Commercial SaaS | **Accountable Company** |
| **MusicBrainz Picard** | Desktop metadata tagger | **MetaBrainz Foundation** (US 501(c)(3) non-profit) | GPLv2 OSS | **Established Foundation** |
| **Jellyfin** | Self-hosted media server | **Jellyfin Project** (Open Collective community org) | GPLv2 OSS | **Established Community Project** *(already deployed)* |
| **Lyrion Music Server (LMS)** | Self-hosted audio server | **LMS Community** (formerly Logitech) | GPLv2 OSS | **Community / Former Corporate** *(approval needed)* |
| **Funkwhale** | Federated audio server | **Funkwhale Collective** (French 1901 non-profit) | AGPLv3 OSS | **Non-profit Association** *(approval needed)* |
| **Navidrome** | Tag-first OpenSubsonic server | Deluan Quintão (`deluan`) & contributors | GPLv3 OSS | **Indie / Community** *(requires Kian approval)* |
| **Beets** | Automated CLI music tagger | Adrian Sampson & `beetbox` contributors | MIT OSS | **Indie / Community** *(requires Kian approval)* |
| **Lidarr** | Automated music PVR | Servarr team & contributors | GPLv3 OSS | **Indie / Community** *(requires Kian approval)* |
| **`jellyfin-musictags-plugin` / `jellyfin-smartlists-plugin`** | Jellyfin metadata & smart playlists | Individual GitHub maintainers | OSS | **Indie Maintainer** *(requires Kian approval)* |
| **Feishin / Finamp / Amperfy / Tempo (Tempus)** | Open-source desktop & mobile clients | Individual OSS maintainers (`jeffvli`, `finamp-app`, `BLeeEZ`, `eddyizm`) | GPLv3 / MPL-2.0 | **Indie / Community** *(client-side; requires approval)* |
| **Symfonium** | Android OpenSubsonic/Jellyfin client | Tolriq (solo commercial developer) | Closed-source paid app | **Indie Commercial** *(client-side; requires approval)* |
| **MusicBee / foobar2000 / Swinsian / Strawberry** | Local desktop library players | Solo devs (`MusicBee`, `foobar2000`, `Swinsian`) / `Strawberry` (`jonaski`, GPLv3) | Closed freeware / commercial / GPLv3 | **Indie Maintainer** *(desktop-only)* |
