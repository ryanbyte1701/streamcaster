"""Container healthcheck: hits /healthz on whichever listener is enabled."""
import ssl
import sys
import urllib.request

from . import settings

if settings.HTTP_ENABLED:
    url, ctx = f"http://127.0.0.1:{settings.HTTP_PORT}/healthz", None
else:
    url, ctx = f"https://127.0.0.1:{settings.HTTPS_PORT}/healthz", ssl._create_unverified_context()

try:
    urllib.request.urlopen(url, timeout=4, context=ctx)
except Exception:  # noqa: BLE001
    sys.exit(1)
