"""Security helpers: login, WebSocket tokens, origin/host checks, secret masking, input validation,
browser security headers."""
import base64
import copy
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from . import settings

log = logging.getLogger("streamcaster.security")

# ---------------------------------------------------------------- login
CREDS_FILE = lambda: settings.DB_PATH.parent / "credentials.json"   # noqa: E731


class Credentials:
    def __init__(self) -> None:
        self.user = ""
        self.password = ""
        self.source = "disabled"      # env | generated | disabled

    @property
    def enabled(self) -> bool:
        return bool(self.user)

    def load(self) -> None:
        """Pick the login: AUTH_USER/AUTH_PASS > generated (and kept) > none (AUTH_DISABLED=true)."""
        if settings.AUTH_USER and settings.AUTH_PASS:
            self.user, self.password, self.source = settings.AUTH_USER, settings.AUTH_PASS, "env"
            return
        if settings.AUTH_USER and not settings.AUTH_PASS:
            log.warning("AUTH_USER is set but AUTH_PASS is empty — ignoring it")
        if settings.AUTH_DISABLED:
            self.user = self.password = ""
            self.source = "disabled"
            log.warning("LOGIN DISABLED (AUTH_DISABLED=true): anyone who can reach this server can control it")
            return
        f = CREDS_FILE()
        data = None
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            pass
        if not (isinstance(data, dict) and data.get("user") and data.get("password")):
            data = {"user": "admin", "password": secrets.token_urlsafe(18)}
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(data, indent=2) + "\n")
            f.chmod(0o600)
            log.warning("=" * 72)
            log.warning("No AUTH_USER/AUTH_PASS set: generated a login for the web UI and API")
            log.warning("    user: %s    password: %s", data["user"], data["password"])
            log.warning("Saved in %s. Set AUTH_USER/AUTH_PASS in docker-compose.yaml to choose your own.", f)
            log.warning("=" * 72)
        else:
            log.info("Login: user '%s', generated password stored in %s", data["user"], f)
        self.user, self.password, self.source = data["user"], data["password"], "generated"

    def check_header(self, hdr: str) -> bool:
        if not self.enabled:
            return True
        if not hdr.lower().startswith("basic "):
            return False
        try:
            u, _, p = base64.b64decode(hdr[6:], validate=True).decode().partition(":")
        except Exception:  # noqa: BLE001
            return False
        # compare bytes (str compare_digest rejects non-ASCII)
        return (hmac.compare_digest(u.encode(), self.user.encode())
                & hmac.compare_digest(p.encode(), self.password.encode()))


creds = Credentials()

# ---------------------------------------------------------------- WebSocket tokens
# Browsers can't put an Authorization header on a WebSocket, so the UI fetches a short-lived token
# over the (authenticated) API and passes it in the URL. The key changes on every restart.
_WS_KEY = secrets.token_bytes(32)
WS_TOKEN_TTL = 60


def ws_token() -> str:
    exp = str(int(time.time()) + WS_TOKEN_TTL)
    sig = hmac.new(_WS_KEY, exp.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def ws_token_ok(tok: str) -> bool:
    exp, _, sig = (tok or "").partition(".")
    if not exp.isdigit() or int(exp) < time.time():
        return False
    good = hmac.new(_WS_KEY, exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.encode("utf-8", "replace"), good.encode())


# ---------------------------------------------------------------- origin / host checks
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _hostname(host_header: str) -> str:
    """'Host' header value -> lower-case host name without port (IPv6 brackets removed)."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        return h[1:h.find("]")] if "]" in h else h
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def host_allowed(host_header: str) -> bool:
    if not settings.ALLOWED_HOSTS:
        return True
    name = _hostname(host_header)
    return name in LOCAL_HOSTS or name in settings.ALLOWED_HOSTS


def _split_hostport(netloc: str) -> tuple[str, Optional[int]]:
    n = (netloc or "").strip().lower()
    if n.startswith("["):
        host, _, rest = n[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif n.count(":") == 1:
        host, port = n.split(":")
    else:
        host, port = n, ""
    return host, (int(port) if port.isdigit() else None)


def origin_allowed(origin: Optional[str], *hosts: str) -> bool:
    """Origin names the server the browser is talking to (Host header, or X-Forwarded-Host from a
    reverse proxy), or is listed in ALLOWED_ORIGINS. Host names must match; ports too when both
    sides state one (browsers omit default ports, proxies often drop the port from Host).
    A missing Origin is allowed here (non-browser clients); callers add Sec-Fetch-Site checks."""
    if origin is None:
        return True
    o = origin.strip().lower()
    if o in ("", "null"):
        return False
    if o.rstrip("/") in settings.ALLOWED_ORIGINS:
        return True
    try:
        u = urlsplit(o)
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.netloc:
        return False
    oh, op = _split_hostport(u.netloc)
    for h in hosts:
        for one in (h or "").split(","):          # X-Forwarded-Host may hold a list
            hh, hp = _split_hostport(one)
            if hh and hh == oh and (op is None or hp is None or op == hp):
                return True
    return False


def cross_site_request(headers) -> bool:
    """True for a browser request coming from another site (CSRF / cross-site WebSocket).
    (A browser can't add X-Forwarded-Host to a cross-site request without a CORS preflight,
    which this server never grants, so trusting it here is safe.)"""
    origin = headers.get("origin")
    if origin is not None:
        return not origin_allowed(origin, headers.get("host", ""), headers.get("x-forwarded-host", ""))
    # No Origin header: old browsers, or a non-browser client. Fetch metadata still tells browsers apart.
    return headers.get("sec-fetch-site", "") == "cross-site"


# ---------------------------------------------------------------- secret masking
MASK = "********"      # shorter than the 10-character SRT minimum, so it can never be a real passphrase


def srt_named(cfg: dict) -> dict[str, dict]:
    """SRT settings blocks by location: 'srt' (playout), 'input.srt' / 'output.srt' (restream)."""
    out = {}
    if isinstance(cfg.get("srt"), dict):
        out["srt"] = cfg["srt"]
    for side in ("input", "output"):
        s = cfg.get(side).get("srt") if isinstance(cfg.get(side), dict) else None
        if isinstance(s, dict):
            out[f"{side}.srt"] = s
    return out


def srt_blocks(cfg: dict) -> list[dict]:
    return list(srt_named(cfg).values())


def mask_config(cfg: dict) -> dict:
    """Copy of a playout/restream config with SRT passphrases replaced by MASK."""
    c = copy.deepcopy(cfg)
    for s in srt_blocks(c):
        if s.get("passphrase"):
            s["passphrase"] = MASK
    return c


def unmask_config(new: dict, old: Optional[dict]) -> dict:
    """Put stored passphrases back where the client sent MASK (i.e. 'unchanged')."""
    olds = srt_named(old or {})
    for key, s in srt_named(new).items():
        if s.get("passphrase") == MASK:
            s["passphrase"] = olds.get(key, {}).get("passphrase", "")
    return new


_REDACT = [
    (re.compile(r"(passphrase=)[^&\s'\"]+", re.I), r"\1***"),
    (re.compile(r"(\b[a-z][a-z0-9+.\-]*://)[^/\s:@'\"]+:[^/\s@'\"]+@", re.I), r"\1***:***@"),
]


def redact(line: str) -> str:
    """Hide SRT passphrases and URL credentials in log lines."""
    for rx, rep in _REDACT:
        line = rx.sub(rep, line)
    return line


# ---------------------------------------------------------------- input validation
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*\.?$")


_IP_CHARS = re.compile(r"^[0-9A-Fa-f:.]+$")


def valid_hostname(h: str) -> bool:
    """A DNS name or a plain IPv4/IPv6 address. No IPv6 zone IDs ('%eth0'), spaces, control
    characters or anything else that could break out of a config line or URL."""
    if not h or len(h) > 253:
        return False
    if _IP_CHARS.fullmatch(h):
        try:
            ipaddress.ip_address(h)
            return True
        except ValueError:
            pass
    return bool(_HOSTNAME.fullmatch(h))


def parse_ntp_server(spec: str) -> tuple[str, Optional[int]]:
    """'host', 'host:port', 'IPv6', '[IPv6]:port' -> (host, port). Raises ValueError."""
    s = (spec or "").strip()
    host, port = s, None
    if s.startswith("["):
        m = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\](?::(\d{1,5}))?", s)
        if not m:
            raise ValueError(f"invalid NTP server: {spec!r}")
        host, port = m.group(1), int(m.group(2)) if m.group(2) else None
        ipaddress.IPv6Address(host)
    elif s.count(":") == 1:
        host, p = s.split(":")
        if not p.isdigit():
            raise ValueError(f"invalid NTP server port: {spec!r}")
        port = int(p)
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"invalid NTP server port: {spec!r}")
    if not valid_hostname(host):
        raise ValueError(f"invalid NTP server: {spec!r} (use a host name or IP, optionally :port)")
    return host, port


_SSH_USER = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._\-]{0,63}$")


def valid_ssh_user(u: str) -> bool:
    return bool(_SSH_USER.fullmatch(u or ""))


def valid_ssh_host(h: str) -> bool:
    return valid_hostname(h)


# ---------------------------------------------------------------- browser security headers
def _inline_script_hashes() -> list[str]:
    """CSP hashes for the inline <script> blocks in index.html (the no-flash theme script)."""
    try:
        html = (Path(__file__).parent / "static" / "index.html").read_text()
    except OSError:
        return []
    out = []
    for body in re.findall(r"<script>(.*?)</script>", html, re.S):
        d = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
        out.append(f"'sha256-{d}'")
    return out


CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' " + " ".join(_inline_script_hashes()),
    "style-src 'self' 'unsafe-inline'",           # style="" attributes in the UI and Swagger UI
    "img-src 'self' data:",
    "media-src 'self' blob:",                     # HLS preview (MSE)
    "worker-src 'self' blob:",                    # hls.js worker
    "connect-src 'self'",                         # API + same-origin WebSocket
    "font-src 'self' data:",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])

SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
