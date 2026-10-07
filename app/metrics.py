"""Host metrics sampled once per second (host network + /proc => host-wide numbers)."""
import os
import time
from collections import deque

import psutil

from . import settings

HISTORY = 120  # seconds of sparkline history


class SystemMetrics:
    def __init__(self) -> None:
        self.history: dict[str, deque] = {
            k: deque(maxlen=HISTORY) for k in ("cpu", "mem", "net_tx", "net_rx", "disk_r", "disk_w", "streams_mbps")
        }
        self._last_t = time.monotonic()
        self._last_net = psutil.net_io_counters(pernic=True)
        self._last_disk = psutil.disk_io_counters()
        psutil.cpu_percent(percpu=True)
        self.snapshot: dict = {}

    def sample(self, streams_mbps: float = 0.0) -> dict:
        t = time.monotonic()
        dt = max(t - self._last_t, 1e-3)
        self._last_t = t

        per_cpu = psutil.cpu_percent(percpu=True)
        cpu = sum(per_cpu) / len(per_cpu) if per_cpu else 0.0
        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()

        net = psutil.net_io_counters(pernic=True)
        ifaces = []
        tot_tx = tot_rx = 0.0
        stats = psutil.net_if_stats()
        for name, c in net.items():
            prev = self._last_net.get(name)
            if not prev:
                continue
            tx = max(c.bytes_sent - prev.bytes_sent, 0) * 8 / dt
            rx = max(c.bytes_recv - prev.bytes_recv, 0) * 8 / dt
            st = stats.get(name)
            ifaces.append({
                "name": name, "tx_bps": tx, "rx_bps": rx,
                "up": bool(st and st.isup), "speed_mbps": st.speed if st else 0,
                "drop_in": c.dropin, "drop_out": c.dropout, "err_in": c.errin, "err_out": c.errout,
            })
            if name != "lo":
                tot_tx += tx
                tot_rx += rx
        self._last_net = net

        disk = psutil.disk_io_counters()
        d_r = d_w = 0.0
        if disk and self._last_disk:
            d_r = max(disk.read_bytes - self._last_disk.read_bytes, 0) / dt
            d_w = max(disk.write_bytes - self._last_disk.write_bytes, 0) / dt
        self._last_disk = disk

        def usage(p):
            try:
                u = psutil.disk_usage(str(p))
                return {"path": str(p), "total": u.total, "used": u.used, "free": u.free, "percent": u.percent}
            except OSError:
                return {"path": str(p), "total": 0, "used": 0, "free": 0, "percent": 0}

        h = self.history
        h["cpu"].append(round(cpu, 1))
        h["mem"].append(round(vm.percent, 1))
        h["net_tx"].append(round(tot_tx))
        h["net_rx"].append(round(tot_rx))
        h["disk_r"].append(round(d_r))
        h["disk_w"].append(round(d_w))
        h["streams_mbps"].append(round(streams_mbps, 2))

        self.snapshot = {
            "ts": time.time(),
            "cpu": {"percent": round(cpu, 1), "per_core": per_cpu, "cores": psutil.cpu_count(),
                    "load": os.getloadavg()},
            "mem": {"total": vm.total, "used": vm.total - vm.available, "percent": vm.percent,
                    "swap_used": sw.used, "swap_total": sw.total},
            "disk": {"media": usage(settings.MEDIA_ROOT), "output": usage(settings.OUTPUT_ROOT),
                     "read_Bps": d_r, "write_Bps": d_w},
            "net": {"tx_bps": tot_tx, "rx_bps": tot_rx, "interfaces": sorted(ifaces, key=lambda i: i["name"])},
            "history": {k: list(v) for k, v in h.items()},
        }
        return self.snapshot


def interfaces() -> list[dict]:
    """IPv4 interfaces on the host, for picking a multicast egress interface."""
    out = []
    for name, addrs in psutil.net_if_addrs().items():
        for a in addrs:
            if a.family.name == "AF_INET":
                out.append({"name": name, "ip": a.address})
    return out
