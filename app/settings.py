"""Runtime settings, all overridable from environment variables (set in docker-compose.yaml)."""
import os
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", "/media")).resolve()
OUTPUT_ROOT = Path(os.environ.get("OUTPUT_ROOT", "/data/out")).resolve()
DB_PATH = Path(os.environ.get("DB_PATH", "/data/db/streamcaster.db"))

HTTP_HOST = os.environ.get("HTTP_HOST", "0.0.0.0")
HTTP_PORT = _env_int("HTTP_PORT", 8080)


def _env_bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# ---- HTTPS ----
HTTP_ENABLED = _env_bool("HTTP_ENABLED", True)
HTTPS_ENABLED = _env_bool("HTTPS_ENABLED", False)
HTTPS_PORT = _env_int("HTTPS_PORT", 8443)
TLS_CERT = Path(os.environ.get("TLS_CERT", "/certs/cert.pem"))
TLS_KEY = Path(os.environ.get("TLS_KEY", "/certs/key.pem"))
# Redirect the UI/API from HTTP to HTTPS (HLS/DASH under /live are never redirected).
HTTP_REDIRECT = _env_bool("HTTP_REDIRECT", False)

MAX_STREAMS = _env_int("MAX_STREAMS", 20)
MAX_MBPS = _env_int("MAX_MBPS", 500)

# Each SRT output gets a loopback UDP relay port: RELAY_PORT_BASE + stream id.
RELAY_PORT_BASE = _env_int("RELAY_PORT_BASE", 45000)
# Always-on loopback copy of each playout's TS, read by the analyzer when analysis is on.
TAP_PORT_BASE = _env_int("TAP_PORT_BASE", 46000)
# Playout RTP output: ffmpeg -> loopback raw TS -> SMPTE 2022-2 RTP sender: RTP_PORT_BASE + stream id.
RTP_PORT_BASE = _env_int("RTP_PORT_BASE", 44000)
RESTREAM_TAP_PORT_BASE = _env_int("RESTREAM_TAP_PORT_BASE", 48000)
# HLS/DASH -> SRT restreams relay through loopback UDP: RESTREAM_RELAY_PORT_BASE + restream id.
RESTREAM_RELAY_PORT_BASE = _env_int("RESTREAM_RELAY_PORT_BASE", 47000)
# RTP multicast input -> header stripped -> loopback port for srt-live-transmit: base + restream id.
RESTREAM_RTPIN_PORT_BASE = _env_int("RESTREAM_RTPIN_PORT_BASE", 49000)
SLT = os.environ.get("SLT_BIN", "srt-live-transmit")
CHRONYD = os.environ.get("CHRONYD_BIN", "chronyd")
CHRONYC = os.environ.get("CHRONYC_BIN", "chronyc")
SSH = os.environ.get("SSH_BIN", "ssh")
# Backup: SSH key + known_hosts live next to the database so they persist.
SSH_DIR = DB_PATH.parent / "ssh"

FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")

AUTH_USER = os.environ.get("AUTH_USER", "")
AUTH_PASS = os.environ.get("AUTH_PASS", "")

MEDIA_EXTENSIONS = {
    ".ts", ".m2ts", ".mts", ".m2t", ".trp", ".tp",
    ".mpg", ".mpeg", ".m2v", ".vob",
    ".mp4", ".m4v", ".mov", ".mkv", ".mxf", ".avi", ".flv", ".webm",
}

APP_DIR = Path(__file__).resolve().parent.parent   # cwd for `python -m app.analyzer`

HLS_ROOT = OUTPUT_ROOT / "hls"
DASH_ROOT = OUTPUT_ROOT / "dash"


def ensure_dirs() -> None:
    for p in (MEDIA_ROOT, HLS_ROOT, DASH_ROOT, DB_PATH.parent):
        p.mkdir(parents=True, exist_ok=True)
