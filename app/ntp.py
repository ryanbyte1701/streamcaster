"""NTP time sync: a supervised chronyd with a primary and a backup server.

Modes
  sync     chronyd disciplines the system clock. In a container this needs the SYS_TIME
           capability (docker-compose `cap_add: [SYS_TIME]`); the container shares the host
           kernel, so this sets the HOST clock.
  monitor  chronyd only measures (-x): offset/stratum/reachability are shown and alarmed,
           the clock is left alone. Use this when the host already runs its own NTP client.

chronyd is client-only here (`port 0`, `cmdport 0`) and talks to chronyc over a private unix
socket, so it never binds UDP 123/323 on the host network.
"""
import asyncio
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Optional

from . import db, settings
from .security import parse_ntp_server

log = logging.getLogger("streamcaster.ntp")
RUN = Path("/run/chrony")   # chronyc's default socket dir; private to the container
DEFAULTS = {"enabled": False, "primary": "", "backup": "", "mode": "monitor",
            "max_offset_ms": 100}
CAP_SYS_TIME = 25


def has_sys_time() -> bool:
    from .privdrop import has_cap
    return has_cap(CAP_SYS_TIME)


def _server_line(spec: str, prefer: bool) -> str:
    """'host', 'host:port' or '[IPv6]:port' -> chrony server directive. Strictly validated
    (host name / IP only) so nothing else can ever be written into chrony.conf."""
    host, port = parse_ntp_server(spec)
    line = f"server {host} iburst minpoll 4 maxpoll 6"
    if port:
        line += f" port {port}"
    # Primary/backup without `prefer`: chrony keeps a *preferred* source selected even after it
    # stops answering (reach 0), which defeats the backup. Instead the backup gets `minstratum 10`:
    # it is only selected once the primary is unreachable (~8 missed polls), and chrony returns to
    # the primary as soon as it answers again. (Reported stratum while on backup will be >= 11.)
    if not prefer:
        line += " minstratum 10"
    return line


class NtpManager:
    def __init__(self) -> None:
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.task: Optional[asyncio.Task] = None
        self.log: list[str] = []
        self.effective_mode = ""
        self.note = ""
        self.status: dict = {}
        self._poll: Optional[asyncio.Task] = None

    def config(self) -> dict:
        return {**DEFAULTS, **(db.get_setting("ntp", {}) or {})}

    def available(self) -> bool:
        return bool(shutil.which(settings.CHRONYD) and shutil.which(settings.CHRONYC))

    async def startup(self) -> None:
        await self.apply()
        self._poll = asyncio.create_task(self._poller())

    async def shutdown(self) -> None:
        if self._poll:
            self._poll.cancel()
        await self._stop()

    async def save(self, cfg: dict) -> dict:
        cfg = {**DEFAULTS, **{k: cfg.get(k, DEFAULTS[k]) for k in DEFAULTS}}
        cfg["primary"], cfg["backup"] = cfg["primary"].strip(), cfg["backup"].strip()
        if cfg["enabled"] and not cfg["primary"]:
            raise ValueError("a primary NTP server is required")
        if cfg["mode"] not in ("sync", "monitor"):
            raise ValueError("mode must be sync or monitor")
        for s in (cfg["primary"], cfg["backup"]):
            if s:
                parse_ntp_server(s)          # raises ValueError before anything is saved
        if not isinstance(cfg["max_offset_ms"], int) or not 1 <= cfg["max_offset_ms"] <= 3_600_000:
            raise ValueError("max_offset_ms must be 1-3600000")
        db.set_setting("ntp", cfg)
        await self.apply()
        return cfg

    def _add_log(self, msg: str) -> None:
        self.log.append(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}")
        self.log = self.log[-100:]

    async def _stop(self) -> None:
        if self.task:
            self.task.cancel()
            self.task = None
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None
        self.status = {}

    async def apply(self) -> None:
        await self._stop()
        cfg = self.config()
        self.note = ""
        if not cfg["enabled"]:
            self.effective_mode = "off"
            return
        if not self.available():
            self.effective_mode = "unavailable"
            self.note = "chrony is not installed in this image"
            return
        mode = cfg["mode"]
        if mode == "sync" and not has_sys_time():
            mode = "monitor"
            self.note = ("Sync needs the SYS_TIME capability (cap_add: [SYS_TIME] in docker-compose.yaml); "
                         "running in monitor-only mode until it is granted.")
        self.effective_mode = mode
        try:
            servers = [_server_line(cfg["primary"], prefer=True)]
            if cfg["backup"]:
                servers.append(_server_line(cfg["backup"], prefer=False))
        except ValueError as e:
            # e.g. a value saved by an older version or restored from a backup: report it, don't crash
            self.effective_mode = "error"
            self.note = f"NTP not started: {e}. Fix the server in Settings."
            log.error("NTP not started: %s", e)
            return
        RUN.mkdir(parents=True, exist_ok=True)
        os.chown(RUN, os.geteuid(), os.getegid())   # chronyd insists on owning its socket dir...
        RUN.chmod(0o750)                            # ...and refuses one that is world-accessible
        lines = ["# generated by StreamCaster — edits are overwritten", *servers]
        lines += [
            "port 0", "cmdport 0",
            f"bindcmdaddress {RUN}/chronyd.sock",
            f"pidfile {RUN}/chronyd.pid",
            f"driftfile {RUN}/drift",
            "makestep 1.0 3",           # step if > 1 s off during the first 3 updates, then slew
            "maxupdateskew 100.0",
        ]
        if mode == "sync":
            lines.append("rtcsync")
        (RUN / "chrony.conf").write_text("\n".join(lines) + "\n")
        self.task = asyncio.create_task(self._supervise(mode))

    async def _supervise(self, mode: str) -> None:
        backoff = 2
        try:
            while True:
                # Non-root (normal case): -U lets chronyd run as the app's user; the clock is set through
                # the SYS_TIME capability the app was started with (ambient, see privdrop.py).
                # Root (PUID=0): no privilege drop inside the container, as before.
                if os.geteuid() == 0:
                    args = [settings.CHRONYD, "-d", "-u", "root", "-f", str(RUN / "chrony.conf")]
                else:
                    import pwd
                    user = pwd.getpwuid(os.geteuid()).pw_name   # chronyd checks the socket dir's owner
                    args = [settings.CHRONYD, "-d", "-U", "-u", user, "-f", str(RUN / "chrony.conf")]
                if mode == "monitor":
                    args.append("-x")
                self._add_log(f"starting chronyd ({mode})")
                from .privdrop import sys_time_for_child
                self.proc = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    preexec_fn=sys_time_for_child if mode == "sync" else None)
                async for raw in self.proc.stdout:
                    line = raw.decode(errors="replace").strip()
                    if line:
                        self._add_log(line[-300:])
                rc = await self.proc.wait()
                self._add_log(f"chronyd exited ({rc}); restarting in {backoff}s")
                await asyncio.sleep(backoff)
                backoff = min(60, backoff * 2)
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------ status
    async def _chronyc(self, *args: str) -> list[list[str]]:
        p = await asyncio.create_subprocess_exec(
            settings.CHRONYC, "-c", "-h", str(RUN / "chronyd.sock"), *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, _ = await asyncio.wait_for(p.communicate(), 5)
        except asyncio.TimeoutError:
            p.kill()
            return []
        return [l.split(",") for l in out.decode(errors="replace").splitlines() if l]

    async def _poller(self) -> None:
        while True:
            try:
                if self.proc and self.proc.returncode is None:
                    self.status = await self._collect()
                else:
                    self.status = {}
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.status = {"error": str(e)}
            await asyncio.sleep(5)

    async def _collect(self) -> dict:
        cfg = self.config()
        tr = await self._chronyc("tracking")
        src = await self._chronyc("-n", "sources")
        stats = await self._chronyc("-n", "sourcestats")
        st: dict = {}
        if tr and len(tr[0]) >= 14:
            t = tr[0]
            st = {"ref_name": t[1], "stratum": int(t[2]), "ref_time": float(t[3]),
                  "offset_ms": float(t[4]) * 1000, "last_offset_ms": float(t[5]) * 1000,
                  "rms_offset_ms": float(t[6]) * 1000, "freq_ppm": float(t[7]),
                  "root_delay_ms": float(t[10]) * 1000, "root_dispersion_ms": float(t[11]) * 1000,
                  "leap": t[13]}
        names = [cfg["primary"], cfg["backup"]]
        jitter = {row[0]: float(row[7]) * 1000 for row in stats if len(row) >= 8}
        sources = []
        state_names = {"*": "selected", "+": "combined", "-": "not combined", "?": "unreachable",
                       "x": "falseticker", "~": "too variable"}
        for i, row in enumerate(src):
            if len(row) < 10:
                continue
            reach = int(row[5], 8) if row[5].isdigit() else 0
            sources.append({
                "role": "primary" if i == 0 else "backup" if i == 1 else "extra",
                "configured": names[i] if i < len(names) else "",
                "address": row[2], "state": state_names.get(row[1], row[1]), "selected": row[1] == "*",
                "stratum": int(row[3]), "poll": 2 ** int(row[4]),
                "reach_pct": round(100 * bin(reach).count("1") / 8),
                "last_rx_s": int(row[6]) if row[6].lstrip("-").isdigit() else None,
                "offset_ms": float(row[7]) * 1000, "error_ms": float(row[9]) * 1000,
                "jitter_ms": jitter.get(row[2]),
            })
        active = next((s for s in sources if s["selected"]), None)
        synced = bool(active) and st.get("leap", "") != "Not synchronised"
        alarm = ""
        prim = next((s for s in sources if s["role"] == "primary"), None)
        if not synced:
            alarm = "not synchronised — no reachable server"
        elif prim and prim["reach_pct"] == 0 and cfg["backup"]:
            alarm = "primary unreachable — running on backup"
        elif abs(st.get("offset_ms", 0)) > cfg["max_offset_ms"]:
            alarm = f"clock offset {st['offset_ms']:.1f} ms exceeds {cfg['max_offset_ms']} ms"
        return {"tracking": st, "sources": sources, "synced": synced,
                "using": active["role"] if active else None, "alarm": alarm, "ts": time.time()}

    def view(self) -> dict:
        return {"config": self.config(), "mode": self.effective_mode, "note": self.note,
                "status": self.status, "can_set_clock": has_sys_time(), "available": self.available(),
                "running": bool(self.proc and self.proc.returncode is None), "log": self.log[-40:]}


ntp = NtpManager()
