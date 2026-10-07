"""ffprobe helpers with a small cache keyed on (path, size, mtime)."""
import asyncio
import json
from pathlib import Path
from typing import Any, Optional

from . import settings

_cache: dict[tuple, dict] = {}


def _rate(s: Optional[str]) -> Optional[float]:
    if not s or s in ("0/0", "N/A"):
        return None
    try:
        if "/" in s:
            n, d = s.split("/")
            return round(float(n) / float(d), 3) if float(d) else None
        return float(s)
    except (ValueError, ZeroDivisionError):
        return None


def _int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _float(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


async def _peak_bitrate(path: Path, seconds: int = 120) -> Optional[int]:
    """Highest 1-second elementary-stream bit rate over the first `seconds` of the file.

    Used to size the CBR mux rate: a CBR TS must never need more than its mux rate, and sports /
    high-motion VBR peaks can be well above the file's average."""
    proc = await asyncio.create_subprocess_exec(
        settings.FFPROBE, "-v", "error", "-read_intervals", f"%+{seconds}",
        "-show_entries", "packet=dts_time,size", "-of", "csv=p=0", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    buckets: dict[int, int] = {}
    for line in out.decode(errors="replace").splitlines():
        t, _, sz = line.partition(",")
        try:
            sec = int(float(t))
            buckets[sec] = buckets.get(sec, 0) + int(sz.split(",")[0]) * 8
        except ValueError:
            continue
    vals = sorted(buckets.items())[1:-1] or sorted(buckets.items())   # drop partial first/last seconds
    return max(v for _, v in vals) if vals else None


async def probe(path: Path) -> dict:
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime)
    if key in _cache:
        return _cache[key]

    proc = await asyncio.create_subprocess_exec(
        settings.FFPROBE, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-show_programs", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()
        return {"error": "ffprobe timed out"}
    if proc.returncode != 0:
        return {"error": err.decode(errors="replace").strip()[-500:] or "ffprobe failed"}

    raw = json.loads(out or b"{}")
    fmt = raw.get("format", {})
    streams = []
    for s in raw.get("streams", []):
        item = {
            "index": s.get("index"),
            "type": s.get("codec_type"),
            "codec": s.get("codec_name"),
            "codec_long": s.get("codec_long_name"),
            "profile": s.get("profile"),
            "bitrate": _int(s.get("bit_rate")),
            "pid": s.get("id"),
            "language": (s.get("tags") or {}).get("language"),
        }
        if s.get("codec_type") == "video":
            item.update(
                width=s.get("width"), height=s.get("height"),
                fps=_rate(s.get("avg_frame_rate")) or _rate(s.get("r_frame_rate")),
                pix_fmt=s.get("pix_fmt"), field_order=s.get("field_order"),
                level=s.get("level"), dar=s.get("display_aspect_ratio"),
            )
        elif s.get("codec_type") == "audio":
            item.update(
                channels=s.get("channels"), layout=s.get("channel_layout"),
                sample_rate=_int(s.get("sample_rate")),
            )
        streams.append(item)

    duration = _float(fmt.get("duration"))
    bitrate = _int(fmt.get("bit_rate"))
    if not bitrate and duration:
        bitrate = int(st.st_size * 8 / duration)

    peak = await _peak_bitrate(path)
    info = {
        "peak_bitrate": peak,
        "file": str(path.relative_to(settings.MEDIA_ROOT)) if path.is_relative_to(settings.MEDIA_ROOT) else str(path),
        "format": fmt.get("format_name"),
        "format_long": fmt.get("format_long_name"),
        "duration": duration,
        "bitrate": bitrate,
        "size": st.st_size,
        "programs": len(raw.get("programs", [])),
        "streams": streams,
    }
    _cache[key] = info
    if len(_cache) > 2000:
        _cache.pop(next(iter(_cache)))
    return info
