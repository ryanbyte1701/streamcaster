"""Stream analysis: runs one analyzer subprocess per analyzed target and scores it.

Targets are ("stream", id) for playouts and ("restream", id) for the ReStreamer. Toggling analysis
never touches the stream itself: the analyzer just listens to the target's TS tap.

Scores (0-100, higher is better), over a rolling 60 s window:
  transport  TS integrity: sync, continuity, TEI, PAT/PMT/PCR timing, missing PIDs
  delivery   arrival: dropouts/gaps, signal loss, real-time speed, SRT loss/retransmits/drops
  content    decoded picture & sound: freeze, black, silence, decode errors, loudness vs -23 LUFS
  overall    weighted blend, capped near the weakest sub-score so one bad area can't hide
"""
import asyncio
import json
import logging
import os
import signal
import sys
import time
from collections import deque
from typing import Callable, Optional

from . import db, settings

log = logging.getLogger("streamcaster.analysis")
WINDOW = 60
HISTORY = 900     # 15 min of per-second scores


def grade(score: Optional[float]) -> str:
    if score is None:
        return "idle"
    return "excellent" if score >= 90 else "good" if score >= 75 else "fair" if score >= 50 else "poor"


def _sum(win, path: str) -> float:
    total = 0.0
    for r in win:
        v = r
        for k in path.split("."):
            v = v.get(k, {}) if isinstance(v, dict) else {}
        total += v if isinstance(v, (int, float)) else 0
    return total


def compute(win: list[dict], extra: dict) -> dict:
    """Return sub-scores + the deductions that explain them."""
    why: dict[str, list[str]] = {"transport": [], "delivery": [], "content": []}
    if not win:
        return {"overall": None, "transport": None, "delivery": None, "content": None, "why": why}

    def ded(area: str, amount: float, cap: float, label: str) -> float:
        d = min(cap, amount)
        if d >= 1:
            why[area].append(f"-{d:.0f} {label}")
        elif d >= 0.1:
            why[area].append(f"-{d:.1f} {label}")
        return d

    lost_s = sum(1 for r in win if r.get("lost"))
    # ---- transport
    t = 100.0
    t -= ded("transport", _sum(win, "ts.counters.sync_err") * 10, 40, "sync loss")
    t -= ded("transport", _sum(win, "ts.counters.cc_err") * 2, 40, "continuity errors")
    t -= ded("transport", _sum(win, "ts.counters.tei") * 5, 30, "transport error indicator")
    t -= ded("transport", (_sum(win, "ts.counters.pat_err") + _sum(win, "ts.counters.pmt_err")) * 2, 20, "PAT/PMT timing")
    t -= ded("transport", _sum(win, "ts.counters.pcr_disc") * 5, 20, "PCR discontinuities")
    t -= ded("transport", _sum(win, "ts.counters.pcr_rep") * 0.2, 15, "PCR interval > 40 ms")
    t -= ded("transport", _sum(win, "ts.counters.pid_err") * 20, 40, "missing PIDs")

    # ---- delivery
    d = 100.0
    d -= ded("delivery", lost_s * 10, 100, f"signal lost {lost_s} s")
    d -= ded("delivery", _sum(win, "gaps") * 0.5, 25, "packet gaps > 200 ms")
    d -= ded("delivery", _sum(win, "rtp_lost") * 1, 40, "RTP packets lost")
    d -= ded("delivery", _sum(win, "overload") * 1, 10, "analyzer overload")
    speed = extra.get("speed")
    if speed is not None and speed < 0.97:
        d -= ded("delivery", (0.97 - speed) * 200, 40, f"running at {speed:.2f}x (can't keep real time)")
    srt = extra.get("srt") or {}
    if srt:
        d -= ded("delivery", srt.get("loss_pct", 0) * 20, 40, f"SRT loss {srt.get('loss_pct', 0):.2f}%")
        d -= ded("delivery", srt.get("retrans_pct", 0) * 2, 20, f"SRT retransmits {srt.get('retrans_pct', 0):.1f}%")
        d -= ded("delivery", srt.get("dropped", 0) * 2, 40, "SRT dropped packets (too late)")

    # ---- SMPTE ST 2022-2 compliance (RTP streams only) — reported, and scored under transport
    smpte = None
    rtp_win = [r for r in win if r.get("smpte2022")]
    if rtp_win:
        issues = []
        for key, label in (("header_bits", "RTP header bits (P/X/CC/M must be 0)"),
                           ("payload_type", "payload type is not 33 (MP2T)"),
                           ("ts_per_datagram", "datagrams not 1, 4 or 7 whole TS packets")):
            n = sum(r["smpte2022"][key] for r in rtp_win)
            if n:
                issues.append(f"{label}: {n} packets")
        # CBR check on 3-second windows: per-second buckets on a perfectly paced stream still wobble
        # ~1-2 % from timer granularity, while a VBR source typically swings 5-20 %.
        per_s = [r["ts"]["bps"] for r in rtp_win[-30:] if not r.get("lost") and r["ts"].get("bps")]
        rates = [sum(per_s[i:i + 3]) / 3 for i in range(0, len(per_s) - 2, 3)]
        cv = None
        if len(rates) >= 4:
            mean = sum(rates) / len(rates)
            cv = (sum((x - mean) ** 2 for x in rates) / len(rates)) ** 0.5 / mean * 100
            if cv > 2.0:
                issues.append(f"not constant bit rate (rate varies ±{cv:.1f} % second to second)")
        smpte = {"compliant": not issues, "issues": issues, "rate_cv_pct": round(cv, 2) if cv is not None else None,
                 "ts_per_datagram": sorted({x for r in rtp_win for x in r["smpte2022"]["ts_per_datagram_seen"]})}
        if issues:
            t -= ded("transport", 10 * len(issues), 20, "SMPTE 2022-2 non-compliance")

    # ---- content
    c = 100.0
    decoding = any(r.get("content", {}).get("decoding") for r in win)
    if decoding:
        c -= ded("content", _sum(win, "content.counters.freeze_s") * 5, 60, "frozen video")
        c -= ded("content", _sum(win, "content.counters.black_s") * 4, 50, "black video")
        c -= ded("content", _sum(win, "content.counters.silence_s") * 3, 50, "silent audio")
        c -= ded("content", _sum(win, "content.counters.decode_err") * 2, 40, "decode errors")
        loud = win[-1].get("content", {}).get("loudness") or {}
        if loud.get("I") is not None and loud.get("I") > -70:
            dev = abs(loud["I"] + 23)
            if dev > 3:
                c -= ded("content", (dev - 3) * 3, 15, f"loudness {loud['I']:.1f} LUFS (target -23)")
        if loud.get("TPK") is not None and loud["TPK"] > -1:
            c -= ded("content", 5, 5, f"true peak {loud['TPK']:.1f} dBTP")
    if lost_s == len(win):
        t = c = 0.0

    t, d, c = (max(0.0, round(x, 1)) for x in (t, d, c))
    parts = [(t, 0.35), (d, 0.35)] + ([(c, 0.30)] if decoding else [])
    wsum = sum(w for _, w in parts)
    overall = sum(v * w for v, w in parts) / wsum
    overall = min(overall, min(v for v, _ in parts) + 25)
    return {"overall": round(overall, 1), "transport": t, "delivery": d,
            "content": c if decoding else None, "why": why, "smpte2022": smpte}


class Target:
    def __init__(self, kind: str, oid: int):
        self.kind, self.oid = kind, oid
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.task: Optional[asyncio.Task] = None
        self.window: deque = deque(maxlen=WINDOW)
        self.history: deque = deque(maxlen=HISTORY)
        self.events: deque = deque(maxlen=300)
        self.latest: Optional[dict] = None
        self.score: dict = {}
        self.source = ""
        self.error = ""
        self.started = time.time()
        self.totals: dict[str, float] = {}


class AnalysisManager:
    def __init__(self) -> None:
        self.targets: dict[tuple[str, int], Target] = {}
        # hooks set by main: kind -> fn(oid) returning tap spec / runtime extras
        self.tap: dict[str, Callable[[int], Optional[dict]]] = {}
        self.extras: dict[str, Callable[[int], dict]] = {}
        self.active: dict[str, Callable[[int], bool]] = {}

    # ---------------------------------------------------------------- lifecycle
    async def startup(self) -> None:
        for kind, oid in db.analysis_enabled():
            await self.enable(kind, oid, persist=False)

    async def shutdown(self) -> None:
        for t in list(self.targets.values()):
            await self._stop(t)

    def enabled(self, kind: str, oid: int) -> bool:
        return (kind, oid) in self.targets

    async def enable(self, kind: str, oid: int, persist: bool = True) -> None:
        if persist:
            db.set_analysis(kind, oid, True)
        if (kind, oid) in self.targets:
            return
        t = Target(kind, oid)
        self.targets[(kind, oid)] = t
        t.task = asyncio.create_task(self._run(t))

    async def disable(self, kind: str, oid: int) -> None:
        db.set_analysis(kind, oid, False)
        t = self.targets.pop((kind, oid), None)
        if t:
            await self._stop(t)

    async def forget(self, kind: str, oid: int) -> None:
        await self.disable(kind, oid)

    async def retarget(self, kind: str, oid: int) -> None:
        """Tap location may have changed (restream edited): restart the analyzer."""
        t = self.targets.get((kind, oid))
        if t and t.proc and t.proc.returncode is None:
            self._signal(t.proc, signal.SIGTERM)

    @staticmethod
    def _signal(proc, sig) -> None:
        """Signal the analyzer's whole process group (analyzer + its ffmpeg decoder)."""
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass

    async def _stop(self, t: Target) -> None:
        if t.task:
            t.task.cancel()
        if t.proc and t.proc.returncode is None:
            self._signal(t.proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(t.proc.wait(), 3)
            except asyncio.TimeoutError:
                self._signal(t.proc, signal.SIGKILL)
                await t.proc.wait()
        if t.proc:
            self._signal(t.proc, signal.SIGKILL)   # sweep a decoder that outlived its parent

    async def _run(self, t: Target) -> None:
        try:
            while True:
                spec = self.tap[t.kind](t.oid)
                if not spec:
                    t.error = "no tap available for this input/output combination (SRT -> SRT)"
                    t.source = ""
                    await asyncio.sleep(5)
                    continue
                t.error = ""
                args = [sys.executable, "-m", "app.analyzer", "--port", str(spec["port"]),
                        "--ffmpeg", settings.FFMPEG]
                if spec.get("group"):
                    args += ["--group", spec["group"]]
                    if spec.get("iface"):
                        args += ["--iface", spec["iface"]]
                    t.source = f"multicast {spec['group']}:{spec['port']}"
                else:
                    t.source = f"internal tap 127.0.0.1:{spec['port']}"
                t.proc = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    cwd=str(settings.APP_DIR), start_new_session=True)
                asyncio.create_task(self._stderr(t, t.proc))
                async for raw in t.proc.stdout:
                    try:
                        rep = json.loads(raw)
                    except ValueError:
                        continue
                    self._ingest(t, rep)
                await t.proc.wait()
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            pass

    async def _stderr(self, t: Target, proc) -> None:
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").strip()
            if line:
                t.error = line[-300:]

    def _ingest(self, t: Target, rep: dict) -> None:
        active = self.active[t.kind](t.oid)
        extra = self.extras[t.kind](t.oid) if active else {}
        rep["active"] = active
        t.latest = rep
        for e in rep.get("events", []):
            t.events.appendleft(e)
        if not active:
            t.window.clear()
            t.score = {"overall": None, "transport": None, "delivery": None, "content": None,
                       "why": {}, "grade": "idle"}
            t.history.append([int(rep["t"]), None, None, None, None])
            return
        t.window.append(rep)
        sc = compute(list(t.window), extra)
        sc["grade"] = grade(sc["overall"])
        sc["srt"] = extra.get("srt")
        t.score = sc
        t.history.append([int(rep["t"]), sc["overall"], sc["transport"], sc["delivery"], sc["content"]])
        for k in ("cc_err", "pcr_rep", "pcr_disc", "pat_err", "pmt_err", "pid_err", "tei", "sync_err"):
            t.totals[k] = t.totals.get(k, 0) + rep["ts"]["counters"].get(k, 0)
        cc = rep["content"]["counters"]
        for k in ("freeze_s", "black_s", "silence_s", "decode_err"):
            t.totals[k] = t.totals.get(k, 0) + cc.get(k, 0)
        t.totals["gaps"] = t.totals.get("gaps", 0) + rep.get("gaps", 0)
        t.totals["rtp_lost"] = t.totals.get("rtp_lost", 0) + rep.get("rtp_lost", 0)

    # ---------------------------------------------------------------- views
    def summary(self, kind: str, oid: int) -> Optional[dict]:
        t = self.targets.get((kind, oid))
        if not t:
            return None
        return {"overall": t.score.get("overall"), "grade": t.score.get("grade", "idle"),
                "source": t.source, "error": t.error}

    def detail(self, kind: str, oid: int) -> Optional[dict]:
        t = self.targets.get((kind, oid))
        if not t:
            return None
        l = t.latest or {}
        return {
            "enabled": True, "source": t.source, "error": t.error, "since": t.started,
            "score": t.score, "latest": {
                "active": l.get("active"), "lost": l.get("lost"), "bps": (l.get("ts") or {}).get("bps"),
                "null_pct": (l.get("ts") or {}).get("null_pct"), "pids": (l.get("ts") or {}).get("pids", []),
                "es": l.get("es", {}), "pcr_jitter_ms": (l.get("ts") or {}).get("pcr_jitter_ms"),
                "pcr_interval_ms": (l.get("ts") or {}).get("pcr_interval_ms"),
                "max_gap_ms": l.get("max_gap_ms"), "content": l.get("content", {}),
                "rtp": l.get("rtp", False),
            },
            "totals": t.totals,
            "history": list(t.history),
            "events": list(t.events)[:100],
        }


analysis = AnalysisManager()
