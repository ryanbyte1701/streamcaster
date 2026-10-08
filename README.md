# StreamCaster

File playout server and live restreamer for broadcast IP networks, in one Docker container.

StreamCaster plays `.ts`, `.mpg`, `.mp4`, `.mkv` and other files from a folder on the host and streams them in real time. Outputs are **multicast (UDP or RTP / SMPTE ST 2022-2)**, **SRT**, **HLS** and **MPEG-DASH**. A web UI handles files, start/stop schedules, loops, scheduled file replacement, live restreams, stream quality analysis, NTP, backups and live host metrics. A full REST API covers the same functions.

What's new in each version: [CHANGELOG.md](CHANGELOG.md).

![Streamer page, dark theme](docs/screenshots/streamer-dark.png)

## Highlights

- **Playout ("Streamer"):** up to 20 streams and a 500 Mbps total budget, both configurable. Each stream has its own start and stop time, loop count (including infinite) and scheduled file replacement.
- **Outputs:** multicast UDP or RTP (SMPTE ST 2022-2, CBR, DSCP, TTL 64), SRT listener or caller, HLS and DASH. Use any combination per stream.
- **Processing:** passthrough is the default (bit-exact, near-zero CPU). Optional transcode to H.264/AAC with resize and deinterlace.
- **ReStreamer:** pull HLS/DASH (highest-quality variant), SRT or multicast, and push it out as multicast or SRT.
- **Analysis:** a 0–100 quality score per stream. Covers TR 101 290-style transport checks, delivery timing and loss, frozen/black/silent content, EBU R128 loudness and SMPTE 2022-2 compliance. Toggle it on or off without interrupting the stream.
- **Operations:** live CPU, memory, disk and network tiles with pop-up detail, NTP primary/backup (chrony), SSH/SCP backup and restore with optional AES-256 encryption, and HTTPS.
- **API:** OpenAPI 3.1 with Swagger UI built into the site, so it works offline.
- **Themes:** light and dark.

## Screenshots

| | |
|---|---|
| ![Streamer, light theme](docs/screenshots/streamer-light.png) **Streamer, light theme** | ![CPU and memory pop-up](docs/screenshots/cpu-popup-dark.png) **Click any telemetry tile for detail** |
| ![New stream editor](docs/screenshots/new-stream-dark.png) **Stream editor: source, schedule, processing, outputs** | ![ReStreamer](docs/screenshots/restreamer-dark.png) **ReStreamer: HLS/DASH/SRT/multicast in, multicast/SRT out** |
| ![Media library](docs/screenshots/media-dark.png) **Media library with upload and file inspection** | ![Schedule](docs/screenshots/schedule-dark.png) **Upcoming starts, stops and file replacements** |
| ![Settings](docs/screenshots/settings-dark.png) **NTP and SSH backup/restore** | ![API](docs/screenshots/api-dark.png) **Built-in API docs (Swagger UI)** |

<details>
<summary><b>Stream details and analysis</b> (click to expand)</summary>

![Stream details with analysis](docs/screenshots/stream-details-dark.png)

This shows file and track info, the live ffmpeg log, the analysis score with deductions, 15-minute history, TS metrics, the per-PID table and events. Here the SMPTE 2022-2 check flags rate variation; this demo ran on a 2-core VM at near-full CPU.
</details>

---

## Setup

### Requirements

| | |
|---|---|
| Host | Linux, x86-64 or ARM64. Host networking is required, so Docker Desktop on macOS/Windows can't send multicast to the LAN |
| Docker | Docker Engine 24+ with the Compose plugin (`docker compose`). Portainer stacks also work (see below) |
| Network | A NIC on the network that should receive multicast. For multicast across routers, IGMP/PIM must be configured there |
| Build | Internet access at build time (this GitHub repo, Debian packages, PyPI, FFmpeg 9.0 static build). Not needed at run time. A GitHub token while the repo is private (step 1) |
| CPU | Passthrough uses very little CPU. Transcoding is about 1 core per HD stream, and analysis 5–10 % of a core per analyzed stream |

### 1. Get the compose file and a GitHub token

`docker-compose.yaml` builds the image **straight from this GitHub repository**, so the compose file is all you need on the host. You don't need a clone or a local `Dockerfile`.

```bash
mkdir -p ~/streamcaster && cd ~/streamcaster
# download docker-compose.yaml from the repo (GitHub → docker-compose.yaml → Download raw file) into this folder
```

The repository is private, so the builder needs a **GitHub token** to fetch it:

1. GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. Repository access: **Only select repositories → streamcaster**. Permissions: **Contents: Read-only**.
3. Save it next to the compose file. It's used only to fetch the code and isn't stored in the image:

```bash
echo 'GITHUB_TOKEN=github_pat_xxxxxxxx' > .env
chmod 600 .env
```

The compose file builds `#main` (the latest release). To pin a release, change the end of `context:` to a tag such as `#v1.6.0`. If the repository is ever made public, delete the `secrets:` lines and no token is needed.

**Prefer building from a local clone?** `git clone` the repo, then replace the `build:` block in `docker-compose.yaml` with `build: .`. Run the commands below from the repo folder.

### 2. Point it at your media

Edit the **left side** of the media volume in `docker-compose.yaml`:

```yaml
    volumes:
      - /srv/media:/media          # ← host folder with your .ts / .mpg / ... files
      - ./data/db:/data/db         # settings database (keep this)
      - ./certs:/certs             # HTTPS certificate
```

The host folder must exist. StreamCaster runs as user/group **1000:1000** (`PUID`/`PGID` in the compose file), so give that user write access if you want uploads, new folders and deletes from the UI:

```bash
sudo chown -R 1000:1000 /srv/media        # or set PUID/PGID to the folder's current owner
```

Read-only works too: browsing and playout only need read access. `./data/db` and `./certs` are fixed up automatically on start.

### 3. Review the settings (optional)

All settings are environment variables in `docker-compose.yaml`. The common ones:

| Setting | Default | What it does |
|---|---|---|
| `HTTP_PORT` / `HTTPS_PORT` | `8080` / `8443` | Web UI, API and HLS/DASH ports |
| `HTTPS_ENABLED` | `true` | Serve HTTPS too (self-signed cert generated if none is provided) |
| `AUTH_USER` / `AUTH_PASS` | empty | Your login for the UI and API. Empty = a random password is generated on first start (see step 5). `/live/*` stays public for players |
| `PUID` / `PGID` | `1000` / `1000` | User/group the app runs as. Match your media folder's owner |
| `MAX_STREAMS` / `MAX_MBPS` | `20` / `500` | Limits for playouts + restreams combined |
| `TZ` | `America/Phoenix` | Container time zone (logs). The UI shows schedule times in the browser's own time zone |

The full list is in [Configuration](#configuration-docker-composeyaml).

### 4. Build and start

```bash
docker compose up -d --build
docker compose logs -f streamcaster      # Ctrl-C to stop following
```

The first build takes a few minutes: it fetches the code from GitHub, then downloads FFmpeg 9.0 and verifies its checksum. When the log shows `Uvicorn running on http://0.0.0.0:8080`, it's up.

Check health from the host:

```bash
curl http://localhost:8080/healthz       # → {"ok":true}
```

### 5. Open the UI and log in

- `http://<host-ip>:8080`
- `https://<host-ip>:8443` (a self-signed certificate triggers a one-time browser warning)

If you didn't set `AUTH_USER`/`AUTH_PASS`, the user is `admin` and the password was generated on first start:

```bash
docker compose logs streamcaster | grep -A1 "generated a login"
sudo cat ./data/db/credentials.json       # it's also kept here
```

To choose your own, set `AUTH_USER` and `AUTH_PASS` in `docker-compose.yaml` and run `docker compose up -d`.

### 6. First stream

1. **Media library:** browse to a file and click it to check codecs and bitrate, or drag files in to upload.
2. **Streamer → + New stream:** pick the file, then choose loops (tick *Infinite* for 24/7) and an optional start/stop time.
3. Enable **Multicast**: choose UDP or RTP, a group such as `239.1.1.1`, port `5000`, and the egress interface. Add SRT, HLS or DASH if you want them.
4. Click **Create & start**. The card turns green and shows its outputs as copyable chips.
5. Test from another machine on the same network: `ffplay udp://@239.1.1.1:5000` (or `rtp://@…`), or open the same URL in VLC.

### Firewall

Host networking means nothing is port-mapped. Open these ports on the host firewall:

- TCP `8080` and `8443` (UI, API, HLS/DASH)
- UDP for each SRT **listener** port you configure (e.g. 9000–9100)
- Multicast egress on the chosen interface (and IGMP if the host filters it)

StreamCaster also uses loopback UDP ports 44000–49999 internally. They never leave the host.

### Deploying with Portainer

Use **Stacks → Add stack → Web editor** and paste `docker-compose.yaml`. The compose file builds from GitHub itself, so Portainer doesn't need the code. Then:

1. Under **Environment variables**, add `GITHUB_TOKEN` with your token (step 1).
2. Change the volume paths to absolute host paths (below).
3. Click **Deploy the stack**.

To update later, open the stack and click **Update the stack** (tick **Re-pull image and redeploy** if shown). It rebuilds from the latest `main`.

Absolute host paths are safest in Portainer:

```yaml
    volumes:
      - /DATA/docker-containers/streamcaster-storage/media:/media
      - /DATA/docker-containers/streamcaster/data/db:/data/db
      - /DATA/docker-containers/streamcaster/certs:/certs
```

### Updating

```bash
cd ~/streamcaster                        # the folder with docker-compose.yaml and .env
docker compose up -d --build             # fetches the latest commit from GitHub and rebuilds what changed
```

To also pick up the newest FFmpeg 9.0.x and Debian security fixes, force a full rebuild: `docker compose build --no-cache && docker compose up -d`.

Settings and streams live in `./data/db`, and streams that were on air resume automatically. Before a major update, use **Settings → Download config backup** to keep a copy.

**Upgrading from 1.5.0 (before the security update):** the container now runs as user 1000 and requires a login, and the compose file builds from GitHub. Replace your compose file with the new one (keep your volume paths and settings) and add the `.env` token from step 1. Check the new `PUID`/`PGID`, `AUTH_*`, `cap_drop`/`cap_add` and `security_opt` entries in `docker-compose.yaml` (merge them into your copy if you changed it), then run `sudo chown -R 1000:1000 <media folder>` if you upload from the UI. Get the generated password as in step 5.

### Troubleshooting

| Symptom | Fix |
|---|---|
| `open Dockerfile: no such file or directory` | Your compose file still says `build: .`. Use the current `docker-compose.yaml`, which builds from GitHub, or run it from a clone of the repo |
| `could not read Username for 'https://github.com'` during build | The GitHub token is missing or can't read the repo. Check `GITHUB_TOKEN` in `.env` (or the Portainer stack variables) and the token's repository access |
| Port already in use on start | Something else on the host uses 8080/8443. Change `HTTP_PORT` / `HTTPS_PORT` |
| Multicast plays on the host but not elsewhere | Select the right egress interface in the stream, and check switch IGMP snooping/querier and router PIM |
| Choppy multicast in VLC over Wi-Fi | Wi-Fi sends multicast at a low basic rate. Test from a wired PC. Keep **CBR** on (the default) |
| HLS/DASH won't play in a browser | Browsers need H.264/HEVC + AAC. Switch the stream to **Transcode** |
| Stream shows **BLOCKED** | It would exceed `MAX_STREAMS` / `MAX_MBPS`. It starts by itself once capacity frees up, or you can raise the limits |
| NTP stays in Monitor mode | `SYS_TIME` is missing from `cap_add` in the compose file |
| Browser keeps asking for a login | Use `admin` and the generated password (step 5), or the `AUTH_USER`/`AUTH_PASS` you set |
| Uploads/deletes fail with "Permission denied" | The media folder isn't writable by `PUID`: `sudo chown -R 1000:1000 <media folder>` (the log warns about this at start) |
| "cross-site request refused" (403) | Something called the API from another web page. Add that page's origin to `ALLOWED_ORIGINS` if it's yours |
| "unknown host name" (421) | `ALLOWED_HOSTS` is set and doesn't include the name you used. Add it |
| Container won't start after setting `HTTPS_PORT: 443` | Add `NET_BIND_SERVICE` to `cap_add` |

---

## How it works

```
                         one ffmpeg per playout (tee muxer)
 /media/file.ts ──► -re -stream_loop N ─┬─► multicast UDP (CBR, paced)  or  loopback ──► rtpwrap.py ──► RTP 2022-2
                                        ├─► HLS   → tmpfs → http://host:8080/live/hls/<id>/index.m3u8
                                        ├─► DASH  → tmpfs → http://host:8080/live/dash/<id>/manifest.mpd
                                        ├─► loopback ──► srt-live-transmit ──► srt://host:port
                                        └─► loopback tap ──► analyzer (only when Analyze is on)
```

* **FFmpeg** does all the media work. It is the most mature option that covers all four protocols, plus scheduling-friendly looping (`-stream_loop`), in one binary.
* **Passthrough (copy) by default.** Files are re-muxed, not re-encoded, so 20 streams use very little CPU and the output is bit-exact. This is the right mode for TS → multicast/SRT.
* **Transcode mode (per stream)** encodes once to H.264/AAC and fans out to every output through ffmpeg's `tee` muxer. Use it for MPEG-2 `.mpg` sources you want playable in browsers via HLS/DASH, or to normalise resolution/bitrate.
* **SRT runs in a separate process** (`srt-live-transmit`). An SRT listener waits until a client connects and drops when the client leaves. Keeping SRT separate means clients coming and going never interrupt the multicast, HLS or DASH outputs.
* **HLS/DASH segments live on a tmpfs** (RAM) and are served by the same web server. CORS is open, so any player can pull them.
* **FastAPI + asyncio** supervises the processes, runs a 1-second scheduler, and pushes telemetry to the UI over a WebSocket. State is kept in SQLite, so streams that were on air resume after a container restart.

## Features (reference)

| Requirement | Where |
|---|---|
| Load files from a host location | Host folder bind-mounted at `/media` (set in `docker-compose.yaml`); Media library tab browses it, uploads (drag-and-drop, streamed so multi-GB files are fine), creates folders, deletes |
| Multicast / SRT / HLS / DASH | Per-stream toggles in the editor; any combination |
| Limit 20 streams / 500 Mbps | `MAX_STREAMS`, `MAX_MBPS`; enforced on start, on edit and for scheduled starts (a scheduled start waits as **blocked** until capacity frees up) |
| Start / stop time | Stream editor → Schedule. A future start "arms" the stream |
| Loops incl. infinite | Loops field / Infinite checkbox (`N` = play the file N times) |
| Scheduled file replacement | **Replace file** → Immediately or at date/time, optionally changing the loop count. Outputs (group, port, URLs) stay the same |
| CPU / memory / disk / network | Top telemetry strip on every page. Click the CPU, Memory, Disk or Network tile for a live pop-up: per-core CPU and load, memory and swap, disk I/O and volume usage, per-interface rates and drops |
| Stream details | Per stream: codecs, resolution, fps, PIDs, bitrate, position, loop n/N, speed, CPU/RSS, SRT peer state, restarts, live ffmpeg log, HLS preview |

## ReStreamer

The **ReStreamer** page takes a live input and pushes it out somewhere else, supervised and auto-reconnecting:

| Input | Output | Engine |
|---|---|---|
| HLS or DASH URL | multicast/UDP or SRT | ffmpeg pulls the **highest-quality variant** (highest bitrate, then resolution, re-checked on every reconnect), remuxes to MPEG-TS (20 ms PCR, paced UDP). SRT output runs through `srt-live-transmit` so receivers can come and go without re-pulling the source |
| SRT (listener or caller) | multicast/UDP or SRT | `srt-live-transmit`, byte-for-byte: PIDs, PCR, SCTE-35 untouched, with SRT RTT/loss/retransmit stats |
| Multicast/UDP | SRT or multicast/UDP | same |

* **Check variants** in the editor shows every variant in the manifest and which one will be pulled.
* HLS/DASH are played out at real-time speed. Live HLS arrives a segment at a time, and forwarding each one as a burst leaves half-second holes in the multicast.
* Restreams count toward the same `MAX_STREAMS` / `MAX_MBPS` limits as playouts. For SRT/UDP inputs the bitrate can't be read up front, so the **Budget Mbps** field is what counts against the limit.

## Stream analysis

Click **Analyze** on any playout or restream to toggle analysis on or off. The stream itself is never restarted: every playout and HLS/DASH restream sends a free loopback copy of its output, and SRT/UDP restreams are analyzed by joining their multicast leg. SRT → SRT has no leg to listen to, so it can't be analyzed. The toggle is remembered across restarts.

Each analyzed stream gets a 0–100 score over a rolling 60 s, from three areas:

* **Transport (TS integrity),** modelled on ETSI TR 101 290 priority 1/2: sync loss, continuity-counter errors, transport-error flag, PAT/PMT every ≤ 500 ms, PCR interval ≤ 40 ms, PCR discontinuities, PIDs disappearing.
* **Delivery:** packet arrival gaps, signal loss, playout keeping real time, plus SRT loss %, retransmits and dropped packets.
* **Content:** decodes the first video and audio track for frozen and black video, silence, decode errors, and EBU R128 loudness against -23 LUFS with true peak.

The panel shows the score, the sub-scores with the exact deductions, a 15-minute history, per-PID bitrates and CC errors, loudness (momentary / short-term / integrated), SRT link stats, and a timestamped event log.

**Cost:** about 5–10 % of a core per stream for the transport checks, plus a decode of the first video track (scaled to 320 px before analysis). Turn it on for the streams you care about rather than all 20.

## Time sync (NTP)

**Settings → Time synchronisation.** Enter a primary and a backup server (`host` or `host:port`).

* Both are polled by chrony inside the container. The primary is used while it answers. If it stops, the backup takes over after ~8 missed polls (2–3 minutes; the clock coasts on its trained frequency meanwhile), and the primary is reselected as soon as it's back.
* **Sync** sets the clock. The container shares the host kernel, so this sets the **host** clock, which needs `cap_add: [SYS_TIME]` (already in `docker-compose.yaml`).
* **Monitor only** measures offset and reachability and raises alarms, but leaves the clock alone. Use it when the host already runs its own NTP client, so two daemons don't fight. Without `SYS_TIME`, Sync falls back to Monitor automatically and says so.
* chrony runs client-only (no UDP 123/323 listeners), so it can't clash with anything on the host network.
* Alarms: not synchronised, offset above your threshold, primary unreachable (running on backup).

## Backup & restore

**Settings → Backup & restore.**

1. Enter host, port, user and remote folder, choose **Authentication** (SSH key or password), then **Save**.
2. **Key (recommended):** copy the shown public key into `~/.ssh/authorized_keys` of that user on the backup server. **Password:** enter the SSH password. The server must allow `PasswordAuthentication`. The password is handed to `ssh` through its askpass hook (never on a command line), is stored in the config database so scheduled backups can run, and is never shown again. Turn on encryption so backup files don't carry it in the clear.
3. **Check host key**, compare the fingerprint with the server (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`), then **Trust**. Transfers use strict host-key checking from then on.
4. **Test connection**, then **Back up now**, or set a schedule (daily at a time, or every N hours) and how many backups to keep.

**What's in a backup:** all configuration (playouts, restreams, replacement schedules, analysis toggles, NTP and backup settings), this server's backup SSH key and trusted host keys, and optionally the TLS certificate and the media files.

* Archives are streamed straight over SSH (the transport `scp` uses), so a large media library needs no local staging space.
* Each upload goes to a temp name, is renamed when complete, and its size is verified on the server.
* **Encrypt at rest** adds AES-256 (`openssl enc -aes-256-cbc -pbkdf2`). Keep the passphrase somewhere safe; without it the backup can't be restored.
* The passphrase is stored in the config database so scheduled backups can run.

**Restore** from the list of backups on the server, or upload a file (**Restore from file…**, e.g. a **Download config backup** file). Choose configuration, certificate and/or media.

* Running streams stop for a moment and come back exactly as they were in the backup.
* A copy of the current configuration is kept in `data/db/pre-restore-*.db` (last 3) as an undo point.
* Media restore overwrites files with the same name and keeps everything else.
* A restored certificate takes effect after a container restart.
* **Disaster recovery on a new box:** deploy, then use **Restore from file** with a backup copied from the backup server. That also restores the backup key, so scheduled backups continue without re-authorising.

## Multicast: UDP or RTP (SMPTE ST 2022-2), CBR

Every multicast output, on playouts and on the ReStreamer (input and output), can be **UDP** (MPEG-TS straight in UDP) or **RTP** (RTP/MPEG-TS per SMPTE ST 2022-2). Receivers open `udp://@group:port` or `rtp://@group:port`.

**Constant bit rate is the default** for playout multicast and for HLS/DASH restreams. The TS is padded with null packets to a fixed mux rate and sent at an even pace. That is what IRDs, switches and Wi-Fi bridges handle best, and it's what fixes choppy playback. Measured on a 25 Mbps high-motion sports file:

| | rate second-to-second | worst packet gap | PCR interval |
|---|---|---|---|
| VBR (old default) | 23.6 – 29.1 Mbps | 114 ms | 40 ms |
| CBR (new default) | 30.0 – 30.5 Mbps | 11–24 ms | 20 ms |

The mux rate is set automatically from the file's **measured peak** (highest 1-second rate in the first 2 minutes) + 8 % + 0.3 Mbps. You can override it, or untick CBR for VBR (bursts capped at 1.5× the peak).

**RTP mode follows SMPTE ST 2022-2** (with RFC 3550 / RFC 2250):
* V=2, P=0, X=0, CC=0, **M=0**, **payload type 33** (MP2T), sequence +1 per datagram, constant SSRC, 90 kHz sending-time timestamp, no RTCP, no FEC
* **1, 4 or 7** whole 188-byte TS packets per datagram (default 7 = 1356-byte IP packets)
* **IP Don't-Fragment set**; nothing exceeds a 1500-byte MTU. This is also why the TS payload is 1316 bytes and not 1500: a 1500-byte payload would fragment, which 2022-2 forbids.
* **Constant bit rate** TS (forced on in RTP mode for playouts and HLS/DASH restreams)
* Configurable destination address/port, TTL (default 64) and **DSCP** (e.g. 34 = AF41, 46 = EF)
* IGMP is handled by the host kernel (v3 by default, compatible with IGMPv2 queriers)

All RTP output goes through one small sender (`app/rtpwrap.py`) that enforces these rules, including re-aligning odd-sized input on TS packet boundaries.

* **SRT/multicast restreams** relay the TS without re-muxing, so their output is CBR only if the source is.
* **RTP → RTP** is relayed untouched, headers included, so compliance follows the source.
* **RTP input** has its headers stripped and sequence gaps counted.

**Analysis** checks every RTP stream against 2022-2 and reports "compliant" or the specific problems: header bits, payload type, packets per datagram, and CBR (rate variation over 3-second windows must be under 2 %). Lost RTP packets are counted from sequence gaps and scored under Delivery. Playouts and restreams are analyzed on their real multicast output (exactly what receivers get), falling back to an internal copy when there's no multicast output.

## Bandwidth accounting

Budget per stream = source bitrate (or transcode bitrate, or the CBR mux rate if higher) × number of enabled outputs. HLS and DASH are counted as one output each (one viewer). This is deliberately conservative. Actual NIC throughput is shown separately in the Network tile.

## Configuration (`docker-compose.yaml`)

All settings live in the compose file: `environment:` for app settings, `volumes:` for host paths, `tmpfs:` for segment RAM.

| Setting | Default | |
|---|---|---|
| `volumes: /srv/media:/media` | `/srv/media` | Host folder with media (change the left side) |
| `volumes: ./data/db:/data/db` | `./data/db` | Host folder for the SQLite DB |
| `HTTP_ENABLED` / `HTTP_PORT` | `true` / `8080` | Plain HTTP listener (UI, API, HLS, DASH) |
| `HTTPS_ENABLED` / `HTTPS_PORT` | `true` / `8443` | HTTPS listener (same content) |
| `TLS_CERT` / `TLS_KEY` | `/certs/cert.pem` / `/certs/key.pem` | Certificate files, from the `./certs` volume |
| `HTTP_REDIRECT` | `false` | Redirect UI/API visits on HTTP to HTTPS (`/live` and `/healthz` are never redirected) |
| `MAX_STREAMS` / `MAX_MBPS` | `20` / `500` | Limits |
| `AUTH_USER` / `AUTH_PASS` | empty | Login for UI and API (HTTP Basic; `/live/*` stays public). Empty = generated `admin` password, kept in `data/db/credentials.json` |
| `AUTH_DISABLED` | `false` | `true` turns the login off (not recommended) |
| `ALLOWED_HOSTS` | empty | Host names the UI may be reached by, comma-separated (blocks DNS rebinding). Empty = any; localhost is always allowed |
| `ALLOWED_ORIGINS` | empty | Other web origins allowed to call the API from a browser |
| `PUID` / `PGID` | `1000` / `1000` | User/group the app runs as (`0` = root, not recommended) |
| `RTP_PORT_BASE` … | `44000` – `49000` | Internal loopback port blocks: playout RTP sender, playout SRT relay, playout analysis tap, restream relay, restream tap, restream RTP input. Only change these if something else on the host uses 44000–49999 |
| `tmpfs: /data/out:size=2g` | `2g` | RAM for HLS/DASH segments |
| `TZ` | `America/Phoenix` | Container time zone (logs) |

## Security

Built-in protections (security review, October 2026):

* **Login on by default.** Without `AUTH_USER`/`AUTH_PASS` a random `admin` password is generated (see Setup step 5). Only `/live/*` (HLS/DASH for players) and `/healthz` are public. Set `AUTH_DISABLED=true` to turn it off on a fully trusted network.
* **Live telemetry socket** (`/ws`) needs a short-lived token that the UI fetches over the authenticated API, and only accepts the app's own pages.
* **Cross-site protection.** The API only allows browser calls from its own origin (plus `ALLOWED_ORIGINS`): cross-site requests that change anything get 403, and no other website can read API responses. Scripts and curl send no `Origin` and are unaffected. CORS is open only for `/live/*`.
* **Browser headers:** a Content-Security-Policy that allows only the app's own scripts (Swagger UI and the hls.js preview player are served locally), `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: same-origin`.
* **Optional `ALLOWED_HOSTS`** blocks DNS-rebinding attacks.
* **Least privilege.** The container starts as root only to fix ownership of `./data/db` and `./certs`, then runs as `PUID`/`PGID`. FFmpeg, ffprobe, the analyzer, ssh and srt-live-transmit have no capabilities. `SYS_TIME` goes to chronyd alone (NTP Sync mode). The compose file drops all other capabilities and sets `no-new-privileges`.
* **Secrets.** SRT passphrases are never returned by the API or shown in logs (they read `********`; sending `********` back keeps the stored value). Backup password and passphrase are write-only. `./data/db` (database, backup SSH key, generated login) is owner-only (0700/0600).
* **Input validation.** NTP servers must be a host name or IP (optionally `:port`), so nothing else can reach chrony's config, and a bad saved value no longer stops the app from starting. SSH user/host values are checked and passed after `--`. Host-key lines must be a single `host type key` line. Restores only put back the backup key pair and `known_hosts` into the SSH folder.

**Behind a reverse proxy** (nginx, Traefik, Caddy): pass the original host name, e.g. nginx `proxy_set_header Host $host;` (or `X-Forwarded-Host`), and allow WebSocket upgrades for `/ws`. Otherwise the cross-site check can't recognise the UI's own origin and changes are refused with 403. Alternatively list the public origin in `ALLOWED_ORIGINS`. The WebSocket token appears in proxy access logs as `/ws?token=…`; it expires after 60 seconds.

Plain HTTP stays available for players and IRDs; use HTTPS (and `HTTP_REDIRECT`) for the UI where you can.

## HTTPS

* With `HTTPS_ENABLED: "true"`, the UI, API, WebSocket telemetry and HLS/DASH are all served on `https://<host>:8443`.
* **Your own certificate:** put `cert.pem` (full chain) and `key.pem` in `./certs` next to the compose file and restart.
* **No certificate:** a self-signed one (10 years, covering the hostname and all host IPs) is generated into `./certs` on first start and reused after. Browsers show a warning once; accept it, or replace the files with a real cert.
* HTTP stays on by default because many hardware players and IRDs can't do HTTPS or reject self-signed certs. Set `HTTP_REDIRECT: "true"` to push people using the UI to HTTPS while players keep using `http://.../live/...`, or `HTTP_ENABLED: "false"` to turn plain HTTP off entirely.
* Limits and other settings are read at container start: after editing the compose file, run `docker compose up -d`. Streams that were on air resume automatically.

## Operational notes

* **Multicast routing:** pick the egress interface per stream in the editor. If you leave it on "Default route", the host needs a route for `224.0.0.0/4`. TTL defaults to 64.
* **Firewall:** open the web ports (TCP 8080/8443) and each SRT listener port (UDP) on the host, for playouts and restreams.
* **SRT test:** `ffplay "srt://HOST:9000?mode=caller&latency=200000"` (latency is in microseconds in ffmpeg URLs). VLC: `srt://HOST:9000`.
* **Multicast test:** `ffplay udp://@239.1.1.1:5000` (or `rtp://@…` for RTP), or the same URL in VLC. If VLC is choppy on a Wi-Fi PC, test from a wired one: most Wi-Fi sends multicast at a low basic rate, so a 20–30 Mbps multicast can't fit no matter how smooth the source is.
* **Browser playback:** HLS/DASH in browsers needs H.264/HEVC video + AAC audio. The editor warns when a copy-mode source won't play (e.g. MPEG-2) and suggests Transcode.
* **Replacement continuity:** HLS appends with a discontinuity tag, so players carry on. DASH regenerates its manifest; most players recover, some need a reload.
* **Interlaced sources** (1080i sports) are passed through interlaced. Broadcast receivers deinterlace them; for browsers or players that don't, use Transcode + Deinterlace.

## Software versions

* **FFmpeg 9.0.x**: the static GPL build from BtbN (linked from ffmpeg.org), checksum-verified at build time. Includes libsrt, libx264, AAC and every muxer and filter the app uses. Change `FFMPEG_BRANCH` in the Dockerfile to pick another release branch, or `FFMPEG_TAG` to pin a dated build.
* **Base image:** `python:3.13-slim-trixie` (Debian 13), with current chrony, OpenSSH, OpenSSL and SRT tools from Debian.
* **Python:** FastAPI 0.142, Uvicorn 0.54, psutil 7.2 (pinned in `requirements.txt`).

To update later, rebuild with `docker build --no-cache -t streamcaster:latest .`. That picks up the newest FFmpeg 9.0.x point release and Debian security updates.

## Themes

The **Light / Dark** button in the header switches the theme. The choice is remembered per browser; the default follows the operating system's setting.

## API (Swagger)

Open the **API** page in the site (`http://HOST:8080/#api`; `/docs` redirects there). It follows the light/dark theme. Every UI function is available, grouped into Streams, Schedule, Media, ReStreamer, Analysis, System, NTP and Backup, with typed request schemas, field descriptions and examples. Click **Authorize** for the server login, then **Try it out**. Swagger UI is served from the app itself, so it works on networks without internet access. The schema is at `/openapi.json` for code generators.

Scheduling a stream from a script:

```bash
curl -u USER:PASS -X POST http://HOST:8080/api/streams -H 'content-type: application/json' -d '{
  "name": "Morning loop", "file": "promos/am.ts", "loops": 0,
  "start_at": "2026-10-07T06:00:00-07:00", "stop_at": "2026-10-07T12:00:00-07:00",
  "multicast": {"enabled": true, "protocol": "rtp", "address": "239.1.1.10", "port": 5004}}'
curl -u USER:PASS -X POST http://HOST:8080/api/streams/1/start        # arms it (future start_at)
curl -u USER:PASS -X POST http://HOST:8080/api/streams/1/replace \
     -H 'content-type: application/json' -d '{"file":"promos/pm.ts","at":"2026-10-07T09:00:00-07:00"}'
```

## About page

Shows the app version, this server (OS, kernel, CPU, memory, uptime, container), the standards it implements, and every software component with the version actually running and its license.

## Layout

```
Dockerfile, docker-compose.yaml, requirements.txt
app/
  run.py       entry point: HTTP + HTTPS listeners, self-signed cert generation
  privdrop.py  start as root, fix folder ownership, drop to PUID/PGID with minimal capabilities
  security.py  login, WebSocket tokens, origin/host checks, secret masking, validation, CSP
  restreamer.py  ReStreamer engines (ffmpeg variant pull, srt-live-transmit)
  analysis.py  analysis supervisor + scoring
  ntp.py       chrony supervisor (primary/backup, sync or monitor)
  backup.py    SSH backup/restore, encryption, schedule, retention
  rtpwrap.py   SMPTE 2022-2 RTP sender / receiver (standalone)
  analyzer.py  per-stream analyzer process (TS checks + decode checks)
  srt.py       srt-live-transmit helpers
  main.py      HTTP API, WebSocket telemetry, HLS/DASH serving, uploads
  manager.py   ffmpeg supervisor + scheduler (start/stop windows, loops, replacements, limits)
  models.py    validated stream configuration
  metrics.py   host CPU/mem/disk/net sampling (psutil)
  probe.py     ffprobe media inspection
  db.py        SQLite persistence
  static/      single-page UI (vanilla JS, no build step)
docs/
  screenshots/ images used in this README
```
