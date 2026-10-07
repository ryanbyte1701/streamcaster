"""Backup to / restore from a remote host over SSH (the transport scp uses), plus local download/upload.

Archive layout (tar, gzip when no media; optionally AES-256 encrypted with openssl):
    manifest.json             app, format, version, host, created, contents, media file list
    config/streamcaster.db    consistent snapshot: playouts, restreams, schedules, analysis toggles,
                              NTP + backup settings
    certs/cert.pem, key.pem   TLS certificate (optional)
    ssh/id_ed25519, ...       this server's backup key + trusted host keys (so a rebuilt box can
                              reach the backup server again after restoring from an uploaded file)
    media/...                 media library (optional, written last so config-only restores stop early)

Security
  * Authentication by an Ed25519 key generated here (shown in the UI for authorized_keys).
  * Strict host-key checking against a known_hosts file; a new server's fingerprint must be
    confirmed in the UI before the first transfer (no trust-on-first-use behind your back).
  * Optional encryption at rest: openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt.
"""
import asyncio
import io
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import db, settings
from .security import valid_ssh_host, valid_ssh_user

log = logging.getLogger("streamcaster.backup")
FORMAT = 1
DEFAULTS = {
    "host": "", "port": 22, "user": "", "path": "streamcaster-backups",
    "auth": "key", "password": "",            # auth: "key" (Ed25519, recommended) or "password"
    "include_media": False, "include_certs": True,
    "encrypt": False, "passphrase": "",
    "schedule": "off", "time": "02:00", "interval_h": 24, "keep": 14,
}
NAME_RE = re.compile(r"^streamcaster-[A-Za-z0-9._-]+-\d{8}-\d{6}\.tar(\.gz)?(\.enc)?$")
KEY = lambda: settings.SSH_DIR / "id_ed25519"            # noqa: E731
KNOWN = lambda: settings.SSH_DIR / "known_hosts"         # noqa: E731
ASKPASS = lambda: settings.SSH_DIR / "askpass.sh"        # noqa: E731
# files a restore may put back into the SSH folder, and their modes
SSH_RESTORE = {"id_ed25519": 0o600, "id_ed25519.pub": 0o644, "known_hosts": 0o644}


class BackupError(Exception):
    pass


class _Counter(io.RawIOBase):
    """Write-through wrapper that counts bytes (progress) and tolerates a closed pipe."""

    def __init__(self, raw, job: dict):
        self.raw, self.job = raw, job

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        n = self.raw.write(b)
        self.job["bytes"] += len(b)
        return n if n is not None else len(b)


class BackupManager:
    def __init__(self) -> None:
        self.job: Optional[dict] = None
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        # set by main: stop everything / start everything around a database swap
        self.stop_all: Optional[Callable] = None
        self.start_all: Optional[Callable] = None

    # ------------------------------------------------------------------ config
    def config(self) -> dict:
        return {**DEFAULTS, **(db.get_setting("backup", {}) or {})}

    def public_config(self) -> dict:
        c = self.config()
        c["passphrase_set"] = bool(c.pop("passphrase"))
        c["password_set"] = bool(c.pop("password"))
        return c

    def save(self, body: dict) -> dict:
        cur = self.config()
        cfg = {**cur, **{k: body[k] for k in DEFAULTS if k in body and k not in ("passphrase", "password")}}
        if body.get("passphrase"):
            cfg["passphrase"] = body["passphrase"]
        if body.get("clear_passphrase"):
            cfg["passphrase"] = ""
        if body.get("password"):
            cfg["password"] = body["password"]
        if body.get("clear_password"):
            cfg["password"] = ""
        if cfg["auth"] not in ("key", "password"):
            raise BackupError("auth must be key or password")
        if cfg["auth"] == "password" and not cfg["password"]:
            raise BackupError("enter the SSH password (or switch to key authentication)")
        cfg["host"] = str(cfg["host"]).strip()
        cfg["user"] = str(cfg["user"]).strip()
        cfg["path"] = str(cfg["path"]).strip() or "streamcaster-backups"
        if cfg["host"] and not valid_ssh_host(cfg["host"]):
            raise BackupError("invalid host (use a host name or IP address)")
        if cfg["user"] and not valid_ssh_user(cfg["user"]):
            raise BackupError("invalid user name")
        if not (1 <= int(cfg["port"]) <= 65535):
            raise BackupError("invalid port")
        if cfg["schedule"] not in ("off", "daily", "interval"):
            raise BackupError("schedule must be off, daily or interval")
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", cfg["time"]):
            raise BackupError("time must be HH:MM")
        cfg["interval_h"] = max(1, min(168, int(cfg["interval_h"])))
        cfg["keep"] = max(1, min(1000, int(cfg["keep"])))
        if cfg["encrypt"] and not cfg["passphrase"]:
            raise BackupError("encryption needs a passphrase")
        if cfg["passphrase"] and len(cfg["passphrase"]) < 10:
            raise BackupError("passphrase must be at least 10 characters")
        db.set_setting("backup", cfg)
        return self.public_config()

    # ------------------------------------------------------------------ lifecycle
    async def startup(self) -> None:
        await asyncio.to_thread(self.ensure_key)
        self._task = asyncio.create_task(self._scheduler())

    async def shutdown(self) -> None:
        if self._task:
            self._task.cancel()

    def ensure_key(self) -> None:
        settings.SSH_DIR.mkdir(parents=True, exist_ok=True)
        settings.SSH_DIR.chmod(0o700)
        if not KEY().exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(KEY()),
                            "-C", f"streamcaster@{socket.gethostname()}"], check=True)
        KNOWN().touch(exist_ok=True)

    def public_key(self) -> str:
        self.ensure_key()
        return Path(str(KEY()) + ".pub").read_text().strip()

    # ------------------------------------------------------------------ ssh helpers
    def _target(self, cfg: dict) -> str:
        if not (cfg["host"] and cfg["user"]):
            raise BackupError("set the backup host and user first")
        # re-checked on every use: the settings may come from a restored database
        if not valid_ssh_host(cfg["host"]) or not valid_ssh_user(cfg["user"]):
            raise BackupError("invalid backup host or user — re-enter them in Settings")
        if not 1 <= int(cfg["port"]) <= 65535:
            raise BackupError("invalid backup port")
        return f"{cfg['user']}@{cfg['host']}"

    def _ssh(self, cfg: dict, remote_cmd: str) -> list[str]:
        common = ["-p", str(cfg["port"]), "-o", "StrictHostKeyChecking=yes",
                  "-o", f"UserKnownHostsFile={KNOWN()}",
                  "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
        if cfg.get("auth") == "password":
            # Password via OpenSSH's askpass hook (see _ssh_env): never on the command line.
            auth = ["-o", "BatchMode=no", "-o", "PubkeyAuthentication=no",
                    "-o", "PreferredAuthentications=password,keyboard-interactive",
                    "-o", "NumberOfPasswordPrompts=1"]
        else:
            auth = ["-i", str(KEY()), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes"]
        # "--" ends option parsing: the target can never be read as an ssh option
        return [settings.SSH, *common, *auth, "--", self._target(cfg), remote_cmd]

    def _ssh_env(self, cfg: dict) -> Optional[dict]:
        """Environment for ssh: in password mode, an askpass helper that prints the password
        from an environment variable (visible only to this process tree, not in `ps`)."""
        if cfg.get("auth") != "password":
            return None
        ap = ASKPASS()
        if not ap.exists():
            settings.SSH_DIR.mkdir(parents=True, exist_ok=True)
            ap.write_text('#!/bin/sh\nprintf \'%s\\n\' "$SC_SSH_PASSWORD"\n')
            ap.chmod(0o700)
        env = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
        env.update(SSH_ASKPASS=str(ap), SSH_ASKPASS_REQUIRE="force", SC_SSH_PASSWORD=cfg["password"])
        return env

    @staticmethod
    def _rpath(cfg: dict, name: str = "") -> str:
        p = cfg["path"].rstrip("/")
        return shlex.quote(f"{p}/{name}" if name else p)

    @staticmethod
    def _explain(err: str) -> str:
        e = err.strip()
        if "Host key verification failed" in e or "No ED25519 host key is known" in e or "host key for" in e.lower():
            return "host key not trusted yet (or it changed) — use “Check host key” and confirm the fingerprint"
        if "Permission denied" in e:
            return ("permission denied — wrong user/password, or the backup host doesn't allow password login, "
                    "or (key mode) this server's public key is not in ~/.ssh/authorized_keys on the backup host")
        if "Connection refused" in e or "timed out" in e or "No route" in e or "Could not resolve" in e:
            return f"cannot reach the backup host: {e.splitlines()[-1] if e else ''}"
        return e.splitlines()[-1] if e else "ssh failed"

    async def _run_ssh(self, cfg: dict, remote_cmd: str, timeout: float = 30) -> str:
        p = await asyncio.create_subprocess_exec(
            *self._ssh(cfg, remote_cmd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL, env=self._ssh_env(cfg), start_new_session=True)
        try:
            out, err = await asyncio.wait_for(p.communicate(), timeout)
        except asyncio.TimeoutError:
            p.kill()
            raise BackupError("ssh timed out")
        if p.returncode != 0:
            raise BackupError(self._explain(err.decode(errors="replace")))
        return out.decode(errors="replace")

    async def keyscan(self, cfg: Optional[dict] = None) -> dict:
        cfg = cfg or self.config()
        self._target(cfg)
        p = await asyncio.create_subprocess_exec(
            "ssh-keyscan", "-T", "10", "-p", str(int(cfg["port"])), "--", cfg["host"],
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(p.communicate(), 20)
        lines = [l for l in out.decode().splitlines() if l and not l.startswith("#")]
        if not lines:
            raise BackupError(f"no SSH host keys received from {cfg['host']}:{cfg['port']}")
        keys = []
        for line in lines:
            fp = subprocess.run(["ssh-keygen", "-lf", "-"], input=line, capture_output=True, text=True)
            parts = fp.stdout.split()
            keys.append({"line": line, "type": line.split()[1],
                         "fingerprint": parts[1] if len(parts) > 1 else "?"})
        known = KNOWN().read_text() if KNOWN().exists() else ""
        trusted = all(k["line"].split(" ", 1)[1] in known for k in keys)
        return {"host": cfg["host"], "port": cfg["port"], "keys": keys, "trusted": trusted}

    async def trust(self, lines: list[str]) -> None:
        cfg = self.config()
        self._target(cfg)
        hostspec = cfg["host"] if int(cfg["port"]) == 22 else f"[{cfg['host']}]:{cfg['port']}"
        if not lines or len(lines) > 20:
            raise BackupError("expected 1-20 host key lines")
        for l in lines:
            # exactly "<host> <key-type> <base64>": no options/markers (@cert-authority, @revoked),
            # no extra lines smuggled in
            parts = l.split(" ")
            if ("\n" in l or "\r" in l or len(parts) != 3 or parts[0] != hostspec
                    or not re.fullmatch(r"(ssh|ecdsa|sk)-[A-Za-z0-9@.\-]+", parts[1])
                    or not re.fullmatch(r"[A-Za-z0-9+/]+={0,3}", parts[2])):
                raise BackupError("host key does not belong to the configured backup host")
        self.ensure_key()
        subprocess.run(["ssh-keygen", "-R", hostspec, "-f", str(KNOWN())], capture_output=True)
        with open(KNOWN(), "a") as f:
            f.write("\n".join(lines) + "\n")
        Path(str(KNOWN()) + ".old").unlink(missing_ok=True)

    async def test(self) -> dict:
        cfg = self.config()
        p = self._rpath(cfg)
        out = await self._run_ssh(cfg, f"mkdir -p {p} && test -w {p} && df -Pk {p} | tail -1")
        cols = out.split()
        free = int(cols[3]) * 1024 if len(cols) >= 4 and cols[3].isdigit() else None
        return {"ok": True, "free_bytes": free, "path": cfg["path"]}

    async def list_remote(self) -> list[dict]:
        cfg = self.config()
        p = self._rpath(cfg)
        out = await self._run_ssh(
            cfg, f"cd {p} 2>/dev/null || exit 0; for f in streamcaster-*; do "
                 "[ -f \"$f\" ] && printf '%s\\t%s\\n' \"$f\" \"$(wc -c < \"$f\")\"; done", timeout=60)
        items = []
        for line in out.splitlines():
            name, _, size = line.partition("\t")
            if not NAME_RE.fullmatch(name):
                continue
            m = re.search(r"-(\d{8})-(\d{6})\.tar", name)
            when = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").isoformat() if m else None
            items.append({"name": name, "size": int(size.strip() or 0), "created": when,
                          "encrypted": name.endswith(".enc"), "media": ".tar.gz" not in name})
        return sorted(items, key=lambda x: x["name"], reverse=True)

    # ------------------------------------------------------------------ jobs
    def _new_job(self, op: str) -> dict:
        if self.job and not self.job.get("finished"):
            raise BackupError(f"a {self.job['op']} is already running")
        self.job = {"op": op, "phase": "starting", "bytes": 0, "total": 0, "started": time.time(),
                    "finished": None, "ok": None, "message": ""}
        return self.job

    def _finish(self, job: dict, ok: bool, message: str, trigger: str = "manual") -> None:
        job.update(finished=time.time(), ok=ok, message=message, phase="done" if ok else "failed")
        hist = db.get_setting("backup_history", []) or []
        hist.insert(0, {"op": job["op"], "ok": ok, "message": message, "bytes": job["bytes"],
                        "started": job["started"], "finished": job["finished"], "trigger": trigger})
        db.set_setting("backup_history", hist[:50])
        (log.info if ok else log.warning)("%s %s: %s", job["op"], "ok" if ok else "FAILED", message)

    def status(self) -> dict:
        return {"job": self.job, "history": db.get_setting("backup_history", []) or [],
                "last_auto": db.get_setting("backup_last_auto", None)}

    # ---- archive writer (runs in a thread) -------------------------------------
    def _media_files(self) -> list[Path]:
        out = []
        for root, dirs, files in os.walk(settings.MEDIA_ROOT):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if not f.startswith(".") and not f.endswith(".part"):
                    out.append(Path(root) / f)
        return out

    def _write_archive(self, fileobj, job: dict, include_media: bool, include_certs: bool) -> dict:
        tmp = Path(tempfile.mkdtemp(prefix="sc-backup-", dir=settings.DB_PATH.parent))
        try:
            job["phase"] = "snapshotting configuration"
            db.snapshot(tmp / "streamcaster.db")
            media = self._media_files() if include_media else []
            certs = [p for p in (settings.TLS_CERT, settings.TLS_KEY) if include_certs and p.is_file()]
            sshf = [p for p in (KEY(), Path(str(KEY()) + ".pub"), KNOWN()) if p.is_file()]
            job["total"] = (sum(p.stat().st_size for p in media) + (tmp / "streamcaster.db").stat().st_size
                            + sum(p.stat().st_size for p in certs))
            manifest = {
                "app": "streamcaster", "format": FORMAT, "host": socket.gethostname(),
                "created": datetime.now().astimezone().isoformat(),
                "contents": {"config": True, "certs": bool(certs), "ssh": bool(sshf), "media": include_media},
                "streams": len(db.list_streams()), "restreams": len(db.list_restreams()),
                "media_files": len(media), "media_bytes": sum(p.stat().st_size for p in media),
            }
            mode = "w|" if include_media else "w|gz"      # TS media doesn't compress; don't burn CPU on it
            with tarfile.open(fileobj=fileobj, mode=mode, bufsize=1024 * 1024) as tar:
                def add_bytes(name: str, data: bytes) -> None:
                    ti = tarfile.TarInfo(name)
                    ti.size, ti.mtime, ti.mode = len(data), int(time.time()), 0o600
                    tar.addfile(ti, io.BytesIO(data))
                add_bytes("manifest.json", json.dumps(manifest, indent=2).encode())
                tar.add(tmp / "streamcaster.db", "config/streamcaster.db")
                for p in certs:
                    tar.add(p, f"certs/{'cert.pem' if p == settings.TLS_CERT else 'key.pem'}")
                for p in sshf:
                    tar.add(p, f"ssh/{p.name}")
                job["phase"] = f"sending media ({len(media)} files)" if media else "sending"
                for p in media:
                    tar.add(p, "media/" + str(p.relative_to(settings.MEDIA_ROOT)))
            return manifest
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _encryptor(self, passphrase: str, stdout, decrypt: bool = False) -> subprocess.Popen:
        env = {**os.environ, "SC_BACKUP_PASS": passphrase}
        args = ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-pass", "env:SC_BACKUP_PASS"]
        args += ["-d"] if decrypt else ["-salt"]
        return subprocess.Popen(args, stdin=subprocess.PIPE, stdout=stdout, stderr=subprocess.PIPE, env=env)

    # ---- backup to remote --------------------------------------------------------
    async def run_backup(self, trigger: str = "manual") -> dict:
        cfg = self.config()
        self._target(cfg)
        job = self._new_job("backup")
        asyncio.create_task(self._backup_job(cfg, job, trigger))
        return job

    async def _backup_job(self, cfg: dict, job: dict, trigger: str) -> None:
        try:
            async with self._lock:
                ts = datetime.now().strftime("%Y%m%d-%H%M%S")
                host = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname())
                name = (f"streamcaster-{host}-{ts}.tar" + ("" if cfg["include_media"] else ".gz")
                        + (".enc" if cfg["encrypt"] else ""))
                job["file"] = name
                p, part, final = self._rpath(cfg), self._rpath(cfg, f".{name}.part"), self._rpath(cfg, name)
                job["phase"] = "connecting"
                await self._run_ssh(cfg, f"mkdir -p {p}")
                sent = await asyncio.to_thread(self._send, cfg, job, f"cat > {part} && mv {part} {final}")
                job["phase"] = "verifying"
                remote = int((await self._run_ssh(cfg, f"wc -c < {final}")).strip() or -1)
                if remote != sent:
                    raise BackupError(f"size mismatch after upload ({remote} vs {sent} bytes)")
                pruned = await self._prune(cfg)
                self._finish(job, True, f"{name} ({sent / 1e6:.1f} MB)" + (f", pruned {pruned} old" if pruned else ""),
                             trigger)
        except Exception as e:  # noqa: BLE001
            self._finish(job, False, str(e) if isinstance(e, BackupError) else f"{type(e).__name__}: {e}", trigger)

    def _send(self, cfg: dict, job: dict, remote_cmd: str) -> int:
        ssh = subprocess.Popen(self._ssh(cfg, remote_cmd), env=self._ssh_env(cfg), start_new_session=True,
                               stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        enc = self._encryptor(cfg["passphrase"], ssh.stdin) if cfg["encrypt"] else None
        sink = enc.stdin if enc else ssh.stdin
        out_counter = {"bytes": 0}
        try:
            self._write_archive(_Counter(sink, job), job, cfg["include_media"], cfg["include_certs"])
        except BrokenPipeError:
            pass
        finally:
            try:
                sink.close()
            except BrokenPipeError:
                pass
            if enc:
                enc.wait()
                ssh.stdin.close()
        err = ssh.stderr.read().decode(errors="replace")
        rc = ssh.wait()
        if rc != 0:
            raise BackupError(self._explain(err))
        if enc and enc.returncode != 0:
            raise BackupError("encryption failed: " + enc.stderr.read().decode(errors="replace")[-200:])
        # bytes on the wire: plain archive size, or ciphertext (salt header + padded length)
        if enc:
            n = job["bytes"]
            return 16 + (n // 16 + 1) * 16
        return job["bytes"] + out_counter["bytes"]

    async def _prune(self, cfg: dict) -> int:
        items = await self.list_remote()
        old = items[cfg["keep"]:]
        if old:
            await self._run_ssh(cfg, "rm -f " + " ".join(self._rpath(cfg, i["name"]) for i in old))
        return len(old)

    async def delete_remote(self, name: str) -> None:
        if not NAME_RE.fullmatch(name):
            raise BackupError("invalid backup name")
        cfg = self.config()
        await self._run_ssh(cfg, f"rm -f {self._rpath(cfg, name)}")

    # ---- local download ------------------------------------------------------------
    def download_stream(self, include_media: bool, include_certs: bool):
        """Return (generator, filename) producing an unencrypted archive for the browser."""
        job = {"bytes": 0, "phase": "", "total": 0}
        r, w = os.pipe()

        def writer():
            with os.fdopen(w, "wb", buffering=1024 * 1024) as f:
                try:
                    self._write_archive(_Counter(f, job), job, include_media, include_certs)
                except BrokenPipeError:
                    pass
        threading.Thread(target=writer, daemon=True).start()

        async def gen():
            with os.fdopen(r, "rb", buffering=0) as f:
                while True:
                    chunk = await asyncio.to_thread(f.read, 1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        host = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname())
        return gen(), f"streamcaster-{host}-{ts}.tar" + ("" if include_media else ".gz")

    # ---- restore ------------------------------------------------------------------
    async def restore_remote(self, name: str, parts: set[str], passphrase: str = "") -> dict:
        if not NAME_RE.fullmatch(name):
            raise BackupError("invalid backup name")
        cfg = self.config()
        self._target(cfg)
        if name.endswith(".enc") and not (passphrase or cfg["passphrase"]):
            raise BackupError("this backup is encrypted — enter its passphrase")
        job = self._new_job("restore")
        job["file"] = name
        cmd = (self._ssh(cfg, f"cat {self._rpath(cfg, name)}"), self._ssh_env(cfg))
        asyncio.create_task(self._restore_job(job, cmd, None, name.endswith(".enc"),
                                              passphrase or cfg["passphrase"], parts))
        return job

    async def restore_file(self, path: Path, display: str, parts: set[str], passphrase: str) -> dict:
        job = self._new_job("restore")
        job["file"] = display
        enc = display.endswith(".enc")
        if enc and not passphrase:
            path.unlink(missing_ok=True)
            self.job["finished"] = time.time()
            raise BackupError("this backup is encrypted — enter its passphrase")
        asyncio.create_task(self._restore_job(job, None, path, enc, passphrase, parts, cleanup=path))
        return job

    async def _restore_job(self, job: dict, cmd: Optional[list], path: Optional[Path], encrypted: bool,
                           passphrase: str, parts: set[str], cleanup: Optional[Path] = None) -> None:
        stage = Path(tempfile.mkdtemp(prefix="sc-restore-", dir=settings.DB_PATH.parent))
        media_stage = settings.MEDIA_ROOT / ".restore-tmp"
        try:
            async with self._lock:
                job["phase"] = "downloading and unpacking" if cmd else "unpacking"
                manifest = await asyncio.to_thread(self._extract, job, cmd, path, encrypted, passphrase,
                                                   parts, stage, media_stage)
                job["manifest"] = manifest
                job["phase"] = "applying"
                summary = await self._apply(stage, media_stage, parts, manifest)
                self._finish(job, True, summary)
        except Exception as e:  # noqa: BLE001
            self._finish(job, False, str(e) if isinstance(e, BackupError) else f"{type(e).__name__}: {e}")
        finally:
            shutil.rmtree(stage, ignore_errors=True)
            shutil.rmtree(media_stage, ignore_errors=True)
            if cleanup:
                cleanup.unlink(missing_ok=True)

    def _extract(self, job, cmd, path, encrypted, passphrase, parts, stage: Path, media_stage: Path) -> dict:
        procs = []
        if cmd:
            args, env = cmd
            src = subprocess.Popen(args, env=env, start_new_session=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
            procs.append(src)
            stream = src.stdout
        else:
            stream = open(path, "rb")
        if encrypted:
            dec = subprocess.Popen(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
                                    "-pass", "env:SC_BACKUP_PASS"], stdin=stream, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env={**os.environ, "SC_BACKUP_PASS": passphrase})
            procs.append(dec)
            # Drop our copy of the upstream pipe so the producer sees EPIPE if openssl dies.
            if cmd:
                src.stdout.close()
            else:
                stream.close()
            stream = dec.stdout
        manifest = None
        early_stop = False
        failed = True
        try:
            with tarfile.open(fileobj=stream, mode="r|*", bufsize=1024 * 1024) as tar:
                for m in tar:
                    name = m.name
                    if ".." in Path(name).parts or name.startswith("/") or not (m.isfile() or m.isdir()):
                        continue
                    job["bytes"] += m.size
                    if name == "manifest.json":
                        manifest = json.loads(tar.extractfile(m).read())
                        if manifest.get("app") != "streamcaster" or manifest.get("format", 0) > FORMAT:
                            raise BackupError("not a StreamCaster backup, or from a newer version")
                        job["total"] = manifest.get("media_bytes", 0)
                        continue
                    if manifest is None:
                        raise BackupError("archive has no manifest — not a StreamCaster backup")
                    top = name.split("/", 1)[0]
                    if top == "media":
                        if "media" not in parts:
                            early_stop = True        # media is written last: nothing else follows
                            break
                        job["phase"] = "restoring media"
                        if m.isfile():
                            dest = media_stage / name.split("/", 1)[1]
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            with tar.extractfile(m) as fsrc, open(dest, "wb") as fdst:
                                shutil.copyfileobj(fsrc, fdst, 1024 * 1024)
                            os.utime(dest, (m.mtime, m.mtime))
                        continue
                    if not m.isfile():
                        continue
                    allowed = (name == "config/streamcaster.db" or name in ("certs/cert.pem", "certs/key.pem")
                               or (top == "ssh" and name.partition("/")[2] in SSH_RESTORE))
                    if not allowed:
                        continue
                    if (top == "config" and "config" in parts) or (top == "ssh" and "config" in parts) \
                            or (top == "certs" and "certs" in parts):
                        if m.isfile():
                            dest = stage / name
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            with tar.extractfile(m) as fsrc, open(dest, "wb") as fdst:
                                shutil.copyfileobj(fsrc, fdst)
            failed = False
        except tarfile.TarError as e:
            hint = " — wrong passphrase?" if encrypted else ""
            raise BackupError(f"archive could not be read{hint} ({e})")
        finally:
            stream.close()
            errs = []
            for p in procs:
                if (failed or early_stop) and p.poll() is None:
                    p.kill()             # never wait on a producer nobody is reading from
                p.wait()
                if p.returncode not in (0, None) and not (failed or early_stop):
                    errs.append(p.stderr.read().decode(errors="replace"))
        if errs:
            e = errs[-1]
            raise BackupError("wrong passphrase or corrupt backup" if "bad decrypt" in e
                              else self._explain(e))
        if manifest is None:
            raise BackupError("archive has no manifest — not a StreamCaster backup")
        return manifest

    async def _apply(self, stage: Path, media_stage: Path, parts: set[str], manifest: dict) -> str:
        done = []
        if "config" in parts:
            newdb = stage / "config" / "streamcaster.db"
            if not newdb.is_file():
                raise BackupError("backup contains no configuration")
            # local undo point
            undo = settings.DB_PATH.parent / f"pre-restore-{datetime.now():%Y%m%d-%H%M%S}.db"
            db.snapshot(undo)
            for old in sorted(settings.DB_PATH.parent.glob("pre-restore-*.db"))[:-3]:
                old.unlink(missing_ok=True)
            await self.stop_all()
            try:
                db.close()
                for suffix in ("-wal", "-shm"):
                    Path(str(settings.DB_PATH) + suffix).unlink(missing_ok=True)
                shutil.copyfile(newdb, settings.DB_PATH)
                sshd = stage / "ssh"
                if sshd.is_dir():
                    # only the backup key pair and known_hosts — never anything else (e.g. askpass.sh)
                    for name, mode in SSH_RESTORE.items():
                        f = sshd / name
                        if f.is_file() and not f.is_symlink():
                            shutil.copyfile(f, settings.SSH_DIR / name)
                            (settings.SSH_DIR / name).chmod(mode)
            finally:
                db.init()
                await self.start_all()
            done.append(f"configuration ({manifest.get('streams', '?')} playouts, "
                        f"{manifest.get('restreams', '?')} restreams; undo copy {undo.name})")
        if "certs" in parts and (stage / "certs").is_dir():
            for f, dest in (("cert.pem", settings.TLS_CERT), ("key.pem", settings.TLS_KEY)):
                if (stage / "certs" / f).is_file():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(stage / "certs" / f, dest)
            settings.TLS_KEY.chmod(0o600) if settings.TLS_KEY.exists() else None
            done.append("TLS certificate (takes effect after a container restart)")
        if "media" in parts and media_stage.is_dir():
            n = 0
            for root, _, files in os.walk(media_stage):
                for f in files:
                    src = Path(root) / f
                    dest = settings.MEDIA_ROOT / src.relative_to(media_stage)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(src, dest)
                    n += 1
            done.append(f"{n} media files")
        if not done:
            raise BackupError("nothing restored — the selected parts are not in this backup")
        return "restored " + ", ".join(done)

    # ------------------------------------------------------------------ scheduler
    async def _scheduler(self) -> None:
        while True:
            try:
                await asyncio.sleep(30)
                cfg = self.config()
                if cfg["schedule"] == "off" or not (cfg["host"] and cfg["user"]):
                    continue
                if self.job and not self.job.get("finished"):
                    continue
                last = db.get_setting("backup_last_auto", 0) or 0
                now = time.time()
                due = False
                if cfg["schedule"] == "interval":
                    due = now - last >= cfg["interval_h"] * 3600
                else:
                    hh, mm = map(int, cfg["time"].split(":"))
                    lt = time.localtime(now)
                    today_at = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
                    due = now >= today_at and last < today_at
                if due:
                    db.set_setting("backup_last_auto", now)
                    await self.run_backup(trigger="scheduled")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("backup scheduler")


backup = BackupManager()
