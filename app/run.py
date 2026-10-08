"""Entry point: serves the app over HTTP, HTTPS, or both from one process.

Both listeners share the same app instance, so stream supervision runs exactly once.
If HTTPS is enabled and no certificate exists at TLS_CERT/TLS_KEY, a self-signed one
is generated (covering the hostname and every host IPv4 address).
"""
import asyncio
import contextlib
import logging
import os
import signal
import socket
import subprocess
import sys

import uvicorn

from . import metrics, privdrop, settings

log = logging.getLogger("streamcaster.run")


class _Server(uvicorn.Server):
    """uvicorn server that leaves signal handling to us (two servers, one shutdown)."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def ensure_cert() -> None:
    cert, key = settings.TLS_CERT, settings.TLS_KEY
    if cert.is_file() and key.is_file():
        log.info("HTTPS: using certificate %s", cert)
        return
    if cert.exists() != key.exists():
        sys.exit(f"HTTPS: found only one of {cert} / {key}; provide both or neither")
    try:
        cert.parent.mkdir(parents=True, exist_ok=True)
        key.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        sys.exit(f"HTTPS: cannot create {cert.parent}: {e}")
    for d in {cert.parent, key.parent}:
        if not os.access(d, os.W_OK):
            sys.exit(f"HTTPS: no certificate yet and {d} is not writable by uid {os.geteuid()} — "
                     f"put cert.pem/key.pem there, or make the folder writable (PUID/PGID)")
    host = socket.gethostname()
    san = [f"DNS:{host}", "DNS:localhost"] + [f"IP:{i['ip']}" for i in metrics.interfaces()]
    log.warning("HTTPS: no certificate found, generating a self-signed one (%s)", ", ".join(san))
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
         "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={host}",
         "-addext", "subjectAltName=" + ",".join(san)],
        check=True, capture_output=True,
    )
    key.chmod(0o600)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    privdrop.drop()             # root -> PUID/PGID before anything else touches files or sockets
    if not (settings.HTTP_ENABLED or settings.HTTPS_ENABLED):
        sys.exit("Both HTTP_ENABLED and HTTPS_ENABLED are false — nothing to serve")

    servers: list[uvicorn.Server] = []
    common = dict(app="app.main:app", host=settings.HTTP_HOST, access_log=False, proxy_headers=True,
                  ws_ping_interval=20)
    if settings.HTTPS_ENABLED:
        ensure_cert()
        servers.append(_Server(uvicorn.Config(
            **common, port=settings.HTTPS_PORT, lifespan="on",
            ssl_certfile=str(settings.TLS_CERT), ssl_keyfile=str(settings.TLS_KEY))))
    if settings.HTTP_ENABLED:
        servers.append(_Server(uvicorn.Config(
            **common, port=settings.HTTP_PORT, lifespan="off" if servers else "on")))

    loop = asyncio.get_running_loop()

    def stop(*_):
        for s in servers:
            s.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)

    # Start the lifespan-owning server first so startup (DB, resume streams) finishes once.
    first = asyncio.create_task(servers[0].serve())
    while not servers[0].started and not first.done():
        await asyncio.sleep(0.05)
    rest = [asyncio.create_task(s.serve()) for s in servers[1:]]
    await asyncio.gather(first, *rest)


if __name__ == "__main__":
    asyncio.run(main())
