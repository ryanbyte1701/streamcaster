"""HTTP API, WebSocket telemetry, static UI and HLS/DASH serving."""
import asyncio
import base64
import ipaddress
import re
import logging
import secrets
import shutil
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from . import db, metrics, security, settings
from .analysis import analysis
from .backup import BackupError, backup
from .manager import manager, media_path, port_for
from .models import (AnalysisToggle, BackupSettings, MkdirRequest, NtpSettings, ProbeRequest, ReplaceRequest,
                     RestoreRequest, RestreamConfig, StreamConfig, TrustRequest)
from .restreamer import restreamer
from .probe import probe
from .ntp import ntp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
STATIC = Path(__file__).parent / "static"
VERSION = "1.6.0"
sysmetrics: Optional[metrics.SystemMetrics] = None


async def _sampler():
    while True:
        mbps = (sum(r.measured_bps for r in manager.rt.values())
                + sum(r.measured_bps for r in restreamer.rt.values())) / 1e6
        sysmetrics.sample(mbps)
        await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global sysmetrics
    settings.ensure_dirs()
    security.creds.load()
    db.init()
    sysmetrics = metrics.SystemMetrics()
    _wire()
    await start_all()
    await backup.startup()
    task = asyncio.create_task(_sampler())
    yield
    task.cancel()
    await backup.shutdown()
    await stop_all()


async def start_all() -> None:
    await manager.startup()
    await restreamer.startup()
    await analysis.startup()
    await ntp.startup()


async def stop_all() -> None:
    """Stop every supervised process and forget runtime state (used by shutdown and restore)."""
    await analysis.shutdown()
    await restreamer.shutdown()
    await manager.shutdown()
    await ntp.shutdown()
    analysis.targets.clear()
    restreamer.rt.clear()
    manager.rt.clear()


def _wire() -> None:
    """Connect the playout manager, ReStreamer and analyzer (shared limits, taps, live stats)."""
    backup.stop_all, backup.start_all = stop_all, start_all
    manager.external_usage = restreamer.usage

    def rs_capacity(rid: int, need: int) -> Optional[str]:
        n1, b1 = manager.usage(external=False)
        n2, b2 = restreamer.usage(exclude=rid)
        n, bps = n1 + n2, b1 + b2
        if n + 1 > settings.MAX_STREAMS:
            return f"stream limit reached ({settings.MAX_STREAMS} running, playouts + restreams)"
        if bps + need > settings.MAX_MBPS * 1_000_000:
            return (f"bandwidth limit: {(bps + need) / 1e6:.1f} Mbps would exceed {settings.MAX_MBPS} Mbps "
                    f"(this restream needs {need / 1e6:.1f} Mbps)")
        return None
    restreamer.capacity = rs_capacity

    def stream_extras(sid: int) -> dict:
        try:
            spd = float((manager.runtime(sid).progress.get("speed") or "x").rstrip("x"))
        except ValueError:
            spd = None
        return {"speed": spd, "srt": manager.runtime(sid).srt_stats}
    def stream_tap(sid: int) -> Optional[dict]:
        s = db.get_stream(sid)
        if not s:
            return None
        m = StreamConfig(**s["config"]).multicast
        if m.enabled and ipaddress.IPv4Address(m.address).is_multicast:
            # listen to the real multicast output: exactly what receivers get (incl. RTP / 2022-2)
            return {"port": m.port, "group": m.address, "iface": m.iface_ip}
        return {"port": port_for(settings.TAP_PORT_BASE, sid)}
    analysis.tap["stream"] = stream_tap
    analysis.active["stream"] = lambda sid: manager.runtime(sid).state == "running"
    analysis.extras["stream"] = stream_extras
    analysis.tap["restream"] = restreamer.tap
    # "waiting" = SLT up but SRT peer absent; the tapped multicast leg is still worth scoring.
    analysis.active["restream"] = lambda rid: restreamer.runtime(rid).state in ("running", "waiting")
    analysis.extras["restream"] = restreamer.extras


API_DESCRIPTION = """
Control everything the web UI does: media, playouts and their schedules, the ReStreamer, analysis,
NTP and backups. **Try it out** on any operation sends a real request to this server.

**Authentication** — click **Authorize** and enter the server login (HTTP Basic: `AUTH_USER`/`AUTH_PASS`,
or the generated `admin` password from the container log). From scripts: `curl -u user:pass ...`.
Browser requests that change something must come from this server's own pages (cross-site requests
are refused); scripts and curl are not affected. SRT passphrases are never returned: they read
`********`, and sending `********` back keeps the stored value.

### Schedule a stream
1. `GET /api/media` — find the file (paths are relative to the media folder).
2. `POST /api/streams` — create it with `start_at` / `stop_at` (ISO 8601 with offset, e.g.
   `2026-10-07T06:00:00-07:00`), `loops` (0 = forever) and its outputs. The response contains its `id`.
3. `POST /api/streams/{id}/start` — with a future `start_at` the stream is **armed** and starts by itself;
   otherwise it starts now. It stops at `stop_at`, when the loops finish, or on `POST /api/streams/{id}/stop`.
4. `POST /api/streams/{id}/replace` — schedule a different file at a date/time (`at`), or now.
5. `GET /api/streams/{id}` — state (`scheduled`, `running`, `completed`, ...), position, loop, bit rate.

Times without an offset are treated as UTC. Errors return `{"detail": "..."}` with a readable message.
"""

TAGS = [
    {"name": "Streamer", "description": "File playouts: create, configure, schedule (start/stop times, loops), start, stop."},
    {"name": "Schedule", "description": "Scheduled file replacements for playouts."},
    {"name": "Media", "description": "The media library (host folder mounted at `/media`): browse, inspect, upload, delete."},
    {"name": "ReStreamer", "description": "Live input (HLS/DASH/SRT/multicast) to live output (multicast UDP or RTP/SMPTE 2022-2, SRT)."},
    {"name": "Analysis", "description": "Per-stream quality and performance scoring (toggle on/off)."},
    {"name": "System", "description": "Status, metrics, limits and version information."},
    {"name": "NTP", "description": "Time synchronisation (primary/backup servers)."},
    {"name": "Backup", "description": "Backups to a remote host over SSH/SCP, and restore."},
]

app = FastAPI(title="StreamCaster API", version=VERSION, lifespan=lifespan, description=API_DESCRIPTION,
              openapi_tags=TAGS, docs_url=None, redoc_url=None)


def _openapi() -> dict:
    """OpenAPI schema + an HTTP Basic security scheme (gives Swagger its "Authorize" button).
    Declared in the document only: the auth middleware enforces it, and an app-level dependency
    would also be applied to the WebSocket route and break it."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi
    schema = get_openapi(title=app.title, version=app.version, description=app.description,
                         routes=app.routes, tags=TAGS)
    schema.setdefault("components", {})["securitySchemes"] = {
        "HTTPBasic": {"type": "http", "scheme": "basic", "description": "Server login (AUTH_USER / AUTH_PASS)"}}
    schema["security"] = [{"HTTPBasic": []}]
    app.openapi_schema = schema
    return schema


app.openapi = _openapi


@app.get("/docs", include_in_schema=False)
async def docs_redirect():
    """The API page lives inside the web UI (it follows the light/dark theme)."""
    return RedirectResponse("/#api", status_code=307)


@app.exception_handler(RequestValidationError)
async def validation_exc(_: Request, exc: RequestValidationError):
    """Readable validation errors: 'field.path: message; ...' (same shape the UI already shows)."""
    parts = []
    for er in exc.errors():
        loc = ".".join(str(x) for x in er.get("loc", ()) if x not in ("body",))
        msg = str(er.get("msg", "")).replace("Value error, ", "")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return JSONResponse({"detail": "; ".join(parts) or "invalid request"}, status_code=422)


# Paths that skip the login and the HTTPS redirect: media players and the container healthcheck.
PUBLIC = ("/live/", "/healthz")
UNSAFE = ("POST", "PUT", "PATCH", "DELETE")
LIVE_CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
             "Access-Control-Allow-Headers": "Range", "Access-Control-Expose-Headers": "Content-Length, Content-Range",
             "Access-Control-Max-Age": "600"}


@app.get("/healthz", include_in_schema=False)
async def healthz():
    return {"ok": True}


def _secure(resp: Response) -> Response:
    for k, v in security.SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    return resp


@app.middleware("http")
async def guard(request: Request, call_next):
    """Every HTTP request: host allow-list, optional HTTPS redirect, CORS for /live only,
    login, cross-site (CSRF) check, security headers."""
    path = request.url.path
    hdrs = request.headers
    if not security.host_allowed(hdrs.get("host", "")):
        return _secure(Response("unknown host name — add it to ALLOWED_HOSTS", status_code=421))

    public = path.startswith(PUBLIC)
    if (settings.HTTP_REDIRECT and settings.HTTPS_ENABLED and request.url.scheme == "http" and not public):
        host = (request.url.hostname or "localhost")
        if ":" in host:
            host = f"[{host}]"
        port = "" if settings.HTTPS_PORT == 443 else f":{settings.HTTPS_PORT}"
        q = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"https://{host}{port}{path}{q}", status_code=308)

    if path.startswith("/live/"):
        # HLS/DASH players on any site may pull the live outputs (read-only, no cookies/credentials)
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=LIVE_CORS)
        resp = await call_next(request)
        resp.headers.update(LIVE_CORS)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    if not public and not security.creds.check_header(hdrs.get("authorization", "")):
        return _secure(Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="StreamCaster"'},
                                content="login required"))

    # CSRF: browsers attach the saved login to requests other sites trigger, so state-changing
    # requests must come from this UI's own origin (scripts/curl send no Origin and pass).
    if request.method in UNSAFE and security.cross_site_request(hdrs):
        return _secure(JSONResponse({"detail": "cross-site request refused"}, status_code=403))

    try:
        resp = await call_next(request)
    except Exception:  # noqa: BLE001  (unhandled error: generic 500, details only in the log)
        logging.getLogger("streamcaster").exception("unhandled error on %s %s", request.method, path)
        resp = JSONResponse({"detail": "internal error — see the container log"}, status_code=500)
    _secure(resp)
    if path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def _err(e: Exception, code: int = 400):
    if isinstance(e, ValidationError):
        msg = "; ".join(f"{'.'.join(str(x) for x in er['loc'])}: {er['msg']}" for er in e.errors())
        raise HTTPException(code, msg.replace("Value error, ", ""))
    raise HTTPException(code, str(e))


# ---------------------------------------------------------------- UI
@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------------------------------------------------------- live outputs (HLS/DASH)
@app.get("/live/{kind}/{sid}/{name}", include_in_schema=False)
async def live(kind: str, sid: int, name: str):
    root = {"hls": settings.HLS_ROOT, "dash": settings.DASH_ROOT}.get(kind)
    if not root or "/" in name or name.startswith("."):
        raise HTTPException(404)
    p = root / str(sid) / name
    if not p.is_file():
        raise HTTPException(404)
    types = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".mpd": "application/dash+xml",
             ".m4s": "video/iso.segment", ".mp4": "video/mp4"}
    manifest = p.suffix in (".m3u8", ".mpd")
    return FileResponse(p, media_type=types.get(p.suffix, "application/octet-stream"),
                        headers={"Cache-Control": "no-cache" if manifest else "max-age=60"})


# ---------------------------------------------------------------- config / metrics
def _host_ips() -> list[str]:
    ips = [i["ip"] for i in metrics.interfaces() if not i["ip"].startswith("127.")]
    return ips or [socket.gethostname()]


@app.get("/api/config")
async def config():
    return {
        "version": VERSION,
        "media_root": str(settings.MEDIA_ROOT),
        "max_streams": settings.MAX_STREAMS,
        "max_mbps": settings.MAX_MBPS,
        "interfaces": metrics.interfaces(),
        "host_ips": _host_ips(),
        "http_port": settings.HTTP_PORT if settings.HTTP_ENABLED else None,
        "https_port": settings.HTTPS_PORT if settings.HTTPS_ENABLED else None,
        "extensions": sorted(settings.MEDIA_EXTENSIONS),
    }


def _summary() -> dict:
    n, bps = manager.usage()
    return {"streams_running": n, "budget_bps": bps,
            "playouts_running": manager.usage(external=False)[0],
            "restreams_running": restreamer.usage()[0],
            "measured_bps": sum(r.measured_bps for r in manager.rt.values())
                            + sum(r.measured_bps for r in restreamer.rt.values()),
            "max_streams": settings.MAX_STREAMS, "max_mbps": settings.MAX_MBPS}


@app.get("/api/metrics")
async def get_metrics():
    return {"system": sysmetrics.snapshot, "summary": _summary()}


@app.get("/api/session")
async def session():
    """Who is logged in, plus a short-lived token for the live-telemetry WebSocket (`/ws?token=...`)."""
    return {"user": security.creds.user or None, "login": security.creds.source,
            "ws_token": security.ws_token(), "ws_token_ttl_s": security.WS_TOKEN_TTL}


# ---------------------------------------------------------------- about
_versions_cache: Optional[dict] = None
_started = time.time()


def _cmd_version(args: list[str], pattern: str = "") -> str:
    import subprocess
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=5)
        out = (r.stdout or "") + (r.stderr or "")
        for line in out.splitlines():
            if not pattern or re.search(pattern, line, re.I):
                return line.strip()[:120]
    except (OSError, subprocess.SubprocessError):
        pass
    return "not installed"


def _collect_versions() -> dict:
    import importlib.metadata as md
    import platform

    def pkg(n: str) -> str:
        try:
            return md.version(n)
        except md.PackageNotFoundError:
            return "–"
    ff = _cmd_version([settings.FFMPEG, "-hide_banner", "-version"], r"ffmpeg version")
    ff = re.sub(r"\s*Copyright.*", "", ff)
    sw = (STATIC / "vendor" / "swagger-ui" / "VERSION")
    hj = (STATIC / "vendor" / "hls.js" / "VERSION")
    return {
        "components": [
            {"name": "FFmpeg / ffprobe", "version": ff.replace("ffmpeg version ", ""), "role": "playout, transcode, HLS/DASH, RTP/UDP mux, analysis decode", "license": "GPL v3 (this build includes x264 and other GPL components)"},
            {"name": "srt-live-transmit (libsrt)", "version": _cmd_version([settings.SLT, "-version"], r"SRT Library version|version").split(":")[-1].strip(), "role": "byte-transparent SRT <-> UDP relay, SRT link stats", "license": "MPL 2.0"},
            {"name": "chrony", "version": _cmd_version([settings.CHRONYD, "-v"], r"chronyd").replace("chronyd (chrony) version ", "").split(" (")[0], "role": "NTP client (primary/backup)", "license": "GPL v2"},
            {"name": "OpenSSH client", "version": _cmd_version([settings.SSH, "-V"], r"OpenSSH"), "role": "SSH/SCP backups", "license": "BSD"},
            {"name": "OpenSSL", "version": _cmd_version(["openssl", "version"], r"OpenSSL"), "role": "TLS certificates, backup encryption", "license": "Apache 2.0"},
            {"name": "Python", "version": platform.python_version(), "role": "application runtime", "license": "PSF"},
            {"name": "FastAPI", "version": pkg("fastapi"), "role": "web API / Swagger", "license": "MIT"},
            {"name": "Uvicorn", "version": pkg("uvicorn"), "role": "HTTP/HTTPS server", "license": "BSD"},
            {"name": "Pydantic", "version": pkg("pydantic"), "role": "configuration validation", "license": "MIT"},
            {"name": "psutil", "version": pkg("psutil"), "role": "system metrics", "license": "BSD"},
            {"name": "Swagger UI", "version": sw.read_text().strip() if sw.exists() else "–", "role": "interactive API page (/docs), served locally", "license": "Apache 2.0"},
            {"name": "hls.js", "version": hj.read_text().strip() if hj.exists() else "–", "role": "HLS preview player in the browser, served locally", "license": "Apache 2.0"},
        ],
    }


@app.get("/api/about")
async def about():
    """Application version, component versions, host and runtime information."""
    import platform
    global _versions_cache
    if _versions_cache is None:
        _versions_cache = await asyncio.to_thread(_collect_versions)
    os_name = "–"
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                os_name = line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    cpu = next((l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines()
                if l.lower().startswith("model name")), platform.machine()) if Path("/proc/cpuinfo").exists() else platform.machine()
    import psutil
    return {
        "app": {"name": "StreamCaster", "version": VERSION, "api_docs": "/docs", "openapi": "/openapi.json",
                "uptime_s": time.time() - _started},
        "host": {"hostname": socket.gethostname(), "os": os_name, "kernel": platform.release(),
                 "arch": platform.machine(), "cpu": cpu, "cores": psutil.cpu_count(),
                 "memory": psutil.virtual_memory().total, "uptime_s": time.time() - psutil.boot_time(),
                 "container": Path("/.dockerenv").exists(), "timezone": time.strftime("%Z (UTC%z)")},
        "limits": {"max_streams": settings.MAX_STREAMS, "max_mbps": settings.MAX_MBPS},
        "standards": [
            "SMPTE ST 2022-2 — RTP/MPEG-TS over IP (RFC 3550 / RFC 2250)",
            "ISO/IEC 13818-1 MPEG-2 Transport Stream (CBR mux, 20 ms PCR)",
            "ETSI TR 101 290 — priority 1/2 style transport checks (analysis)",
            "EBU R128 loudness measurement (analysis)",
            "SRT (Secure Reliable Transport), AES-128 encryption",
            "Apple HLS (RFC 8216) and MPEG-DASH (ISO/IEC 23009-1)",
            "NTP (RFC 5905) via chrony",
        ],
        **_versions_cache,
    }


# ---------------------------------------------------------------- media library
@app.get("/api/media")
async def list_media(path: str = ""):
    try:
        d = media_path(path)
    except ValueError as e:
        _err(e)
    if not d.is_dir():
        raise HTTPException(404, "not a directory")
    dirs, files = [], []
    for e in sorted(d.iterdir(), key=lambda x: x.name.lower()):
        if e.name.startswith("."):
            continue
        rel = str(e.relative_to(settings.MEDIA_ROOT))
        try:
            st = e.stat()
        except OSError:
            continue
        if e.is_dir():
            dirs.append({"name": e.name, "path": rel, "mtime": st.st_mtime})
        elif e.suffix.lower() in settings.MEDIA_EXTENSIONS:
            files.append({"name": e.name, "path": rel, "size": st.st_size, "mtime": st.st_mtime})
    rel = "" if d == settings.MEDIA_ROOT else str(d.relative_to(settings.MEDIA_ROOT))
    return {"path": rel, "dirs": dirs, "files": files}


@app.get("/api/media/probe")
async def probe_media(path: str):
    try:
        p = media_path(path)
    except ValueError as e:
        _err(e)
    if not p.is_file():
        raise HTTPException(404, "file not found")
    info = await probe(p)
    if info.get("error"):
        raise HTTPException(422, info["error"])
    return info


@app.put("/api/media/upload")
async def upload(request: Request, name: str, path: str = ""):
    """Raw-body streaming upload (no multipart buffering, so multi-GB TS files are fine)."""
    name = Path(name).name
    if not name or Path(name).suffix.lower() not in settings.MEDIA_EXTENSIONS:
        raise HTTPException(400, f"unsupported file type: {name}")
    try:
        d = media_path(path)
    except ValueError as e:
        _err(e)
    d.mkdir(parents=True, exist_ok=True)
    final = d / name
    tmp = d / f".{name}.part"
    size = 0
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
                size += len(chunk)
        tmp.replace(final)
    except Exception as e:  # noqa: BLE001  (client abort etc.)
        tmp.unlink(missing_ok=True)
        raise HTTPException(500, f"upload failed: {e}")
    return {"path": str(final.relative_to(settings.MEDIA_ROOT)), "size": size}


@app.post("/api/media/mkdir")
async def mkdir(req: MkdirRequest):
    try:
        p = media_path(req.path)
    except ValueError as e:
        _err(e)
    p.mkdir(parents=True, exist_ok=True)
    return {"ok": True}


@app.delete("/api/media")
async def delete_media(path: str):
    try:
        p = media_path(path)
    except ValueError as e:
        _err(e)
    if p == settings.MEDIA_ROOT:
        raise HTTPException(400, "refusing to delete the media root")
    rel = str(p.relative_to(settings.MEDIA_ROOT))
    users = [s["config"]["name"] for s in db.list_streams()
             if s["config"]["file"] == rel or (p.is_dir() and s["config"]["file"].startswith(rel + "/"))]
    if users:
        raise HTTPException(409, f"in use by: {', '.join(users)}")
    if p.is_dir():
        shutil.rmtree(p)
    elif p.is_file():
        p.unlink()
    else:
        raise HTTPException(404)
    return {"ok": True}


# ---------------------------------------------------------------- streams
def _no_mask(body: dict) -> dict:
    """A new object can't say 'keep the stored passphrase' — there is none."""
    if any(b.get("passphrase") == security.MASK for b in security.srt_blocks(body)):
        raise HTTPException(400, "enter the SRT passphrase (a copied stream doesn't include it)")
    return body


def _get(sid: int) -> dict:
    s = db.get_stream(sid)
    if not s:
        raise HTTPException(404, "stream not found")
    return s


def _validate(sid: Optional[int], body: dict) -> StreamConfig:
    try:
        cfg = StreamConfig(**body)
        p = media_path(cfg.file)
    except (ValidationError, ValueError) as e:
        _err(e)
    if not p.is_file():
        raise HTTPException(400, f"file not found: {cfg.file}")
    c = manager.conflicts(sid, cfg)
    if c:
        raise HTTPException(409, c)
    return cfg


@app.get("/api/streams")
async def list_streams():
    return {"streams": [_stream_view(s) for s in db.list_streams()], "summary": _summary()}


@app.post("/api/streams", status_code=200)
async def create_stream(body: StreamConfig):
    """Create a playout. Set `start_at` / `stop_at` to schedule it, then call **`POST /api/streams/{id}/start`**:
    with a future `start_at` the stream is *armed* and starts on its own; otherwise it starts now."""
    async with manager._lock:
        cfg = _validate(None, _no_mask(body.model_dump(mode="json")))
        sid = db.create_stream(cfg.model_dump(mode="json"))
        await manager._refresh_info(sid, cfg)
        return manager.describe(db.get_stream(sid))


@app.get("/api/streams/{sid}")
async def get_stream(sid: int):
    return manager.describe(_get(sid))


@app.put("/api/streams/{sid}")
async def update_stream(sid: int, body: StreamConfig):
    """Replace a playout's configuration (send the full object). A running stream restarts with the new settings."""
    body = body.model_dump(mode="json")
    async with manager._lock:
        cfg = _validate(sid, security.unmask_config(body, _get(sid)["config"]))
        r = manager.runtime(sid)
        if r.active:
            await manager._refresh_info(sid, cfg)
            err = manager.check_capacity(sid, cfg, r.info)
            if err:
                raise HTTPException(409, err)
        db.update_stream(sid, cfg.model_dump(mode="json"))
        await manager._refresh_info(sid, cfg)
        if r.active:
            await manager.restart(sid, keep_outputs=False)
        elif r.state in ("completed", "scheduled", "blocked"):
            r.state = "stopped"
        await analysis.retarget("stream", sid)
        return manager.describe(db.get_stream(sid))


@app.delete("/api/streams/{sid}")
async def delete_stream(sid: int):
    async with manager._lock:
        _get(sid)
        await manager.delete(sid)
    await analysis.forget("stream", sid)
    return {"ok": True}


@app.post("/api/streams/{sid}/start")
async def start_stream(sid: int):
    async with manager._lock:
        _get(sid)
        try:
            await manager.request_start(sid)
        except ValueError as e:
            _err(e, 409)
        return manager.describe(db.get_stream(sid))


@app.post("/api/streams/{sid}/stop")
async def stop_stream(sid: int):
    async with manager._lock:
        _get(sid)
        await manager.request_stop(sid)
        return manager.describe(db.get_stream(sid))


@app.post("/api/streams/{sid}/restart")
async def restart_stream(sid: int):
    async with manager._lock:
        _get(sid)
        if not manager.runtime(sid).active:
            raise HTTPException(409, "stream is not running")
        await manager.restart(sid, keep_outputs=False)
        return manager.describe(db.get_stream(sid))


@app.get("/api/streams/{sid}/log")
async def stream_log(sid: int):
    _get(sid)
    return {"lines": list(manager.runtime(sid).log)}


# ---------------------------------------------------------------- replacements
@app.get("/api/replacements")
async def list_replacements(stream_id: Optional[int] = None, pending_only: bool = False):
    names = {s["id"]: s["config"]["name"] for s in db.list_streams()}
    items = db.list_replacements(stream_id, include_done=not pending_only)
    for i in items:
        i["stream_name"] = names.get(i["stream_id"], f"#{i['stream_id']} (deleted)")
    return {"replacements": items}


@app.post("/api/streams/{sid}/replace")
async def schedule_replace(sid: int, req: ReplaceRequest):
    _get(sid)
    try:
        p = media_path(req.file)
    except ValueError as e:
        _err(e)
    if not p.is_file():
        raise HTTPException(400, f"file not found: {req.file}")
    at = req.at.isoformat() if req.at else None
    rid = db.add_replacement(sid, req.file, at, req.loops)
    if at is None:
        async with manager._lock:
            await manager.apply_replacement(db.get_replacement(rid))
    return db.get_replacement(rid)


@app.delete("/api/replacements/{rid}")
async def cancel_replace(rid: int):
    r = db.get_replacement(rid)
    if not r:
        raise HTTPException(404)
    if r["status"] != "pending":
        raise HTTPException(409, "already processed")
    db.finish_replacement(rid, "cancelled", "cancelled by user")
    return {"ok": True}


# ---------------------------------------------------------------- ReStreamer
def _stream_view(s: dict) -> dict:
    d = manager.describe(s)
    d["analysis"] = analysis.summary("stream", s["id"])
    return d


def _restream_view(r: dict) -> dict:
    d = restreamer.describe(r)
    d["analysis"] = analysis.summary("restream", r["id"])
    d["analyzable"] = restreamer.tap(r["id"]) is not None
    return d


def _rs_get(rid: int) -> dict:
    r = db.get_restream(rid)
    if not r:
        raise HTTPException(404, "restream not found")
    return r


def _rs_validate(rid: Optional[int], body: dict) -> RestreamConfig:
    try:
        cfg = RestreamConfig(**body)
    except ValidationError as e:
        _err(e)
    playouts = [StreamConfig(**s["config"]) for s in db.list_streams()]
    c = restreamer.conflicts(rid, cfg, playouts)
    if c:
        raise HTTPException(409, c)
    return cfg


@app.get("/api/restreams")
async def list_restreams():
    return {"restreams": [_restream_view(r) for r in db.list_restreams()], "summary": _summary()}


@app.post("/api/restreams")
async def create_restream(body: RestreamConfig):
    """Create a restream (live input -> live output). Start it with `POST /api/restreams/{id}/start`."""
    async with restreamer.lock:
        cfg = _rs_validate(None, _no_mask(body.model_dump(mode="json")))
        rid = db.create_restream(cfg.model_dump(mode="json"))
        return _restream_view(db.get_restream(rid))


@app.get("/api/restreams/{rid}")
async def get_restream(rid: int):
    return _restream_view(_rs_get(rid))


@app.put("/api/restreams/{rid}")
async def update_restream(rid: int, body: RestreamConfig):
    """Replace a restream's configuration (full object). A running restream restarts."""
    body = body.model_dump(mode="json")
    async with restreamer.lock:
        cfg = _rs_validate(rid, security.unmask_config(body, _rs_get(rid)["config"]))
        db.update_restream(rid, cfg.model_dump(mode="json"))
        restreamer.runtime(rid).selection = None
        await restreamer.restart(rid)
    await analysis.retarget("restream", rid)
    return _restream_view(db.get_restream(rid))


@app.delete("/api/restreams/{rid}")
async def delete_restream(rid: int):
    async with restreamer.lock:
        _rs_get(rid)
        await restreamer.delete(rid)
    await analysis.forget("restream", rid)
    return {"ok": True}


@app.post("/api/restreams/{rid}/start")
async def start_restream(rid: int):
    async with restreamer.lock:
        _rs_get(rid)
        try:
            await restreamer.start(rid)
        except ValueError as e:
            _err(e, 409)
        return _restream_view(db.get_restream(rid))


@app.post("/api/restreams/{rid}/stop")
async def stop_restream(rid: int):
    async with restreamer.lock:
        _rs_get(rid)
        await restreamer.stop(rid)
        return _restream_view(db.get_restream(rid))


@app.post("/api/restreams/{rid}/restart")
async def restart_restream(rid: int):
    async with restreamer.lock:
        _rs_get(rid)
        await restreamer.restart(rid)
        return _restream_view(db.get_restream(rid))


@app.get("/api/restreams/{rid}/log")
async def restream_log(rid: int):
    _rs_get(rid)
    return {"lines": list(restreamer.runtime(rid).log)}


@app.post("/api/restreams/probe")
async def probe_manifest(body: ProbeRequest):
    """Preview which HLS/DASH variant would be pulled (highest quality)."""
    url = body.url
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(400, "URL must start with http:// or https://")
    try:
        return await restreamer.select_variant(url)
    except ValueError as e:
        _err(e, 422)


# ---------------------------------------------------------------- analysis
def _check_kind(kind: str, oid: int) -> None:
    if kind == "stream":
        _get(oid)
    elif kind == "restream":
        _rs_get(oid)
    else:
        raise HTTPException(404)


@app.post("/api/analysis/{kind}/{oid}")
async def toggle_analysis(kind: Literal["stream", "restream"], oid: int, body: AnalysisToggle):
    """Turn analysis (quality/performance score, TR 101 290-style checks, SMPTE 2022-2 compliance) on or off.
    The stream itself is never restarted."""
    _check_kind(kind, oid)
    if body.enabled:
        if kind == "restream" and restreamer.tap(oid) is None:
            raise HTTPException(409, "analysis needs a multicast or HLS/DASH leg to listen to (SRT -> SRT can't be tapped)")
        await analysis.enable(kind, oid)
    else:
        await analysis.disable(kind, oid)
    return {"enabled": analysis.enabled(kind, oid)}


@app.get("/api/analysis/{kind}/{oid}")
async def get_analysis(kind: Literal["stream", "restream"], oid: int):
    """Current scores, explanations, per-PID table, events and 15-minute history."""
    _check_kind(kind, oid)
    return analysis.detail(kind, oid) or {"enabled": False}



# ---------------------------------------------------------------- NTP
@app.get("/api/ntp")
async def get_ntp():
    return ntp.view()


@app.put("/api/ntp")
async def put_ntp(body: NtpSettings):
    """Configure primary/backup NTP servers and sync or monitor-only mode."""
    try:
        await ntp.save(body.model_dump())
    except ValueError as e:
        _err(e)
    return ntp.view()


# ---------------------------------------------------------------- backup / restore
def _bk(e: Exception):
    raise HTTPException(400 if isinstance(e, BackupError) else 500, str(e))


@app.get("/api/backup")
async def get_backup():
    return {"config": backup.public_config(), "public_key": backup.public_key(), **backup.status()}


@app.put("/api/backup")
async def put_backup(body: BackupSettings):
    """Update backup settings. Only the fields you send change; passwords/passphrases are write-only."""
    try:
        return {"config": backup.save(body.model_dump(exclude_none=True))}
    except (BackupError, ValueError, TypeError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/backup/keyscan")
async def backup_keyscan():
    try:
        return await backup.keyscan()
    except Exception as e:  # noqa: BLE001
        _bk(e)


@app.post("/api/backup/trust")
async def backup_trust(body: TrustRequest):
    """Trust the backup server's host keys (after comparing the fingerprints from `/keyscan`)."""
    try:
        await backup.trust(body.lines)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        _bk(e)


@app.post("/api/backup/test")
async def backup_test():
    try:
        return await backup.test()
    except Exception as e:  # noqa: BLE001
        _bk(e)


@app.post("/api/backup/run")
async def backup_run():
    try:
        return await backup.run_backup()
    except Exception as e:  # noqa: BLE001
        _bk(e)


@app.get("/api/backup/remote")
async def backup_remote():
    try:
        return {"backups": await backup.list_remote()}
    except Exception as e:  # noqa: BLE001
        _bk(e)


@app.delete("/api/backup/remote/{name}")
async def backup_delete(name: str):
    try:
        await backup.delete_remote(name)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        _bk(e)


def _parts(raw: str) -> set[str]:
    parts = {p for p in raw.split(",") if p in ("config", "certs", "media")}
    if not parts:
        raise HTTPException(400, "choose what to restore: config, certs and/or media")
    return parts


@app.post("/api/backup/restore")
async def backup_restore(body: RestoreRequest):
    """Restore a backup from the server. Progress: `GET /api/backup` -> `job`."""
    try:
        return await backup.restore_remote(body.name, _parts(",".join(body.parts)), body.passphrase)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _bk(e)


@app.put("/api/backup/restore-upload")
async def backup_restore_upload(request: Request, name: str, parts: str):
    """Restore from a backup file uploaded from the browser (raw body; passphrase in a header)."""
    want = _parts(parts)
    if not re.fullmatch(r"[\w.\-]+\.tar(\.gz)?(\.enc)?", Path(name).name):
        raise HTTPException(400, "expected a StreamCaster backup (.tar, .tar.gz, optionally .enc)")
    tmp = settings.DB_PATH.parent / ".restore-upload"
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        return await backup.restore_file(tmp, Path(name).name, want,
                                         request.headers.get("x-backup-passphrase", ""))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        _bk(e)


@app.get("/api/backup/download")
async def backup_download(media: bool = False, certs: bool = True):
    gen, fname = backup.download_stream(media, certs)
    return StreamingResponse(gen, media_type="application/x-tar",
                             headers={"Content-Disposition": f'attachment; filename="{fname}"'})



# ---------------------------------------------------------------- OpenAPI grouping & docs
_DOCS = {
    "list_streams": "All playouts with live state, position, loop, bit rate, and the stream/bandwidth summary.",
    "get_stream": "One playout: configuration, state (`stopped`, `scheduled`, `starting`, `running`, `completed`, `error`, `blocked`), media info and runtime stats.",
    "delete_stream": "Stop and delete a playout (its HLS/DASH files are removed; media files are not).",
    "start_stream": "Start now, or **arm** the stream if its `start_at` is in the future. Fails with 409 if the stream/bandwidth limit would be exceeded.",
    "stop_stream": "Stop the playout and disarm it (clears a pending scheduled start for this run).",
    "restart_stream": "Restart a running playout from the beginning of the file.",
    "stream_log": "Recent ffmpeg / SRT / RTP log lines for this playout.",
    "list_replacements": "Scheduled and past file replacements (filter by `stream_id`, or only `pending`).",
    "schedule_replace": "Replace the file a playout plays — immediately (no `at`) or at a date/time. Outputs stay the same.",
    "cancel_replace": "Cancel a pending scheduled replacement.",
    "list_media": "List folders and media files under `path` (relative to the media folder).",
    "probe_media": "ffprobe a media file: container, duration, bit rate, peak bit rate, tracks (codec, resolution, fps, interlacing, audio).",
    "upload": "Upload a media file (raw request body; streamed to disk, multi-GB files are fine).",
    "mkdir": "Create a folder in the media library.",
    "delete_media": "Delete a media file or folder (refused if a playout uses it).",
    "list_restreams": "All restreams with state, bit rate, SRT link stats and the selected HLS/DASH variant.",
    "get_restream": "One restream.", "delete_restream": "Stop and delete a restream.",
    "start_restream": "Start a restream (it reconnects automatically if the input drops).",
    "stop_restream": "Stop a restream.", "restart_restream": "Restart a restream (re-checks the best HLS/DASH variant).",
    "restream_log": "Recent log lines for a restream.",
    "config": "Server configuration: version, media folder, limits, network interfaces, ports.",
    "get_metrics": "Host CPU, memory, disk and network metrics plus stream/bandwidth usage.",
    "get_ntp": "NTP configuration and live status (selected server, offset, stratum, reachability).",
    "get_backup": "Backup settings (secrets omitted), this server's SSH public key, current job and history.",
    "backup_keyscan": "Fetch the backup server's SSH host keys and fingerprints (compare them, then `/trust`).",
    "backup_test": "Test login and write access to the remote folder; reports free space.",
    "backup_run": "Start a backup now. Progress: `GET /api/backup` -> `job`.",
    "backup_remote": "List backups stored on the backup server.",
    "backup_delete": "Delete a backup from the backup server.",
    "backup_restore_upload": "Restore from an uploaded backup file (raw body). Passphrase in header `X-Backup-Passphrase`.",
    "backup_download": "Download a backup archive of this server (configuration, optionally certificate and media).",
}
_BINARY_BODY = {"requestBody": {"required": True, "content": {
    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}}


def _tag_routes() -> None:
    from fastapi.routing import APIRoute
    for r in app.routes:
        if not isinstance(r, APIRoute) or not r.include_in_schema:
            continue
        path = r.path
        tag = ("Schedule" if path.endswith("/replace") or path.startswith("/api/replacements")
               else "Streamer" if path.startswith("/api/streams")
               else "Media" if path.startswith("/api/media")
               else "ReStreamer" if path.startswith("/api/restreams")
               else "Analysis" if path.startswith("/api/analysis")
               else "NTP" if path.startswith("/api/ntp")
               else "Backup" if path.startswith("/api/backup")
               else "System")
        r.tags = [tag]
        name = r.endpoint.__name__
        if not r.description and name in _DOCS:
            r.description = _DOCS[name]
        if name in ("upload", "backup_restore_upload"):
            r.openapi_extra = _BINARY_BODY


# ---------------------------------------------------------------- websocket telemetry
@app.websocket("/ws")
async def ws(sock: WebSocket):
    """Live telemetry for the UI. Needs `?token=` from `GET /api/session` (or the login header), and
    a same-origin browser — HTTP middleware doesn't run for WebSockets, so it's checked here."""
    h = sock.headers
    ok = (security.host_allowed(h.get("host", ""))
          and not security.cross_site_request(h)
          and (security.ws_token_ok(sock.query_params.get("token", ""))
               or (security.creds.enabled and security.creds.check_header(h.get("authorization", "")))))
    if not ok:
        await sock.close(code=4401)
        return
    await sock.accept()
    try:
        while True:
            await sock.send_json({
                "t": time.time(),
                "system": sysmetrics.snapshot,
                "summary": _summary(),
                "streams": [_stream_view(s) for s in db.list_streams()],
                "restreams": [_restream_view(r) for r in db.list_restreams()],
            })
            await asyncio.sleep(1)
    except (WebSocketDisconnect, RuntimeError):
        pass


@app.exception_handler(HTTPException)
async def http_exc(_: Request, exc: HTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


_tag_routes()
