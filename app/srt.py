"""srt-live-transmit helpers shared by playout SRT outputs and the ReStreamer."""
import json
import time
from typing import Optional
from urllib.parse import quote

from . import settings


def slt_uri(s) -> str:
    """SRT URI for srt-live-transmit (latency in ms). `s` has mode/host/port/latency_ms/passphrase/streamid."""
    q = [f"mode={s.mode}", f"latency={s.latency_ms}"]
    if s.passphrase:
        q += [f"passphrase={quote(s.passphrase, safe='')}", "pbkeylen=16"]
    if s.streamid:
        q.append(f"streamid={quote(s.streamid, safe='')}")
    host = "" if s.mode == "listener" else s.host
    return f"srt://{host}:{s.port}?" + "&".join(q)


def slt_cmd(src: str, dst: str) -> list[str]:
    # -s: stats every N packets (~1/s at a few Mbps), JSON so we can parse it; -a: auto-reconnect
    return [settings.SLT, "-s:250", "-pf:json", "-ll:warn", "-a:yes", src, dst]


def parse_stats(line: str, prev: Optional[dict]) -> Optional[dict]:
    """Parse one JSON stats line from srt-live-transmit into a compact, smoothed dict."""
    try:
        st = json.loads(line)
    except ValueError:
        return None
    snd, rcv, link = st.get("send", {}), st.get("recv", {}), st.get("link", {})
    side = rcv if rcv.get("packets", 0) >= snd.get("packets", 0) else snd
    pk = side.get("packets", 0)
    lost = side.get("packetsLost", 0)
    prev = prev or {}

    def ema(key: str, val: float) -> float:
        return val if key not in prev else prev[key] * 0.7 + val * 0.3

    return {
        "direction": "receive" if side is rcv else "send",
        "rtt_ms": link.get("rtt"), "bandwidth_mbps": link.get("bandwidth"),
        "mbps": side.get("mbitRate"),
        "loss_pct": round(ema("loss_pct", 100 * lost / (pk + lost) if pk + lost else 0), 3),
        "retrans_pct": round(ema("retrans_pct", 100 * side.get("packetsRetransmitted", 0) / pk if pk else 0), 3),
        "dropped": side.get("packetsDropped", 0) + side.get("packetsBelated", 0),
        "buffer_ms": side.get("msBuf"), "latency_ms": rcv.get("msTsbPdDelay"),
        "packets": pk, "lost": lost, "ts": time.time(),
    }


def peer_state(stats: Optional[dict], idle_text: str) -> str:
    """'connected' while stats are flowing, else the idle description."""
    if stats and time.time() - stats.get("ts", 0) < 3 and stats.get("packets"):
        return "connected"
    return idle_text


NOISE = ("Media path", "bytes lost", "bytes sent", "bytes received")
