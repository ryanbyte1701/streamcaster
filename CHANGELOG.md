# Changelog

All notable changes to StreamCaster are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [1.6.0] - 2026-10-07

Security release, from a full security review of 1.5.0. **Read "Upgrading" before you deploy:** the login is now required, and the container no longer runs as root.

### Upgrading from 1.5.0

1. Replace your `docker-compose.yaml` with the new one, keeping your volume paths and settings. It now builds from GitHub (see Changed), and has new `AUTH_DISABLED`, `ALLOWED_HOSTS`, `ALLOWED_ORIGINS`, `PUID` and `PGID` settings, plus `cap_drop`, a new `cap_add` list and `security_opt`. While the repository is private, put a read-only GitHub token in `.env` next to it: `GITHUB_TOKEN=github_pat_...`.
2. If you don't set `AUTH_USER`/`AUTH_PASS`, a login is generated on first start. The user is `admin` and the password is printed in the log:
   `docker compose logs streamcaster | grep -A1 "generated a login"`. It is also kept in `./data/db/credentials.json`.
3. The app now runs as user/group `1000:1000`. For uploads, new folders and deletes, make the media folder writable by that user:
   `sudo chown -R 1000:1000 /srv/media`. Or set `PUID`/`PGID` to the folder's owner. Playout only needs read access. `./data/db` and `./certs` are fixed up automatically.
4. Using a web port below 1024 (e.g. `HTTPS_PORT: 443`)? Add `NET_BIND_SERVICE` to `cap_add`.
5. Rebuild and restart: `docker compose up -d --build`. Streams that were on air resume.

Scripts that call the API keep working once they send the login (`curl -u user:pass`).

### Security

- **Live telemetry WebSocket (`/ws`) required no login.** Anyone who could reach the server received every stream's configuration, including SRT passphrases. It now requires a short-lived token from `GET /api/session` (or the login header) and accepts only the app's own pages.
- **Any website could call the API.** CORS allowed every origin, so with no login set (the old default) a page you visited could read backups (SSH private key, settings) and change settings. CORS now applies only to `/live/*` (HLS/DASH for players).
- **Login is on by default.** Without `AUTH_USER`/`AUTH_PASS`, a random `admin` password is generated and stored owner-only. `AUTH_DISABLED=true` opts out (not recommended).
- **Cross-site request forgery.** Requests that change something (POST/PUT/PATCH/DELETE) from another site's page are refused with 403, based on `Origin` and `Sec-Fetch-Site`. Scripts and curl are unaffected. `ALLOWED_ORIGINS` adds trusted origins.
- **NTP settings could inject chrony directives.** chrony runs with the clock capability. Servers are now strictly validated (host name or IP, optional `:port`) before saving. A bad saved value (e.g. `host:abc`) previously crashed the app on every start; it is now reported in Settings instead.
- **Settings database was world-readable on the host.** It holds the backup password and passphrase and the SRT passphrases. The database, its WAL files, the generated login and the config folder are now owner-only (0600/0700).
- **SRT passphrases were returned by the API and shown in logs.** They now read `********`, and sending `********` back keeps the stored value. Passphrases and URL credentials are redacted from log lines.
- **Restore could write any file into the backup SSH folder.** Only the backup key pair and `known_hosts` are restored now. The backup host, user and port are re-validated on every use, including values from a restored database.
- **Everything ran as root.** The container starts as root only to fix ownership of its own folders, then drops to `PUID`/`PGID`. FFmpeg, ffprobe, the analyzer, srt-live-transmit and ssh run unprivileged with no capabilities. Only chronyd receives `SYS_TIME`, for NTP "Sync" mode. Compose now uses `cap_drop: ALL`, a minimal `cap_add` and `no-new-privileges`.
- **No browser security headers.** Added a Content-Security-Policy (the app's own scripts only), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `Cross-Origin-Opener-Policy` and `Permissions-Policy`.
- **DNS rebinding.** New optional `ALLOWED_HOSTS` setting: requests for any other host name get 421. `localhost` is always allowed for the health check.
- **API page stored the login in the browser.** Swagger UI no longer keeps it in localStorage.
- **SSH argument injection.** Backup user and host names may not start with `-`, `--` now precedes SSH and ssh-keyscan targets, and trusted host-key lines must be exactly `<host> <key-type> <base64>`.
- Unhandled errors return a generic `500` message; details go to the container log only.

### Added

- `GET /api/session`: the current login and a WebSocket token.
- Settings: `AUTH_DISABLED`, `ALLOWED_HOSTS`, `ALLOWED_ORIGINS`, `PUID`, `PGID`.
- The hls.js preview player is now served by the app instead of a public CDN, so preview works on networks without internet access. Listed on the About page.
- README: Security section, reverse-proxy notes, login and upgrade instructions, and new troubleshooting entries.

### Changed

- **`docker-compose.yaml` builds the image straight from GitHub** (`https://github.com/ryanbyte1701/streamcaster.git#main`). The compose file works on its own, including pasted into a Portainer stack, with no clone or local `Dockerfile` needed. While the repository is private, the build reads a GitHub token from `GITHUB_TOKEN` and passes it as the `GIT_AUTH_TOKEN` build secret; the token isn't stored in the image. `pull_policy: build` keeps Compose from looking for the image on Docker Hub. To build from a local clone, use `build: .`.
- SRT host fields accept only a host name or IP. SRT stream IDs must be printable and at most 512 characters.
- NTP alarm threshold is limited to 1–3,600,000 ms.
- API responses carry `Cache-Control: no-store`.
- Version 1.6.0.

## [1.5.0] - 2026-10-07

First public release.

### Added

- **Streamer (file playout)** to multicast UDP or RTP (SMPTE ST 2022-2), SRT, HLS and MPEG-DASH, in any combination per stream.
  - Start/stop times, loop count (including infinite), and scheduled file replacement (immediately or at a date/time).
  - Passthrough by default; optional transcode to H.264/AAC with resize and deinterlace.
  - Constant-bit-rate multicast with paced packets, TTL 64 by default, DSCP for RTP, and 1, 4 or 7 TS packets per datagram.
- **ReStreamer:** HLS/DASH (highest-quality variant), SRT or multicast in; multicast/RTP or SRT out.
- **Stream analysis** (toggle per stream): a 0–100 score from TR 101 290-style transport checks, delivery timing and loss, frozen/black/silent content, EBU R128 loudness and SMPTE 2022-2 compliance.
- Limits of 20 streams and 500 Mbps, both configurable.
- Live CPU, memory, disk and network tiles with detail pop-ups.
- Media library with upload and file inspection.
- NTP primary/backup (chrony) in Sync or Monitor mode.
- SSH/SCP backup and restore, with key or password login, optional AES-256 encryption and scheduled backups.
- HTTPS (own certificate, or a self-signed one generated on first start), plus an optional login.
- Built-in API page (Swagger UI, OpenAPI 3.1).
- Light and dark themes.
- FFmpeg 9.0 static build, Debian 13 base image.

[1.6.0]: https://github.com/ryanbyte1701/streamcaster/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/ryanbyte1701/streamcaster/releases/tag/v1.5.0
