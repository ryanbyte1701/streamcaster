"""Stream supervisor + scheduler.

One stream = one "playout" ffmpeg process:
    ffmpeg -re -stream_loop N -i FILE  ->  tee muxer  ->  UDP multicast
                                                      ->  HLS  (local disk, served over HTTP)
                                                      ->  DASH (local disk, served over HTTP)
                                                      ->  loopback UDP relay (only if SRT enabled)
plus, when SRT is enabled, a small "relay" ffmpeg that reads the loopback UDP and pushes SRT
(listener or caller). The relay is restarted independently whenever an SRT peer drops, so an
SRT client connecting/disconnecting never interrupts multicast/HLS/DASH.
"""
import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import psutil

from . import db, security, settings, srt
from .models import StreamConfig
from .probe import probe

log = logging.getLogger("streamcaster")
RTPWRAP = Path(__file__).with_name("rtpwrap.py")   # standalone SMPTE 2022-2 RTP sender


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(v) -> Optional[datetime]:
    if not v:
        return None
    if isinstance(v, str):
        v = datetime.fromisoformat(v.replace("Z", "+00:00"))
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def port_for(base: int, ident: int) -> int:
    """Internal loopback port for an object id (each base owns a block of 1000 ports)."""
    return base + (ident % 1000)


def media_path(rel: str) -> Path:
    """Resolve a path relative to MEDIA_ROOT, refusing anything that escapes it."""
    p = (settings.MEDIA_ROOT / rel.lstrip("/")).resolve()
    if p != settings.MEDIA_ROOT and not p.is_relative_to(settings.MEDIA_ROOT):
        raise ValueError("path escapes media root")
    return p


class Runtime:
    """Live state for one stream (not persisted)."""

    def __init__(self, sid: int):
        self.sid = sid
        self.state = "stopped"          # stopped|scheduled|starting|running|stopping|completed|error|blocked
        self.reason = ""
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.relay: Optional[asyncio.subprocess.Process] = None
        self.rtp: Optional[asyncio.subprocess.Process] = None      # SMPTE 2022-2 RTP sender
        self.rtp_stats: Optional[dict] = None
        self.relay_idle = ""
        self.srt_stats: Optional[dict] = None
        self.relay_restarts = 0
        self.progress: dict = {}
        self.log: deque[str] = deque(maxlen=400)
        self.started_at: Optional[float] = None
        self.file_started_at: Optional[float] = None
        self.restarts = 0
        self.next_retry = 0.0
        self.stopping = False
        self.info: Optional[dict] = None
        self.budget_bps = 0
        self.measured_bps = 0.0
        self._last_size = None
        self._last_size_t = None
        self._ps: dict[int, psutil.Process] = {}
        self.cpu = 0.0
        self.rss = 0
        self.last_exit: Optional[int] = None

    def add_log(self, line: str) -> None:
        self.log.append(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {security.redact(line)}")

    @property
    def active(self) -> bool:
        return self.state in ("starting", "running", "stopping")

    def proc_stats(self) -> None:
        cpu = 0.0
        rss = 0
        for p in (self.proc, self.relay, self.rtp):
            if not p or p.returncode is not None:
                continue
            ps = self._ps.get(p.pid)
            try:
                if ps is None:
                    ps = self._ps[p.pid] = psutil.Process(p.pid)
                    ps.cpu_percent()
                cpu += ps.cpu_percent()
                rss += ps.memory_info().rss
            except psutil.Error:
                self._ps.pop(p.pid, None)
        self.cpu, self.rss = cpu, rss


class Manager:
    def __init__(self) -> None:
        self.rt: dict[int, Runtime] = {}
        self._tick_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self.external_usage = None   # set by main: ReStreamer usage, for shared limits

    # ------------------------------------------------------------------ lifecycle
    async def startup(self) -> None:
        for s in db.list_streams():
            self.rt[s["id"]] = Runtime(s["id"])
            cfg = StreamConfig(**s["config"])
            await self._refresh_info(s["id"], cfg)
        self._tick_task = asyncio.create_task(self._ticker())

    async def shutdown(self) -> None:
        if self._tick_task:
            self._tick_task.cancel()
        await asyncio.gather(*(self._stop_procs(r) for r in self.rt.values()), return_exceptions=True)

    def runtime(self, sid: int) -> Runtime:
        if sid not in self.rt:
            self.rt[sid] = Runtime(sid)
        return self.rt[sid]

    # ------------------------------------------------------------------ capacity
    @staticmethod
    def auto_muxrate(cfg: StreamConfig, info: Optional[dict]) -> int:
        """CBR mux rate (bit/s) for the multicast leg; 0 = VBR."""
        m = cfg.multicast
        if not m.enabled or not (m.cbr or m.protocol == "rtp"):   # SMPTE 2022-2 (RTP) requires CBR
            return 0
        if m.muxrate_k:
            return m.muxrate_k * 1000
        if cfg.mode == "transcode":
            es = (cfg.video_bitrate_k + cfg.audio_bitrate_k) * 1000
        else:
            info = info or {}
            es = info.get("peak_bitrate") or int((info.get("bitrate") or 0) * 1.3)
        if not es:
            return 0
        # ~8 % TS/PES overhead + headroom, rounded up to 100 kbit/s
        return int(-(-(es * 1.08 + 300_000) // 100_000) * 100_000)

    def muxrate(self, sid: int, cfg: StreamConfig) -> int:
        return self.auto_muxrate(cfg, self.runtime(sid).info)

    def _budget(self, cfg: StreamConfig, info: Optional[dict]) -> int:
        if cfg.mode == "transcode":
            per = (cfg.video_bitrate_k + cfg.audio_bitrate_k) * 1000 * 1.05
        else:
            per = (info or {}).get("bitrate") or 0
        per = max(per, self.auto_muxrate(cfg, info))
        return int(per * cfg.output_count())

    def usage(self, exclude: Optional[int] = None, external: bool = True) -> tuple[int, int]:
        """Streams/bandwidth in use. Includes ReStreamer usage (shared limits) unless external=False."""
        n = bps = 0
        for sid, r in self.rt.items():
            if sid != exclude and r.active:
                n += 1
                bps += r.budget_bps
        if external and self.external_usage:
            en, ebps = self.external_usage()
            n, bps = n + en, bps + ebps
        return n, bps

    def check_capacity(self, sid: int, cfg: StreamConfig, info: Optional[dict]) -> Optional[str]:
        n, bps = self.usage(exclude=sid)
        need = self._budget(cfg, info)
        if n + 1 > settings.MAX_STREAMS:
            return f"stream limit reached ({settings.MAX_STREAMS} running)"
        if bps + need > settings.MAX_MBPS * 1_000_000:
            return (f"bandwidth limit: {(bps + need) / 1e6:.1f} Mbps would exceed "
                    f"{settings.MAX_MBPS} Mbps (this stream needs {need / 1e6:.1f} Mbps)")
        return None

    def conflicts(self, sid: Optional[int], cfg: StreamConfig) -> Optional[str]:
        for s in db.list_streams():
            if s["id"] == sid:
                continue
            o = StreamConfig(**s["config"])
            if (cfg.multicast.enabled and o.multicast.enabled
                    and (cfg.multicast.address, cfg.multicast.port) == (o.multicast.address, o.multicast.port)):
                return f"multicast {cfg.multicast.address}:{cfg.multicast.port} already used by '{o.name}'"
            if (cfg.srt.enabled and o.srt.enabled and cfg.srt.mode == o.srt.mode == "listener"
                    and cfg.srt.port == o.srt.port):
                return f"SRT listener port {cfg.srt.port} already used by '{o.name}'"
        if cfg.srt.enabled and cfg.srt.mode == "listener":
            if cfg.srt.port in (settings.HTTP_PORT, settings.HTTPS_PORT):
                return "SRT port clashes with the web UI port"
        return None

    # ------------------------------------------------------------------ commands
    async def _refresh_info(self, sid: int, cfg: StreamConfig) -> Optional[dict]:
        r = self.runtime(sid)
        try:
            p = media_path(cfg.file)
            r.info = await probe(p) if p.is_file() else {"error": f"file not found: {cfg.file}"}
        except Exception as e:  # noqa: BLE001
            r.info = {"error": str(e)}
        return r.info

    async def request_start(self, sid: int) -> None:
        s = db.get_stream(sid)
        cfg = StreamConfig(**s["config"])
        r = self.runtime(sid)
        info = await self._refresh_info(sid, cfg)
        if info and info.get("error"):
            raise ValueError(info["error"])
        start_at, stop_at = as_utc(cfg.start_at), as_utc(cfg.stop_at)
        if stop_at and stop_at <= utcnow():
            raise ValueError("stop time is already in the past")
        if not (start_at and start_at > utcnow()):
            err = self.check_capacity(sid, cfg, info)
            if err:
                raise ValueError(err)
        db.set_desired(sid, "on")
        r.restarts = 0
        r.next_retry = 0
        if r.state in ("completed", "error", "blocked"):
            r.state = "stopped"
        await self._evaluate(sid)

    async def request_stop(self, sid: int) -> None:
        db.set_desired(sid, "off")
        r = self.runtime(sid)
        await self._stop_procs(r)
        r.state, r.reason = "stopped", ""

    async def restart(self, sid: int, keep_outputs: bool = True) -> None:
        r = self.runtime(sid)
        if r.active:
            await self._stop_procs(r)
            r.state = "stopped"
            await self._launch(sid, fresh=not keep_outputs)

    async def delete(self, sid: int) -> None:
        await self.request_stop(sid)
        db.delete_stream(sid)
        self.rt.pop(sid, None)
        for root in (settings.HLS_ROOT, settings.DASH_ROOT):
            shutil.rmtree(root / str(sid), ignore_errors=True)

    async def apply_replacement(self, rep: dict) -> None:
        sid = rep["stream_id"]
        s = db.get_stream(sid)
        if not s:
            db.finish_replacement(rep["id"], "cancelled", "stream deleted")
            return
        try:
            p = media_path(rep["file"])
            if not p.is_file():
                raise ValueError(f"file not found: {rep['file']}")
        except ValueError as e:
            db.finish_replacement(rep["id"], "failed", str(e))
            self.runtime(sid).add_log(f"replacement #{rep['id']} failed: {e}")
            return
        cfg = s["config"]
        old = cfg["file"]
        cfg["file"] = rep["file"]
        if rep.get("loops") is not None:
            cfg["loops"] = rep["loops"]
        db.update_stream(sid, cfg)
        r = self.runtime(sid)
        await self._refresh_info(sid, StreamConfig(**cfg))
        r.add_log(f"replacement #{rep['id']}: {old} -> {rep['file']}")
        if r.active:
            await self.restart(sid, keep_outputs=True)
        elif r.state == "completed" and s["desired"] == "on":
            r.state = "stopped"
        db.finish_replacement(rep["id"], "done", f"replaced {old}")

    # ------------------------------------------------------------------ scheduler
    async def _ticker(self) -> None:
        while True:
            try:
                async with self._lock:
                    now = utcnow()
                    for rep in db.pending_replacements():
                        at = as_utc(rep["at"])
                        if at is None or at <= now:
                            await self.apply_replacement(rep)
                    for s in db.list_streams():
                        await self._evaluate(s["id"], s)
                    for r in self.rt.values():
                        r.proc_stats()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")
            await asyncio.sleep(1)

    async def _evaluate(self, sid: int, s: Optional[dict] = None) -> None:
        s = s or db.get_stream(sid)
        if not s:
            return
        r = self.runtime(sid)
        cfg = StreamConfig(**s["config"])
        now = utcnow()
        start_at, stop_at = as_utc(cfg.start_at), as_utc(cfg.stop_at)

        if s["desired"] != "on":
            if r.active:
                await self._stop_procs(r)
                r.state = "stopped"
            return

        if stop_at and now >= stop_at:
            if r.active:
                r.add_log("scheduled stop time reached")
                await self._stop_procs(r)
            db.set_desired(sid, "off")
            r.state, r.reason = "completed", "stop time reached"
            return

        if start_at and now < start_at:
            if r.active:
                await self._stop_procs(r)
            r.state, r.reason = "scheduled", f"starts {start_at.isoformat()}"
            return

        if r.active or r.state == "completed":
            return
        if time.monotonic() < r.next_retry:
            return
        if r.info is None or r.info.get("error"):
            await self._refresh_info(sid, cfg)
        err = self.check_capacity(sid, cfg, r.info)
        if err:
            if r.state != "blocked" or r.reason != err:
                r.add_log(f"waiting for capacity: {err}")
            r.state, r.reason = "blocked", err
            r.next_retry = time.monotonic() + 5
            return
        await self._launch(sid, fresh=r.restarts == 0)

    # ------------------------------------------------------------------ ffmpeg
    def build_cmd(self, sid: int, cfg: StreamConfig) -> list[str]:
        """Copy mode: one ffmpeg, separate outputs (re-muxing is free, and the ffmpeg CLI fixes
        TS->MP4 codec tags for DASH). Transcode mode: encode ONCE and fan out through tee."""
        src = str(media_path(cfg.file))
        loop = -1 if cfg.loops == 0 else cfg.loops - 1
        cmd = [settings.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "warning",
               "-progress", "pipe:1", "-stats_period", "1",
               "-fflags", "+genpts+discardcorrupt", "-re", "-stream_loop", str(loop), "-i", src]
        maps = ["-map", "0:v:0?", "-map", "0:a?"]
        hls_dir = settings.HLS_ROOT / str(sid)
        dash_dir = settings.DASH_ROOT / str(sid)
        m = cfg.multicast
        # Multicast/SRT legs are paced. CBR (default): null-stuffed TS at a fixed mux rate, sent at
        # exactly that rate -> perfectly even packet flow (what IRDs, switches and SMPTE 2022-2 want).
        # VBR: pacing caps bursts at 1.5x the file's peak. Without pacing ffmpeg emits each frame as
        # a burst (100-200 ms gaps), which drops packets on real networks -> choppy video.
        mux = self.muxrate(sid, cfg)
        if mux:
            pace = mux
        elif cfg.mode == "transcode":
            pace = int((cfg.video_bitrate_k + cfg.audio_bitrate_k) * 1000 * 1.5)
        else:
            info = self.runtime(sid).info or {}
            pace = int((info.get("peak_bitrate") or info.get("bitrate") or 0) * 1.5)
        # fifo_size (in 188-byte units): room for the startup read burst + mux preload at high rates;
        # the default ~5 MB overflows at ~30 Mbps and ffmpeg aborts with "Cannot allocate memory".
        pacing = f"&bitrate={pace}&burst_bits={7 * 188 * 8}&fifo_size=60000" if pace else ""
        relay = (f"udp://127.0.0.1:{port_for(settings.RELAY_PORT_BASE, sid)}"
                 f"?pkt_size=1316&buffer_size=4194304{pacing}")
        tap = (f"udp://127.0.0.1:{port_for(settings.TAP_PORT_BASE, sid)}"
               f"?pkt_size=1316&buffer_size=4194304{pacing}")
        if m.protocol == "rtp":
            # raw TS to the local SMPTE 2022-2 RTP sender (app/rtpwrap.py), which puts it on the wire
            mcast = (f"udp://127.0.0.1:{port_for(settings.RTP_PORT_BASE, sid)}"
                     f"?pkt_size={m.pkt_size}&buffer_size=4194304{pacing}")
        else:
            mq = f"pkt_size={m.pkt_size}&ttl={m.ttl}&buffer_size=4194304{pacing}"
            if m.iface_ip:
                mq += f"&localaddr={m.iface_ip}"
            mcast = f"udp://{m.address}:{m.port}?{mq}"
        # TS muxer settings shared by every UDP leg (the analysis tap mirrors the multicast leg).
        # max_delay: tee slaves don't get the CLI's default 0.7 s mux buffer; without it big
        # keyframes can't be scheduled in time ("dts < pcr, TS is invalid").
        tsopt = "pcr_period=20:max_delay=700000" + (f":muxrate={mux}" if mux else "")
        hls_opts = {"hls_time": cfg.hls.segment_s, "hls_list_size": cfg.hls.list_size,
                    "hls_flags": "delete_segments+append_list+omit_endlist+program_date_time+independent_segments",
                    "hls_delete_threshold": 3, "hls_segment_filename": f"{hls_dir}/seg_%06d.ts"}
        dash_opts = {"seg_duration": cfg.dash.segment_s, "window_size": cfg.dash.window,
                     "extra_window_size": 3, "use_template": 1, "use_timeline": 1, "remove_at_exit": 0}

        def mcast_slave(base: str) -> str:
            return f"[f=mpegts:{base}:{tsopt}]{mcast}"

        if cfg.mode == "copy":
            udp = [f"[f=mpegts:onfail=ignore:{tsopt}]{tap}"]   # always on, free when nobody listens
            if m.enabled:
                udp.append(mcast_slave("onfail=ignore"))
            if cfg.srt.enabled:
                udp.append(f"[f=mpegts:onfail=ignore:{tsopt}]{relay}")
            cmd += maps + ["-c", "copy", "-f", "tee", "|".join(udp)]
            if cfg.hls.enabled:
                cmd += maps + ["-c", "copy", "-f", "hls"]
                for k, v in hls_opts.items():
                    cmd += [f"-{k}", str(v)]
                cmd.append(f"{hls_dir}/index.m3u8")
            if cfg.dash.enabled:
                # TS/PS inputs carry numeric codec tags the MP4 segmenter rejects: set MP4 tags explicitly.
                tags = {"h264": "avc1", "hevc": "hvc1", "mpeg2video": "mp4v", "mpeg4": "mp4v", "av1": "av01",
                        "aac": "mp4a", "mp2": "mp4a", "mp3": "mp4a", "ac3": "ac-3", "eac3": "ec-3", "opus": "Opus"}
                streams = (self.runtime(sid).info or {}).get("streams", [])
                vc = next((x["codec"] for x in streams if x["type"] == "video"), None)
                ac = next((x["codec"] for x in streams if x["type"] == "audio"), None)
                cmd += maps + ["-c", "copy"]
                if vc in tags:
                    cmd += ["-tag:v", tags[vc]]
                if ac in tags:
                    cmd += ["-tag:a", tags[ac]]
                cmd += ["-f", "dash"]
                for k, v in dash_opts.items():
                    cmd += [f"-{k}", str(v)]
                cmd.append(f"{dash_dir}/manifest.mpd")
            return cmd

        # ---- transcode (H.264/AAC), encoded once, fanned out via tee
        vb = cfg.video_bitrate_k
        fps = next((s.get("fps") for s in (self.runtime(sid).info or {}).get("streams", [])
                    if s.get("type") == "video" and s.get("fps")), 25) or 25
        if cfg.deinterlace:
            fps *= 2     # bwdif send_field outputs one frame per field (1080i29.97 -> 59.94p)
        segs = [o.segment_s for o in (cfg.hls, cfg.dash) if o.enabled] or [2]
        gop = max(1, round(fps * min(segs)))
        cmd += maps + ["-c:v", "libx264", "-preset", cfg.preset, "-profile:v", "high", "-pix_fmt", "yuv420p",
                       "-b:v", f"{vb}k", "-maxrate", f"{vb}k", "-bufsize", f"{vb * 2}k",
                       "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
                       "-c:a", "aac", "-b:a", f"{cfg.audio_bitrate_k}k", "-ar", "48000",
                       "-flags", "+global_header"]
        vf = []
        if cfg.deinterlace:
            # deint=interlaced: only frames flagged interlaced are processed; progressive passes through
            vf.append("bwdif=mode=send_field:parity=auto:deint=interlaced")
        if cfg.resolution:
            w, h = cfg.resolution.split("x")
            vf.append(f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                      f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1")
        if vf:
            cmd += ["-vf", ",".join(vf)]
        ts = "onfail=ignore:bsfs/v=dump_extra"  # global header => re-insert SPS/PPS in-band for TS
        slaves = [f"[f=mpegts:{ts}:{tsopt}]{tap}"]
        if m.enabled:
            slaves.append(mcast_slave(ts))
        if cfg.srt.enabled:
            slaves.append(f"[f=mpegts:{ts}:{tsopt}]{relay}")
        if cfg.hls.enabled:
            o = ":".join(f"{k}={v}" for k, v in hls_opts.items())
            slaves.append(f"[f=hls:{ts}:{o}]{hls_dir}/index.m3u8")
        if cfg.dash.enabled:
            o = ":".join(f"{k}={v}" for k, v in dash_opts.items())
            slaves.append(f"[f=dash:onfail=ignore:{o}]{dash_dir}/manifest.mpd")
        cmd += ["-f", "tee", "|".join(slaves)]
        return cmd

    def build_relay_cmd(self, sid: int, cfg: StreamConfig) -> list[str]:
        """Byte-transparent loopback UDP -> SRT forwarder (keeps 20 ms PCR + pacing, gives link stats)."""
        return srt.slt_cmd(f"udp://127.0.0.1:{port_for(settings.RELAY_PORT_BASE, sid)}", srt.slt_uri(cfg.srt))

    async def _launch(self, sid: int, fresh: bool) -> None:
        s = db.get_stream(sid)
        cfg = StreamConfig(**s["config"])
        r = self.runtime(sid)
        if fresh:
            for root in (settings.HLS_ROOT, settings.DASH_ROOT):
                shutil.rmtree(root / str(sid), ignore_errors=True)
        for root, on in ((settings.HLS_ROOT, cfg.hls.enabled), (settings.DASH_ROOT, cfg.dash.enabled)):
            if on:
                (root / str(sid)).mkdir(parents=True, exist_ok=True)

        cmd = self.build_cmd(sid, cfg)
        r.add_log("launch: " + " ".join(cmd))
        r.state, r.reason = "starting", ""
        r.stopping = False
        r.progress = {}
        r.measured_bps = 0
        r._last_size = r._last_size_t = None
        r.budget_bps = self._budget(cfg, r.info)
        r.proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
        now = time.time()
        r.file_started_at = now
        if r.started_at is None or fresh:
            r.started_at = now
        asyncio.create_task(self._read_progress(r, r.proc))
        asyncio.create_task(self._read_stderr(r, r.proc, "ffmpeg"))
        asyncio.create_task(self._watch(sid, r, r.proc, cfg))
        if cfg.srt.enabled:
            asyncio.create_task(self._relay_loop(sid, r, r.proc, cfg))
        if cfg.multicast.enabled and cfg.multicast.protocol == "rtp":
            asyncio.create_task(self._rtp_loop(sid, r, r.proc, cfg))

    def build_rtp_cmd(self, sid: int, cfg: StreamConfig) -> list[str]:
        m = cfg.multicast
        return [sys.executable, str(RTPWRAP), "--mode", "wrap",
                "--listen", str(port_for(settings.RTP_PORT_BASE, sid)),
                "--dest", m.address, "--port", str(m.port), "--ttl", str(m.ttl), "--dscp", str(m.dscp),
                "--packets", str(m.pkt_size // 188), "--iface", m.iface_ip]

    async def _rtp_loop(self, sid: int, r: Runtime, parent, cfg: StreamConfig) -> None:
        """Keep the SMPTE 2022-2 RTP sender alive for as long as the playout process lives."""
        while parent.returncode is None and parent is r.proc and not r.stopping:
            r.rtp = await asyncio.create_subprocess_exec(
                *self.build_rtp_cmd(sid, cfg), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True)
            asyncio.create_task(self._read_stderr(r, r.rtp, "rtp"))
            async for raw in r.rtp.stdout:
                try:
                    r.rtp_stats = json.loads(raw)
                except ValueError:
                    pass
            rc = await r.rtp.wait()
            if r.stopping or parent.returncode is not None:
                break
            r.add_log(f"[rtp] sender exited ({rc}), restarting")
            await asyncio.sleep(1)
        r.rtp_stats = None

    async def _read_progress(self, r: Runtime, proc) -> None:
        block: dict = {}
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            block[k] = v
            if k == "progress":
                block["_t"] = time.time()
                try:
                    size = int(block.get("total_size", "0"))
                    t = time.monotonic()
                    if r._last_size is not None and t > r._last_size_t and size >= r._last_size:
                        inst = (size - r._last_size) * 8 / (t - r._last_size_t)
                        r.measured_bps = inst if not r.measured_bps else r.measured_bps * 0.7 + inst * 0.3
                    r._last_size, r._last_size_t = size, t
                except ValueError:
                    pass
                if "total_size" not in block or block.get("total_size") in ("N/A", "0"):
                    try:
                        spd = float(block.get("speed", "0x").rstrip("x") or 0)
                    except ValueError:
                        spd = 0.0
                    r.measured_bps = r.budget_bps * spd
                r.progress = block
                if r.state == "starting" and proc is r.proc:
                    r.state = "running"
                block = {}

    # Decoder chatter from probing a TS mid-GOP (harmless) — keep it out of the log.
    _NOISE = ("non-existing PPS", "decode_slice_header", "no frame!", "Last message repeated",
              "co located POCs", "mmco: unref short", "Could not find ref with POC")

    async def _read_stderr(self, r: Runtime, proc, tag: str) -> None:
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").rstrip()
            if line and not any(n in line for n in self._NOISE):
                r.add_log(f"[{tag}] {line}")

    async def _watch(self, sid: int, r: Runtime, proc, cfg: StreamConfig) -> None:
        rc = await proc.wait()
        # Intentional stop/restart: _stop_procs owns the cleanup. Checking this BEFORE any await
        # matters — a restart launches the next process (and its helpers) while we would be waiting.
        if proc is not r.proc or r.stopping:
            return
        r.last_exit = rc
        r.progress, r.measured_bps, r.cpu, r.rss = {}, 0, 0, 0
        relay, rtp = r.relay, r.rtp          # helpers belonging to THIS (dead) playout process
        await asyncio.gather(self._kill(relay), self._kill(rtp, 2))
        if proc is not r.proc or r.stopping:
            return
        if rc == 0:
            r.add_log("playout finished (all loops complete)")
            r.state, r.reason = "completed", f"played {cfg.loops}x"
            db.set_desired(sid, "off")
            r.started_at = None
            return
        r.restarts += 1
        delay = min(30, 2 ** min(r.restarts, 5))
        tail = next((l for l in reversed(r.log) if "[ffmpeg]" in l), "")
        r.state, r.reason = "error", f"ffmpeg exited ({rc}); {tail.split('] ', 1)[-1][:200]}"
        r.add_log(f"ffmpeg exited with code {rc}")
        if cfg.auto_restart:
            r.next_retry = time.monotonic() + delay
            r.reason += f" — retrying in {delay}s"
        else:
            db.set_desired(sid, "off")

    async def _relay_loop(self, sid: int, r: Runtime, parent, cfg: StreamConfig) -> None:
        """Keep the SRT relay alive for as long as the playout process lives."""
        idle = "waiting for SRT client" if cfg.srt.mode == "listener" else "connecting"
        while parent.returncode is None and parent is r.proc and not r.stopping:
            r.srt_stats, r.relay_idle = None, idle
            r.relay = await asyncio.create_subprocess_exec(
                *self.build_relay_cmd(sid, cfg), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True)
            asyncio.create_task(self._read_stderr(r, r.relay, "srt"))
            async for raw in r.relay.stdout:
                line = raw.decode(errors="replace").strip()
                if line.startswith("{"):
                    st = srt.parse_stats(line, r.srt_stats)
                    if st:
                        r.srt_stats = st
                elif "disconnected" in line.lower():
                    r.relay_restarts += 1
                    r.add_log(f"[srt] {line}")
                elif line.lower().startswith("accepted") or "connected" in line.lower():
                    r.add_log(f"[srt] {line}")
            rc = await r.relay.wait()
            if r.stopping or parent.returncode is not None:
                break
            r.add_log(f"[srt] relay exited ({rc}), restarting")
            await asyncio.sleep(2)
        r.srt_stats = None

    async def _kill(self, proc, grace: float = 5.0) -> None:
        if not proc or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()

    async def _stop_procs(self, r: Runtime) -> None:
        r.stopping = True
        if r.active:
            r.state = "stopping"
        await asyncio.gather(self._kill(r.proc), self._kill(r.relay, 2), self._kill(r.rtp, 2))
        r.proc = r.relay = r.rtp = None
        r.rtp_stats = None
        r.srt_stats = None
        r.progress = {}
        r.measured_bps = 0
        r.cpu = 0
        r.rss = 0
        r.started_at = None

    # ------------------------------------------------------------------ views
    def describe(self, s: dict) -> dict:
        sid = s["id"]
        r = self.runtime(sid)
        cfg = s["config"]
        p = r.progress
        out_us = 0
        try:
            out_us = int(p.get("out_time_us") or p.get("out_time_ms") or 0)
        except ValueError:
            pass
        out_s = max(out_us / 1e6, 0)
        dur = (r.info or {}).get("duration") or 0
        loop_idx = int(out_s // dur) + 1 if dur and r.active else None
        pos = out_s % dur if dur else out_s
        return {
            "id": sid,
            "config": security.mask_config(cfg),
            "desired": s["desired"],
            "state": r.state,
            "reason": r.reason,
            "info": r.info,
            "runtime": {
                "pid": r.proc.pid if r.proc and r.proc.returncode is None else None,
                "uptime": time.time() - r.started_at if r.started_at and r.active else 0,
                "file_uptime": time.time() - r.file_started_at if r.file_started_at and r.active else 0,
                "out_time": out_s,
                "position": pos,
                "loop": loop_idx,
                "loops": cfg.get("loops", 0),
                "speed": p.get("speed"),
                "fps": p.get("fps"),
                "frame": p.get("frame"),
                "dup": p.get("dup_frames"),
                "drop": p.get("drop_frames"),
                "ffmpeg_bitrate": p.get("bitrate"),
                "measured_bps": r.measured_bps if r.active else 0,
                "budget_bps": r.budget_bps if r.active else 0,
                "cpu": r.cpu,
                "rss": r.rss,
                "restarts": r.restarts,
                "srt_state": srt.peer_state(r.srt_stats, r.relay_idle) if r.relay and r.active else "",
                "srt": r.srt_stats if r.active else None,
                "srt_reconnects": r.relay_restarts,
                "muxrate": self.muxrate(sid, StreamConfig(**cfg)) if r.active else 0,
                "rtp": r.rtp_stats if r.active else None,
                "last_exit": r.last_exit,
            },
        }


manager = Manager()
