"""Start as root, fix ownership of the app's own folders, then drop to PUID/PGID for good.

Only the capabilities the app actually needs survive the switch:
  * CAP_SYS_TIME          when the container was given it (cap_add: SYS_TIME). Held but not used by the
                          app itself; handed to chronyd alone (as an ambient capability, raised in the
                          child just before exec — see sys_time_for_child) for NTP "Sync" mode.
  * CAP_NET_BIND_SERVICE  only when a web port below 1024 is configured (e.g. HTTPS_PORT=443).
Everything else (FFmpeg, ffprobe, the analyzer, ssh, srt-live-transmit) runs as an ordinary user
with no capabilities at all.
"""
import ctypes
import logging
import os
import pwd
import grp
from pathlib import Path

from . import settings

log = logging.getLogger("streamcaster.privdrop")

CAP_NET_BIND_SERVICE = 10
CAP_SYS_TIME = 25
PR_SET_KEEPCAPS = 8
PR_CAP_AMBIENT = 47
PR_CAP_AMBIENT_RAISE = 2
_CAP_V3 = 0x20080522
CHRONY_RUN = Path("/run/chrony")
_LIBC = ctypes.CDLL(None, use_errno=True)   # loaded once: never dlopen in a forked child


class _Hdr(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _Data(ctypes.Structure):
    _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32),
                ("inheritable", ctypes.c_uint32)]


def _bounding() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("CapBnd:"):
            return int(line.split()[1], 16)
    return 0


def _ensure_account(uid: int, gid: int) -> str:
    """ssh refuses to run for a uid without a passwd entry: add one if PUID/PGID are new."""
    try:
        grp.getgrgid(gid)
    except KeyError:
        with open("/etc/group", "a") as f:
            f.write(f"streamcaster:x:{gid}:\n")
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        name = "streamcaster" if not _name_taken("streamcaster") else f"sc{uid}"
        with open("/etc/passwd", "a") as f:
            f.write(f"{name}:x:{uid}:{gid}:StreamCaster:{settings.DB_PATH.parent}:/usr/sbin/nologin\n")
        return name


def _name_taken(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def _chown(path: Path, uid: int, gid: int) -> None:
    try:
        os.chown(path, uid, gid, follow_symlinks=False)
    except OSError as e:          # read-only mount, root-squashed NFS, ...
        log.warning("could not change owner of %s: %s", path, e)


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    if not root.exists():
        return
    _chown(root, uid, gid)
    if root.is_dir() and not root.is_symlink():
        for dirpath, dirs, files in os.walk(root):
            for n in dirs + files:
                try:
                    os.chown(os.path.join(dirpath, n), uid, gid, follow_symlinks=False)
                except OSError:
                    pass


def _chown_certs(uid: int, gid: int) -> None:
    """Only the certificate and key — plus their folder when it is dedicated to them (empty, or holding
    nothing but those files), so a self-signed pair can be generated there. Never a shared folder
    such as /etc/ssl or a mounted Let's Encrypt tree."""
    files = {settings.TLS_CERT, settings.TLS_KEY}
    for f in files:
        if f.is_file():
            _chown(f, uid, gid)
    for d in {f.parent for f in files}:
        try:
            if d.is_dir() and all(c in files for c in d.iterdir()):
                _chown(d, uid, gid)
        except OSError:
            pass


def drop() -> None:
    if os.geteuid() != 0:
        return
    uid, gid = settings.PUID, settings.PGID
    if uid == 0:
        log.warning("PUID=0: running everything as root (not recommended)")
        return

    name = _ensure_account(uid, gid)
    settings.ensure_dirs()
    CHRONY_RUN.mkdir(parents=True, exist_ok=True)
    # The app's own folders: config DB + SSH key + login, certificates, HLS/DASH output, chrony socket.
    for d in (settings.DB_PATH.parent, settings.OUTPUT_ROOT, CHRONY_RUN):
        _chown_tree(d, uid, gid)
    _chown_certs(uid, gid)
    try:
        CHRONY_RUN.chmod(0o750)
    except OSError:
        pass

    bnd = _bounding()
    want = []
    if bnd >> CAP_SYS_TIME & 1:
        want.append(CAP_SYS_TIME)
    low_port = ((settings.HTTP_ENABLED and settings.HTTP_PORT < 1024)
                or (settings.HTTPS_ENABLED and settings.HTTPS_PORT < 1024))
    if low_port:
        if bnd >> CAP_NET_BIND_SERVICE & 1:
            want.append(CAP_NET_BIND_SERVICE)
        else:
            log.error("a web port below 1024 needs cap_add: NET_BIND_SERVICE in docker-compose.yaml")

    if gid == 0:
        log.warning("PGID=0: the app keeps root-group file access; use a non-zero PGID")
    libc = _LIBC
    libc.prctl(PR_SET_KEEPCAPS, 1, 0, 0, 0)
    try:
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
    except PermissionError as e:
        raise SystemExit(f"cannot switch to uid {uid}/gid {gid} ({e}): add SETUID and SETGID to cap_add "
                         "in docker-compose.yaml, or set PUID=0 to run as root")
    perm = 0
    for c in want:
        perm |= 1 << c
    eff = perm & ~(1 << CAP_SYS_TIME)        # the app process itself never sets the clock
    inh = perm & (1 << CAP_SYS_TIME)         # lets sys_time_for_child() raise it for chronyd only
    hdr = _Hdr(_CAP_V3, 0)
    data = (_Data * 2)(_Data(eff, perm, inh), _Data(0, 0, 0))
    if libc.capset(ctypes.byref(hdr), data) != 0:
        log.error("capset failed (errno %d): NTP sync / low ports may not work", ctypes.get_errno())
    libc.prctl(PR_SET_KEEPCAPS, 0, 0, 0, 0)
    os.environ["HOME"] = str(settings.DB_PATH.parent)
    os.environ["USER"] = os.environ["LOGNAME"] = name
    os.umask(0o022)

    caps = ", ".join({CAP_SYS_TIME: "SYS_TIME", CAP_NET_BIND_SERVICE: "NET_BIND_SERVICE"}[c] for c in want)
    log.info("running as %s (uid %d, gid %d)%s", name, uid, gid, f", keeping {caps}" if caps else "")
    if not os.access(settings.MEDIA_ROOT, os.W_OK):
        log.warning("media folder %s is not writable by uid %d: browsing and playout work, but uploads, "
                    "new folders and deletes will fail. On the host run: sudo chown -R %d:%d <your media folder> "
                    "(or set PUID/PGID in docker-compose.yaml to the folder's owner)",
                    settings.MEDIA_ROOT, uid, uid, gid)


def sys_time_for_child() -> None:
    """preexec_fn for chronyd: make CAP_SYS_TIME ambient in the child so it survives exec.
    A no-op when the app runs as root or doesn't hold the capability."""
    if os.geteuid() == 0:
        return
    _LIBC.prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_RAISE, CAP_SYS_TIME, 0, 0)   # failure = monitor-like


def has_cap(cap: int) -> bool:
    """Capability in the permitted set (root: effective)."""
    key = "CapEff:" if os.geteuid() == 0 else "CapPrm:"
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(key):
                return bool(int(line.split()[1], 16) >> cap & 1)
    except OSError:
        pass
    return False
