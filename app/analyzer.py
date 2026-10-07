"""Stream analyzer subprocess.

    python -m app.analyzer --port 46001 [--group 239.1.1.1 --iface 10.0.0.5] [--no-decode]

Receives an MPEG-TS over UDP (loopback tap or a multicast group) and prints one JSON report
per second on stdout:
  * transport checks modelled on ETSI TR 101 290 priority 1/2 (sync, CC, PAT/PMT interval,
    missing PIDs, TEI, PCR repetition/discontinuity) plus arrival gaps and per-PID bitrates
  * content checks from an ffmpeg decode of the first video/audio track: freeze, black,
    silence, decode errors, loudness (EBU R128 momentary/short-term/integrated, true peak)

Scoring is done by the parent (app.analysis) so it can merge SRT link stats.
"""
import argparse
import asyncio
import json
import re
import socket
import struct
import sys
import time
from collections import defaultdict

STREAM_TYPES = {
    0x01: ("video", "MPEG-1 video"), 0x02: ("video", "MPEG-2 video"), 0x10: ("video", "MPEG-4 video"),
    0x1B: ("video", "H.264"), 0x24: ("video", "HEVC"), 0x33: ("video", "VVC"), 0xD1: ("video", "Dirac"),
    0x03: ("audio", "MPEG-1 audio"), 0x04: ("audio", "MPEG-2 audio"), 0x0F: ("audio", "AAC"),
    0x11: ("audio", "AAC LATM"), 0x81: ("audio", "AC-3"), 0x87: ("audio", "E-AC-3"),
    0x06: ("data", "PES private"), 0x05: ("data", "private sections"), 0x15: ("data", "ID3 metadata"),
    0x86: ("data", "SCTE-35"), 0x0D: ("data", "DSM-CC"),
}
PAT_MAX = 0.5      # s   TR 101 290 1.3
PMT_MAX = 0.5      # s   1.5
PID_MAX = 5.0      # s   1.6 (user-specified period; 5 s is a common default)
PCR_REP = 0.0405   # s   2.3a (40 ms + rounding tolerance)
PCR_DISC = 0.100   # s   2.3b
GAP_WARN = 0.200   # s   arrival gap treated as a dropout
LOST_AFTER = 2.0   # s   no data at all => signal lost


class TS:
    def __init__(self) -> None:
        self.cc: dict[int, int] = {}
        self.pid_pkts: dict[int, int] = defaultdict(int)
        self.pid_seen: dict[int, float] = {}
        self.pid_cc_err: dict[int, int] = defaultdict(int)
        self.pmt_pids: dict[int, int] = {}          # pmt pid -> program number
        self.es: dict[int, dict] = {}               # es pid -> {type, codec, program}
        self.pcr_pids: set[int] = set()
        self.last_pat = None
        self.last_pmt: dict[int, float] = {}
        self.last_pcr: dict[int, tuple[int, float]] = {}
        self.c = defaultdict(int)                   # per-second counters
        self.events: list[dict] = []
        self.pcr_jitter_ms = 0.0
        self.pcr_interval_max = 0.0
        self.tables_ready = asyncio.Event()

    def ev(self, now: float, kind: str, msg: str, severity: str = "warn") -> None:
        if len(self.events) < 50:
            self.events.append({"t": now, "kind": kind, "msg": msg, "sev": severity})

    # ---- PSI ------------------------------------------------------------------
    def _section(self, pkt: bytes, off: int):
        ptr = pkt[off]
        s = off + 1 + ptr
        if s + 3 > 188:
            return None
        table_id = pkt[s]
        length = ((pkt[s + 1] & 0x0F) << 8) | pkt[s + 2]
        body = pkt[s + 3: min(188, s + 3 + length)]
        return table_id, body

    def _pat(self, pkt: bytes, off: int, now: float) -> None:
        sec = self._section(pkt, off)
        if not sec or sec[0] != 0x00:
            return
        body = sec[1]
        if self.last_pat is not None and now - self.last_pat > PAT_MAX:
            self.c["pat_err"] += 1
            self.ev(now, "PAT", f"PAT interval {(now - self.last_pat) * 1000:.0f} ms (> 500)")
        self.last_pat = now
        for i in range(5, len(body) - 4, 4):
            prog = (body[i] << 8) | body[i + 1]
            pid = ((body[i + 2] & 0x1F) << 8) | body[i + 3]
            if prog != 0:
                self.pmt_pids[pid] = prog

    def _pmt(self, pkt: bytes, off: int, pid: int, now: float) -> None:
        sec = self._section(pkt, off)
        if not sec or sec[0] != 0x02:
            return
        body = sec[1]
        last = self.last_pmt.get(pid)
        if last is not None and now - last > PMT_MAX:
            self.c["pmt_err"] += 1
            self.ev(now, "PMT", f"PMT 0x{pid:x} interval {(now - last) * 1000:.0f} ms (> 500)")
        self.last_pmt[pid] = now
        if len(body) < 9:
            return
        self.pcr_pids.add(((body[5] & 0x1F) << 8) | body[6])
        pil = ((body[7] & 0x0F) << 8) | body[8]
        i = 9 + pil
        prog = self.pmt_pids.get(pid)
        while i + 5 <= len(body) - 4:
            st = body[i]
            es = ((body[i + 1] & 0x1F) << 8) | body[i + 2]
            esl = ((body[i + 3] & 0x0F) << 8) | body[i + 4]
            kind, codec = STREAM_TYPES.get(st, ("data", f"type 0x{st:02x}"))
            if es not in self.es:
                self.es[es] = {"type": kind, "codec": codec, "program": prog, "stream_type": st}
                self.pid_seen.setdefault(es, now)
            i += 5 + esl
        if self.es:
            self.tables_ready.set()

    # ---- packets ------------------------------------------------------------
    def feed(self, data: bytes, now: float) -> None:
        n = len(data)
        i = 0
        while i + 188 <= n:
            if data[i] != 0x47:
                self.c["sync_err"] += 1
                j = data.find(b"\x47", i + 1)
                if j < 0:
                    self.ev(now, "SYNC", "TS sync byte lost", "error")
                    return
                i = j
                continue
            self._packet(data, i, now)
            i += 188

    def _packet(self, d: bytes, i: int, now: float) -> None:
        b1, b2, b3 = d[i + 1], d[i + 2], d[i + 3]
        pid = ((b1 & 0x1F) << 8) | b2
        self.pid_pkts[pid] += 1
        self.pid_seen[pid] = now
        if b1 & 0x80:
            self.c["tei"] += 1
        if pid == 0x1FFF:
            return
        afc = (b3 >> 4) & 3
        cc = b3 & 0x0F
        disc = False
        off = i + 4
        if afc & 2:
            alen = d[i + 4]
            off = i + 5 + alen
            if alen:
                flags = d[i + 5]
                disc = bool(flags & 0x80)
                if flags & 0x10 and alen >= 7:
                    base = (d[i + 6] << 25) | (d[i + 7] << 17) | (d[i + 8] << 9) | (d[i + 9] << 1) | (d[i + 10] >> 7)
                    ext = ((d[i + 10] & 1) << 8) | d[i + 11]
                    self._pcr(pid, base * 300 + ext, now, disc)
        if afc & 1:
            last = self.cc.get(pid)
            if last is not None and not disc:
                if cc != ((last + 1) & 0x0F) and cc != last:
                    self.c["cc_err"] += 1
                    self.pid_cc_err[pid] += 1
                    if self.c["cc_err"] <= 5:
                        self.ev(now, "CC", f"continuity error on PID 0x{pid:x} ({last}->{cc})")
            self.cc[pid] = cc
            if b1 & 0x40 and off < i + 188:
                pkt = d[i:i + 188]
                o = off - i
                if pid == 0:
                    self._pat(pkt, o, now)
                elif pid in self.pmt_pids:
                    self._pmt(pkt, o, pid, now)

    def _pcr(self, pid: int, pcr: int, now: float, disc: bool) -> None:
        prev = self.last_pcr.get(pid)
        self.last_pcr[pid] = (pcr, now)
        if prev is None or disc:
            return
        dp = ((pcr - prev[0]) % (2 ** 33 * 300)) / 27e6
        da = now - prev[1]
        if dp > PCR_DISC and dp < 3600:
            self.c["pcr_disc"] += 1
            self.ev(now, "PCR", f"PCR discontinuity on 0x{pid:x}: jump {dp * 1000:.0f} ms")
        elif dp > PCR_REP + 0.0005:   # 0.5 ms tolerance for 27 MHz rounding
            self.c["pcr_rep"] += 1
        self.pcr_interval_max = max(self.pcr_interval_max, dp)
        if dp < 1:
            self.pcr_jitter_ms = max(self.pcr_jitter_ms, abs(da - dp) * 1000)

    # ---- per second ---------------------------------------------------------
    def tick(self, now: float) -> dict:
        for pid, info in self.es.items():
            last = self.pid_seen.get(pid, now)
            if now - last > PID_MAX and not info.get("missing"):
                info["missing"] = True
                self.c["pid_err"] += 1
                self.ev(now, "PID", f"PID 0x{pid:x} ({info['codec']}) missing for > {PID_MAX:.0f} s", "error")
            elif now - last <= PID_MAX and info.get("missing"):
                info["missing"] = False
                self.ev(now, "PID", f"PID 0x{pid:x} back", "info")
        if self.last_pat is not None and now - self.last_pat > PAT_MAX * 2:
            self.c["pat_err"] += 1
        pids = []
        for pid, n in sorted(self.pid_pkts.items()):
            es = self.es.get(pid, {})
            name = ("PAT" if pid == 0 else "PMT" if pid in self.pmt_pids else "NULL" if pid == 0x1FFF
                    else "SDT/BAT" if pid == 0x11 else "EIT" if pid == 0x12 else "TDT/TOT" if pid == 0x14 else "")
            pids.append({"pid": pid, "bps": n * 188 * 8, "type": es.get("type", "psi" if name else "other"),
                         "codec": es.get("codec", name), "cc_err": self.pid_cc_err.get(pid, 0),
                         "pcr": pid in self.pcr_pids})
        total = sum(self.pid_pkts.values())
        rep = {
            "bps": total * 188 * 8,
            "null_pct": round(100 * self.pid_pkts.get(0x1FFF, 0) / total, 2) if total else 0,
            "pids": pids,
            "counters": dict(self.c),
            "pcr_jitter_ms": round(self.pcr_jitter_ms, 2),
            "pcr_interval_ms": round(self.pcr_interval_max * 1000, 1),
            "programs": len(self.pmt_pids),
        }
        self.pid_pkts.clear()
        self.c.clear()
        self.pcr_jitter_ms = 0.0
        self.pcr_interval_max = 0.0
        return rep


class Content:
    """Parses ffmpeg filter logs from the decode child."""
    RE_EBU = re.compile(r"M:\s*(-?[\d.]+|-inf|nan)\s+S:\s*(-?[\d.]+|-inf|nan)\s+I:\s*(-?[\d.]+|-inf|nan)\s+LUFS.*?(?:TPK:\s*(-?[\d.]+|-inf)\s*(-?[\d.]+|-inf)?)?", re.I)

    def __init__(self, ts: TS) -> None:
        self.ts = ts
        self.frozen = False
        self.silent = False
        self.freeze_counted = 0.0
        self.silence_counted = 0.0
        self.c = defaultdict(float)
        self.loud = {}
        self.decoding = False
        self.started = time.monotonic()

    def line(self, s: str, now: float) -> None:
        if "freeze_start" in s:
            self.frozen, self.freeze_counted = True, 0.0
            self.ts.ev(now, "FREEZE", "video freeze started", "error")
        elif "freeze_end" in s:
            self.frozen = False
        elif "freeze_duration" in s:
            m = re.search(r"freeze_duration:\s*([\d.]+)", s)
            if m:
                d = float(m.group(1))
                # count the part the per-second ticks didn't see (detection lag, bursty decode)
                self.c["freeze_s"] += max(0.0, d - self.freeze_counted)
                self.freeze_counted = d
                self.ts.ev(now, "FREEZE", f"video frozen for {d:.1f} s", "error")
        elif "black_start" in s:
            m = re.search(r"black_duration:\s*([\d.]+)", s)
            d = float(m.group(1)) if m else 0
            self.c["black_s"] += d
            self.ts.ev(now, "BLACK", f"black video for {d:.1f} s")
        elif "silence_start" in s:
            self.silent, self.silence_counted = True, 0.0
            self.ts.ev(now, "SILENCE", "audio silence started")
        elif "silence_end" in s:
            self.silent = False
            m = re.search(r"silence_duration:\s*([\d.]+)", s)
            if m:
                d = float(m.group(1))
                self.c["silence_s"] += max(0.0, d - self.silence_counted)
                self.ts.ev(now, "SILENCE", f"audio silent for {d:.1f} s")
        elif "Parsed_ebur128" in s and "M:" in s:
            m = self.RE_EBU.search(s)
            if m:
                f = lambda x: None if x is None or x in ("-inf", "nan") else float(x)  # noqa: E731
                self.loud = {"M": f(m.group(1)), "S": f(m.group(2)), "I": f(m.group(3)),
                             "TPK": max([v for v in (f(m.group(4)), f(m.group(5))) if v is not None], default=None)}
        elif re.search(r"\[(h264|hevc|mpeg2video|mpeg1video|aac|mp2|mp3|ac3|eac3|mpeg4) @", s) and (
                "error" in s.lower() or "concealing" in s or "corrupt" in s or "invalid" in s.lower()):
            if time.monotonic() - self.started > 4:      # joining mid-GOP produces noise first
                self.c["decode_err"] += 1

    def tick(self) -> dict:
        if self.frozen:
            self.c["freeze_s"] += 1
            self.freeze_counted += 1
        if self.silent:
            self.c["silence_s"] += 1
            self.silence_counted += 1
        rep = {"decoding": self.decoding, "frozen": self.frozen, "silent": self.silent,
               "counters": dict(self.c), "loudness": self.loud}
        self.c.clear()
        return rep


class Receiver(asyncio.DatagramProtocol):
    def __init__(self, app: "Analyzer") -> None:
        self.app = app

    def datagram_received(self, data: bytes, addr) -> None:
        self.app.on_data(data)


class Analyzer:
    def __init__(self, args) -> None:
        self.args = args
        self.ts = TS()
        self.content = Content(self.ts)
        self.last_rx = None
        self.max_gap = 0.0
        self.gaps = 0
        self.lost = True
        self.decoder = None
        self.overload = 0
        self.rtp = False
        self.c2022 = {"header_bits": 0, "payload_type": 0, "ts_per_datagram": 0}
        self.dgram_sizes: set = set()
        self.rtp_expect = None
        self.rtp_lost = 0
        self.rtp_lost_events = 0
        self.started = time.monotonic()

    def on_data(self, data: bytes) -> None:
        now = time.monotonic()
        if self.last_rx is not None:
            gap = now - self.last_rx
            self.max_gap = max(self.max_gap, gap)
            if gap > GAP_WARN:
                self.gaps += 1
                if not self.lost:
                    self.ts.ev(now, "GAP", f"no packets for {gap * 1000:.0f} ms")
        if self.lost and self.last_rx is not None:
            self.ts.ev(now, "SIGNAL", "signal restored", "info")
        self.lost = False
        self.last_rx = now
        # RTP/MPEG-TS (PT 33): strip the header, track sequence numbers (each gap = lost packets).
        if len(data) >= 12 + 188 and data[0] >> 6 == 2 and data[0] != 0x47:
            off = 12 + 4 * (data[0] & 0x0F)
            if data[0] & 0x10 and len(data) >= off + 4:
                off += 4 + 4 * ((data[off + 2] << 8) | data[off + 3])
            if off < len(data) and data[off] == 0x47:
                self.rtp = True
                # SMPTE 2022-2 / RFC 2250 header rules: P=0, X=0, CC=0, M=0, PT=33; 1, 4 or 7 TS packets
                n_ts, rem = divmod(len(data) - off, 188)
                if data[0] & 0x3F or data[1] & 0x80:
                    self.c2022["header_bits"] += 1
                if data[1] & 0x7F != 33:
                    self.c2022["payload_type"] += 1
                if rem or n_ts not in (1, 4, 7):
                    self.c2022["ts_per_datagram"] += 1
                self.dgram_sizes.add(n_ts if not rem else -(len(data) - off))
                seq = (data[2] << 8) | data[3]
                if self.rtp_expect is not None and seq != self.rtp_expect:
                    lost = (seq - self.rtp_expect) & 0xFFFF
                    if lost < 0x8000:                     # ignore reordering / duplicates
                        self.rtp_lost += lost
                        if self.rtp_lost_events < 5:
                            self.rtp_lost_events += 1
                            self.ts.ev(now, "RTP", f"{lost} RTP packet(s) lost (seq {self.rtp_expect} -> {seq})")
                self.rtp_expect = (seq + 1) & 0xFFFF
                data = data[off:]
        self.ts.feed(data, now)
        d = self.decoder
        if d and d.returncode is None and d.stdin and not d.stdin.is_closing():
            if d.stdin.transport.get_write_buffer_size() < 8 * 1024 * 1024:
                d.stdin.write(data)
            else:
                self.overload += 1

    def socket(self) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        except OSError:
            pass
        a = self.args
        if a.group:
            s.bind((a.group, a.port))
            iface = socket.inet_aton(a.iface or "0.0.0.0")
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(a.group) + iface)
        else:
            s.bind(("127.0.0.1", a.port))
        return s

    async def start_decoder(self) -> None:
        await self.ts.tables_ready.wait()
        await asyncio.sleep(0.5)
        has_v = any(e["type"] == "video" for e in self.ts.es.values())
        has_a = any(e["type"] == "audio" for e in self.ts.es.values())
        if not (has_v or has_a):
            return
        cmd = [self.args.ffmpeg, "-hide_banner", "-nostats", "-nostdin", "-loglevel", "info",
               "-fflags", "+discardcorrupt", "-probesize", "5M", "-analyzeduration", "3M",
               "-f", "mpegts", "-i", "pipe:0"]
        if has_v:
            cmd += ["-map", "0:v:0", "-vf",
                    "scale=320:-2:flags=fast_bilinear,"
                    "freezedetect=n=0.003:d=2,blackdetect=d=1:pix_th=0.10"]
        if has_a:
            cmd += ["-map", "0:a:0", "-af", "silencedetect=n=-60dB:d=2,ebur128=peak=true"]
        cmd += ["-f", "null", "-"]
        while True:
            self.decoder = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE)
            self.content.decoding = True
            self.content.started = time.monotonic()
            async for raw in self.decoder.stderr:
                self.content.line(raw.decode(errors="replace").rstrip(), time.monotonic())
            await self.decoder.wait()
            self.content.decoding = False
            self.content.frozen = self.content.silent = False
            await asyncio.sleep(2)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(lambda: Receiver(self), sock=self.socket())
        if not self.args.no_decode:
            asyncio.create_task(self.start_decoder())
        out = sys.stdout
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            if self.last_rx is None or now - self.last_rx > LOST_AFTER:
                if not self.lost and self.last_rx is not None:
                    self.ts.ev(now, "SIGNAL", "signal lost — no packets", "error")
                self.lost = True
            ts = self.ts.tick(now)
            rep = {
                "t": time.time(),
                "lost": self.lost,
                "gaps": self.gaps,
                "max_gap_ms": round(self.max_gap * 1000, 1),
                "ts": ts,
                "es": {f"0x{p:x}": e for p, e in self.ts.es.items()},
                "content": self.content.tick(),
                "overload": self.overload,
                "rtp": self.rtp,
                "rtp_lost": self.rtp_lost,
                "smpte2022": {**self.c2022, "ts_per_datagram_seen": sorted(self.dgram_sizes)} if self.rtp else None,
                "events": [{**e, "t": time.time() - (now - e["t"])} for e in self.ts.events],
            }
            self.ts.events.clear()
            self.gaps = 0
            self.max_gap = 0.0
            self.overload = 0
            self.rtp_lost = 0
            self.rtp_lost_events = 0
            self.c2022 = {"header_bits": 0, "payload_type": 0, "ts_per_datagram": 0}
            self.dgram_sizes = set()
            out.write(json.dumps(rep) + "\n")
            out.flush()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--group", default="")
    ap.add_argument("--iface", default="")
    ap.add_argument("--no-decode", action="store_true")
    ap.add_argument("--ffmpeg", default="ffmpeg")
    asyncio.run(Analyzer(ap.parse_args()).run())


if __name__ == "__main__":
    main()
