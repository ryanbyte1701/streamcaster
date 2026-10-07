"""ReStreamer: live input -> live output, supervised and auto-reconnecting.

Engines (chosen automatically from the input type):
  HLS / DASH in  -> ffmpeg pulls the HIGHEST-quality variant (picked with ffprobe on every
                    (re)start: highest variant bitrate, then resolution), remuxes to MPEG-TS
                    with a 20 ms PCR period and paced UDP. SRT output goes through a loopback
                    relay to srt-live-transmit, so SRT peers coming/going never restart the pull.
  SRT / UDP in   -> srt-live-transmit forwards the transport stream byte-for-byte (PIDs, PCR,
                    SCTE-35 untouched) and reports SRT link statistics (RTT, loss, retransmits).
"""
import asyncio
import ipaddress
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path
from collections import deque
from typing import Optional

import psutil

from . import db, security, settings, srt
from .manager import port_for
from .models import RestreamConfig

log = logging.getLogger("streamcaster.restreamer")
RTPWRAP = Path(__file__).with_name("rtpwrap.py")   # standalone script (no package imports)
STALL_S = 20


def is_mcast(a: str) -> bool:
    try:
        return ipaddress.IPv4Address(a).is_multicast
    except ValueError:
        return False


async def kill(proc, grace: float = 4.0) -> None:
    if not proc or proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), grace)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()


class RsRuntime:
    def __init__(self, rid: int):
        self.rid = rid
        self.state = "stopped"     # stopped|probing|starting|waiting|running|error|blocked
        self.reason = ""
        self.procs: list = []
        self.main = None
        self.log: deque[str] = deque(maxlen=400)
        self.started_at: Optional[float] = None
        self.running_since: Optional[float] = None
        self.restarts = 0
        self.next_retry = 0.0
        self.stopping = False
        self.selection: Optional[dict] = None
        self.progress: dict = {}
        self.last_progress_change = 0.0
        self._last_out = None
        self.measured_bps = 0.0
        self._last_size = None
        self.srt: dict = {}             # merged link stats
        self.rtp: dict = {}             # RTP shim stats (packets/s, sequence gaps)
        self.muxrate = 0
        self.srt_idle = ""
        self.srt_reconnects = 0
        self.budget_bps = 0
        self.cpu = 0.0
        self.rss = 0
        self._ps: dict[int, psutil.Process] = {}
        self.engine = ""
        self.cmds: list[str] = []

    def add_log(self, line: str) -> None:
        self.log.append(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {security.redact(line)}")

    @property
    def active(self) -> bool:
        return self.state in ("probing", "starting", "waiting", "running")

    def proc_stats(self) -> None:
        cpu, rss = 0.0, 0
        for p in self.procs:
            if p.returncode is not None:
                continue
            try:
                ps = self._ps.get(p.pid)
                if ps is None:
                    ps = self._ps[p.pid] = psutil.Process(p.pid)
                    ps.cpu_percent()
                cpu += ps.cpu_percent()
                rss += ps.memory_info().rss
            except psutil.Error:
                self._ps.pop(p.pid, None)
        self.cpu, self.rss = cpu, rss


class Restreamer:
    def __init__(self) -> None:
        self.rt: dict[int, RsRuntime] = {}
        self.lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self.capacity = None   # set by main: fn(rid, bps) -> Optional[str]

    def runtime(self, rid: int) -> RsRuntime:
        if rid not in self.rt:
            self.rt[rid] = RsRuntime(rid)
        return self.rt[rid]

    async def startup(self) -> None:
        for r in db.list_restreams():
            self.runtime(r["id"])
        self._task = asyncio.create_task(self._ticker())

    async def shutdown(self) -> None:
        if self._task:
            self._task.cancel()
        await asyncio.gather(*(self._stop(r) for r in self.rt.values()), return_exceptions=True)

    # ------------------------------------------------------------ capacity / taps
    def usage(self, exclude: Optional[int] = None) -> tuple[int, int]:
        n = bps = 0
        for rid, r in self.rt.items():
            if rid != exclude and r.active:
                n += 1
                bps += r.budget_bps
        return n, bps

    def budget(self, cfg: RestreamConfig, sel: Optional[dict]) -> int:
        if sel and sel.get("bitrate"):
            return int(sel["bitrate"] * 1.08 + 300_000)     # CBR mux rate used on the wire
        return int(cfg.expected_mbps * 1e6)

    def tap(self, rid: int) -> Optional[dict]:
        r = db.get_restream(rid)
        if not r:
            return None
        cfg = RestreamConfig(**r["config"])
        i, o = cfg.input, cfg.output
        # Prefer the real multicast output (what receivers get, incl. RTP / SMPTE 2022-2 checks).
        if o.type == "udp" and is_mcast(o.udp.address):
            return {"port": o.udp.port, "group": o.udp.address, "iface": o.udp.iface_ip}
        if i.type in ("hls", "dash"):
            return {"port": port_for(settings.RESTREAM_TAP_PORT_BASE, rid)}
        if i.type == "udp" and is_mcast(i.udp.address):
            return {"port": i.udp.port, "group": i.udp.address, "iface": i.udp.iface_ip}
        return None

    def extras(self, rid: int) -> dict:
        r = self.runtime(rid)
        return {"srt": r.srt or None}

    def conflicts(self, rid: Optional[int], cfg: RestreamConfig, playout_cfgs: list) -> Optional[str]:
        def listeners(c: RestreamConfig):
            out = []
            if c.input.type == "srt" and c.input.srt.mode == "listener":
                out.append(c.input.srt.port)
            if c.output.type == "srt" and c.output.srt.mode == "listener":
                out.append(c.output.srt.port)
            return out
        mine = set(listeners(cfg))
        if mine & {settings.HTTP_PORT, settings.HTTPS_PORT}:
            return "SRT port clashes with the web UI port"
        for r in db.list_restreams():
            if r["id"] == rid:
                continue
            o = RestreamConfig(**r["config"])
            if mine & set(listeners(o)):
                return f"SRT listener port already used by restream '{o.name}'"
            if (cfg.output.type == o.output.type == "udp"
                    and (cfg.output.udp.address, cfg.output.udp.port) == (o.output.udp.address, o.output.udp.port)):
                return f"output {cfg.output.udp.address}:{cfg.output.udp.port} already used by restream '{o.name}'"
        for p in playout_cfgs:
            if p.srt.enabled and p.srt.mode == "listener" and p.srt.port in mine:
                return f"SRT listener port {p.srt.port} already used by playout '{p.name}'"
            if (cfg.output.type == "udp" and p.multicast.enabled
                    and (cfg.output.udp.address, cfg.output.udp.port) == (p.multicast.address, p.multicast.port)):
                return f"output {p.multicast.address}:{p.multicast.port} already used by playout '{p.name}'"
        return None

    # ------------------------------------------------------------ commands
    async def start(self, rid: int) -> None:
        r = self.runtime(rid)
        cfg = RestreamConfig(**db.get_restream(rid)["config"])
        err = self.capacity(rid, self.budget(cfg, r.selection))
        if err:
            raise ValueError(err)
        db.set_restream_desired(rid, "on")
        r.restarts, r.next_retry = 0, 0
        if r.state in ("error", "blocked"):
            r.state = "stopped"
        await self._evaluate(rid)

    async def stop(self, rid: int) -> None:
        db.set_restream_desired(rid, "off")
        r = self.runtime(rid)
        await self._stop(r)
        r.state, r.reason = "stopped", ""

    async def restart(self, rid: int) -> None:
        r = self.runtime(rid)
        if r.active:
            await self._stop(r)
            r.state = "stopped"
            r.restarts = 0
            r.next_retry = 0
            await self._evaluate(rid)

    async def delete(self, rid: int) -> None:
        await self.stop(rid)
        db.delete_restream(rid)
        self.rt.pop(rid, None)

    # ------------------------------------------------------------ loop
    async def _ticker(self) -> None:
        while True:
            try:
                async with self.lock:
                    for r in db.list_restreams():
                        await self._evaluate(r["id"], r)
                    now = time.monotonic()
                    for rt in self.rt.values():
                        rt.proc_stats()
                        if (rt.engine == "ffmpeg" and rt.state == "running"
                                and now - rt.last_progress_change > STALL_S):
                            rt.add_log(f"input stalled for {STALL_S}s — reconnecting")
                            await self._fail(rt, "input stalled")
                        if (rt.engine == "srt-live-transmit" and rt.state == "running" and rt.srt_idle
                                and srt.peer_state(rt.srt, "") != "connected"):
                            rt.state = "waiting"
                        elif (rt.engine == "srt-live-transmit" and rt.state == "waiting"
                                and srt.peer_state(rt.srt, "") == "connected"):
                            rt.state = "running"
                        if rt.state == "running" and rt.running_since and time.time() - rt.running_since > 60:
                            rt.restarts = 0
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("restreamer tick failed")
            await asyncio.sleep(1)

    async def _evaluate(self, rid: int, row: Optional[dict] = None) -> None:
        row = row or db.get_restream(rid)
        if not row:
            return
        r = self.runtime(rid)
        if row["desired"] != "on":
            if r.active:
                await self._stop(r)
                r.state = "stopped"
            return
        if r.active or time.monotonic() < r.next_retry:
            return
        cfg = RestreamConfig(**row["config"])
        err = self.capacity(rid, self.budget(cfg, r.selection))
        if err:
            if r.state != "blocked":
                r.add_log(f"waiting for capacity: {err}")
            r.state, r.reason = "blocked", err
            r.next_retry = time.monotonic() + 5
            return
        asyncio.create_task(self._launch(rid, cfg))
        r.state = "probing" if cfg.input.type in ("hls", "dash") else "starting"

    async def _fail(self, r: RsRuntime, why: str) -> None:
        await self._stop(r)
        r.restarts += 1
        delay = min(30, 2 ** min(r.restarts, 5))
        r.state, r.reason = "error", f"{why} — retrying in {delay}s"
        r.next_retry = time.monotonic() + delay
        r.stopping = False

    async def _stop(self, r: RsRuntime) -> None:
        r.stopping = True
        await asyncio.gather(*(kill(p) for p in r.procs))
        r.procs, r.main = [], None
        r.progress, r.measured_bps, r.srt, r.srt_idle, r.rtp = {}, 0.0, {}, "", {}
        r.cpu, r.rss, r.started_at, r.running_since = 0, 0, None, None

    async def _spawn(self, r: RsRuntime, cmd: list[str], tag: str, stdout_cb=None):
        r.add_log(f"launch [{tag}]: " + " ".join(cmd))
        p = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
        r.procs.append(p)
        asyncio.create_task(self._drain(r, p.stderr, tag, None))
        asyncio.create_task(self._drain(r, p.stdout, tag, stdout_cb))
        return p

    _NOISE = ("non-existing PPS", "decode_slice_header", "no frame!", "Last message repeated")

    async def _drain(self, r: RsRuntime, stream, tag: str, cb) -> None:
        async for raw in stream:
            line = raw.decode(errors="replace").rstrip()
            if not line:
                continue
            if cb and cb(line):
                continue
            if not any(n in line for n in self._NOISE):
                r.add_log(f"[{tag}] {line}")

    async def _watch(self, rid: int, r: RsRuntime, p, tag: str) -> None:
        rc = await p.wait()
        if r.stopping or p not in r.procs:
            return
        r.add_log(f"[{tag}] exited with code {rc}")
        if rc == 0 and tag == "ffmpeg":
            # Clean end of input (VOD finished / live event ended): reconnect promptly, no back-off.
            await self._stop(r)
            r.stopping = False
            r.state, r.reason = "stopped", "input ended — reconnecting"
            r.next_retry = time.monotonic() + 2
            return
        await self._fail(r, f"{tag} exited ({rc})")

    # ------------------------------------------------------------ engines
    async def _launch(self, rid: int, cfg: RestreamConfig) -> None:
        r = self.runtime(rid)
        r.stopping = False
        r.started_at = time.time()
        try:
            if cfg.input.type in ("hls", "dash"):
                await self._launch_ffmpeg(rid, r, cfg)
            else:
                await self._launch_slt(rid, r, cfg)
        except Exception as e:  # noqa: BLE001
            r.add_log(f"start failed: {e}")
            await self._fail(r, str(e)[:200])

    async def select_variant(self, url: str) -> dict:
        """ffprobe the HLS/DASH manifest and pick the best video + matching audio."""
        p = await asyncio.create_subprocess_exec(
            settings.FFPROBE, "-v", "error", "-rw_timeout", "15000000", "-print_format", "json",
            "-show_streams", "-show_programs", url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(p.communicate(), 60)
        except asyncio.TimeoutError:
            p.kill()
            raise ValueError("manifest probe timed out")
        if p.returncode != 0:
            raise ValueError("manifest probe failed: " + err.decode(errors="replace").strip()[-200:])
        data = json.loads(out or b"{}")
        streams = data.get("streams", [])

        def vb(s):
            for k in ("variant_bitrate",):
                v = (s.get("tags") or {}).get(k)
                if v and str(v).isdigit():
                    return int(v)
            return int(s.get("bit_rate") or 0)

        vids = [s for s in streams if s.get("codec_type") == "video"
                and (s.get("disposition") or {}).get("attached_pic", 0) == 0]
        auds = [s for s in streams if s.get("codec_type") == "audio"]
        if not vids and not auds:
            raise ValueError("no audio/video found in manifest")
        best_v = max(vids, key=lambda s: (vb(s), (s.get("width") or 0) * (s.get("height") or 0))) if vids else None
        best_a = None
        if auds:
            if best_v is not None:
                progs = [pg for pg in data.get("programs", [])
                         if any(x.get("index") == best_v["index"] for x in pg.get("streams", []))]
                same = [a for pg in progs for x in pg.get("streams", []) for a in auds if a["index"] == x.get("index")]
                pool = same or auds
            else:
                pool = auds
            best_a = max(pool, key=lambda s: (int(s.get("bit_rate") or 0), vb(s), s.get("channels") or 0))
        variants = sorted({(s.get("width"), s.get("height"), vb(s)) for s in vids}, key=lambda x: -(x[2] or 0))
        bitrate = (vb(best_v) if best_v is not None else 0) or None
        if bitrate is None and best_a is not None:
            bitrate = int(best_a.get("bit_rate") or 0) or None
        sel = {
            "video": best_v and {"index": best_v["index"], "codec": best_v.get("codec_name"),
                                 "width": best_v.get("width"), "height": best_v.get("height"),
                                 "bitrate": vb(best_v) or None},
            "audio": best_a and {"index": best_a["index"], "codec": best_a.get("codec_name"),
                                 "channels": best_a.get("channels"), "bitrate": int(best_a.get("bit_rate") or 0) or None,
                                 "language": (best_a.get("tags") or {}).get("language")},
            "variants": [{"width": w, "height": h, "bitrate": b} for w, h, b in variants],
            "bitrate": bitrate,
        }
        return sel

    async def _launch_ffmpeg(self, rid: int, r: RsRuntime, cfg: RestreamConfig) -> None:
        r.engine = "ffmpeg"
        r.state = "probing"
        sel = await self.select_variant(cfg.input.url)
        r.selection = sel
        v, a = sel["video"], sel["audio"]
        r.add_log("selected " + (f"video {v['width']}x{v['height']} {v['codec']} "
                                 f"@{(v['bitrate'] or 0) / 1e6:.2f} Mbps" if v else "no video")
                  + (f", audio {a['codec']} {a.get('channels') or ''}ch" if a else ", no audio")
                  + f" (of {len(sel['variants'])} variants)")
        r.budget_bps = self.budget(cfg, sel)
        err = self.capacity(rid, r.budget_bps)
        if err:
            r.state, r.reason = "blocked", err
            r.next_retry = time.monotonic() + 5
            return

        # CBR: HLS/DASH BANDWIDTH is the variant's peak rate, so a mux rate a little above it never
        # starves; packets then leave at a perfectly even pace (smooth multicast, SMPTE 2022-2).
        es = sel.get("bitrate") or int(cfg.expected_mbps * 1e6)
        mux = int(-(-(es * 1.08 + 300_000) // 100_000) * 100_000)
        r.muxrate = mux
        pacing = f"&bitrate={mux}&burst_bits={7 * 188 * 8}&fifo_size=60000"
        u = cfg.output.udp
        rtp_out = cfg.output.type == "udp" and u.protocol == "rtp"
        relay_port = port_for(settings.RESTREAM_RELAY_PORT_BASE, rid)
        if cfg.output.type == "udp" and not rtp_out:
            q = f"pkt_size=1316&ttl={u.ttl}&buffer_size=4194304{pacing}"
            if u.iface_ip:
                q += f"&localaddr={u.iface_ip}"
            dest = f"udp://{u.address}:{u.port}?{q}"
        else:   # SRT, or RTP: raw TS to the loopback relay port (srt-live-transmit / RTP sender)
            pkt = 188 * u.packets if rtp_out else 1316
            dest = f"udp://127.0.0.1:{relay_port}?pkt_size={pkt}&buffer_size=4194304{pacing}"
        tap = f"udp://127.0.0.1:{port_for(settings.RESTREAM_TAP_PORT_BASE, rid)}?pkt_size=1316{pacing}"
        maps = []
        if v:
            maps += ["-map", f"0:{v['index']}"]
        if a:
            maps += ["-map", f"0:{a['index']}"]
        cmd = [settings.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "warning",
               "-progress", "pipe:1", "-stats_period", "1",
               "-rw_timeout", "15000000", "-reconnect", "1", "-reconnect_streamed", "1",
               "-reconnect_on_network_error", "1", "-reconnect_delay_max", "5",
               "-fflags", "+genpts+discardcorrupt"]
        # Always pace at 1x: live HLS/DASH arrives a segment at a time, and forwarding each
        # segment as one burst leaves 0.5 s holes in the multicast. VOD gets played out live.
        cmd += ["-re", "-i", cfg.input.url]
        for out in (dest, tap):
            cmd += maps + ["-c", "copy", "-f", "mpegts", "-pcr_period", "20", "-muxrate", str(mux),
                           "-mpegts_flags", "+resend_headers", out]
        r.state = "starting"
        r.last_progress_change = time.monotonic()
        r._last_size = None
        p = await self._spawn(r, cmd, "ffmpeg", lambda line: self._progress(r, line))
        r.main = p
        asyncio.create_task(self._watch(rid, r, p, "ffmpeg"))
        if rtp_out:
            p2 = await self._spawn(r, self._rtp_wrap_cmd(relay_port, u), "rtp-out",
                                   lambda line: self._rtp_line(r, line))
            asyncio.create_task(self._watch(rid, r, p2, "rtp-out"))
        if cfg.output.type == "srt":
            relay_in = f"udp://127.0.0.1:{port_for(settings.RESTREAM_RELAY_PORT_BASE, rid)}"
            r.srt_idle = ("waiting for SRT receiver" if cfg.output.srt.mode == "listener"
                          else "connecting to SRT destination")
            await self._start_slt(rid, r, relay_in, srt.slt_uri(cfg.output.srt), "srt-out")

    def _progress(self, r: RsRuntime, line: str) -> bool:
        if "=" not in line:
            return False
        k, v = line.split("=", 1)
        r.progress[k] = v
        if k == "out_time_us" and v != r._last_out:
            r._last_out = v
            r.last_progress_change = time.monotonic()
        if k == "total_size":
            try:
                size, t = int(v), time.monotonic()
                if r._last_size is not None and t > r._last_size[1] and size >= r._last_size[0]:
                    inst = (size - r._last_size[0]) * 8 / (t - r._last_size[1])
                    r.measured_bps = inst if not r.measured_bps else r.measured_bps * 0.7 + inst * 0.3
                r._last_size = (size, t)
            except ValueError:
                pass
        if k == "progress" and r.state == "starting":
            try:
                if int(r.progress.get("out_time_us") or 0) > 0:
                    r.state, r.reason = "running", ""
                    r.running_since = time.time()
            except ValueError:
                pass
        return True

    async def _launch_slt(self, rid: int, r: RsRuntime, cfg: RestreamConfig) -> None:
        r.engine = "srt-live-transmit"
        r.selection = None
        r.budget_bps = self.budget(cfg, None)
        i, o = cfg.input, cfg.output
        rtp_in = i.type == "udp" and i.udp.protocol == "rtp"
        rtp_out = o.type == "udp" and o.udp.protocol == "rtp"
        # RTP -> RTP over UDP is relayed byte-for-byte (headers included): no shim needed.
        shim_in = rtp_in and not rtp_out
        shim_out = rtp_out and not rtp_in
        if shim_in:
            p_in = port_for(settings.RESTREAM_RTPIN_PORT_BASE, rid)
            await self._spawn(r, [sys.executable, str(RTPWRAP), "--mode", "unwrap", "--group", i.udp.address,
                                  "--port", str(i.udp.port), "--iface", i.udp.iface_ip,
                                  "--dest-port", str(p_in)], "rtp-in", lambda line: self._rtp_line(r, line))
            asyncio.create_task(self._watch(rid, r, r.procs[-1], "rtp-in"))
            src = f"udp://127.0.0.1:{p_in}"
        elif i.type == "srt":
            src = srt.slt_uri(i.srt)
        elif is_mcast(i.udp.address):
            src = f"udp://{i.udp.address}:{i.udp.port}" + (f"?adapter={i.udp.iface_ip}" if i.udp.iface_ip else "")
        else:
            src = f"udp://:{i.udp.port}"
        if o.type == "srt":
            dst = srt.slt_uri(o.srt)
        elif shim_out:
            p_out = port_for(settings.RESTREAM_RELAY_PORT_BASE, rid)
            await self._spawn(r, self._rtp_wrap_cmd(p_out, o.udp), "rtp-out", lambda line: self._rtp_line(r, line))
            asyncio.create_task(self._watch(rid, r, r.procs[-1], "rtp-out"))
            dst = f"udp://127.0.0.1:{p_out}"
        else:
            q = [f"ttl={o.udp.ttl}"] + ([f"adapter={o.udp.iface_ip}"] if o.udp.iface_ip else [])
            dst = f"udp://{o.udp.address}:{o.udp.port}?" + "&".join(q)
        await self._start_slt(rid, r, src, dst, "slt", main=True)
        if i.type == "udp" and o.type == "udp":
            r.state, r.running_since = "running", time.time()
        else:
            r.state = "waiting"
            r.srt_idle = ("waiting for SRT sender" if i.type == "srt" and i.srt.mode == "listener"
                           else "connecting to SRT source" if i.type == "srt"
                           else "waiting for SRT receiver" if o.srt.mode == "listener"
                           else "connecting to SRT destination")

    async def _start_slt(self, rid: int, r: RsRuntime, src: str, dst: str, tag: str, main: bool = False):
        p = await self._spawn(r, srt.slt_cmd(src, dst), tag, lambda line: self._slt_line(r, line))
        if main:
            r.main = p
        asyncio.create_task(self._watch(rid, r, p, tag))
        return p

    @staticmethod
    def _rtp_wrap_cmd(listen_port: int, u) -> list[str]:
        """SMPTE 2022-2 RTP sender: loopback raw TS -> RTP/MPEG-TS on the wire."""
        return [sys.executable, str(RTPWRAP), "--mode", "wrap", "--listen", str(listen_port),
                "--dest", u.address, "--port", str(u.port), "--ttl", str(u.ttl), "--dscp", str(u.dscp),
                "--packets", str(u.packets), "--iface", u.iface_ip]

    def _rtp_line(self, r: RsRuntime, line: str) -> bool:
        if line.startswith("{"):
            try:
                st = json.loads(line)
            except ValueError:
                return True
            r.rtp = st
            if not r.srt:                      # no SRT leg: the shim is our only rate meter
                r.measured_bps = st.get("bytes", 0) * 8
            if st.get("packets") and r.state in ("waiting", "starting"):
                r.state, r.reason = "running", ""
                r.running_since = time.time()
            return True
        return False

    def _slt_line(self, r: RsRuntime, line: str) -> bool:
        if line.startswith("{"):
            st = srt.parse_stats(line, r.srt)
            if st:
                r.srt = st
                if r.engine == "srt-live-transmit" and st.get("mbps"):
                    r.measured_bps = st["mbps"] * 1e6
                if st["packets"] and r.state in ("waiting", "starting"):
                    r.state, r.reason = "running", ""
                    r.running_since = time.time()
            return True
        low = line.lower()
        if "disconnected" in low:
            r.srt_reconnects += 1
            if r.engine == "srt-live-transmit":
                r.measured_bps = 0
            r.add_log(line)
            return True
        if any(n.lower() in low for n in srt.NOISE):
            return True
        return False

    # ------------------------------------------------------------ views
    def describe(self, row: dict) -> dict:
        r = self.runtime(row["id"])
        return {
            "id": row["id"], "config": security.mask_config(row["config"]), "desired": row["desired"],
            "state": r.state, "reason": r.reason, "engine": r.engine or (
                "ffmpeg" if row["config"]["input"]["type"] in ("hls", "dash") else "srt-live-transmit"),
            "selection": r.selection,
            "runtime": {
                "uptime": time.time() - r.started_at if r.started_at and r.active else 0,
                "measured_bps": r.measured_bps if r.active else 0,
                "budget_bps": r.budget_bps if r.active else 0,
                "speed": r.progress.get("speed"),
                "cpu": r.cpu, "rss": r.rss, "restarts": r.restarts,
                "srt": (r.srt or None) if r.active else None,
                "srt_state": srt.peer_state(r.srt, r.srt_idle) if r.active and r.srt_idle else "",
                "srt_reconnects": r.srt_reconnects,
                "rtp": (r.rtp or None) if r.active else None,
                "muxrate": r.muxrate if r.active and r.engine == "ffmpeg" else 0,
                "pids": [p.pid for p in r.procs if p.returncode is None],
            },
        }


restreamer = Restreamer()
