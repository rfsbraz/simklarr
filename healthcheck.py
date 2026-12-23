"""Container healthcheck.

Requests /health on the local server and exits 0 when it answers 200. /health
reports scheduler state without requiring a session and without leaking
secrets. A 200 covers a running scheduler, an idle instance that has not
started sync yet, and the startup grace period while Plex is retried. A 503
means the scheduler is expected to run but is stopped after startup failure.
When SIMKLARR_ALLOWED_HOSTS (or the legacy PLEXYTRACK_ALLOWED_HOSTS) is set the Host header must match it, so the
first entry is sent as the Host.
"""

import os
import sys
import urllib.request

PORT = 5030


def check(port: int = PORT) -> int:
    headers = {}
    allowed = [
        h.strip()
        for h in (
            os.environ.get("SIMKLARR_ALLOWED_HOSTS")
            or os.environ.get("PLEXYTRACK_ALLOWED_HOSTS")
            or ""
        ).split(",")
        if h.strip()
    ]
    if allowed:
        headers["Host"] = allowed[0]
    request = urllib.request.Request(f"http://127.0.0.1:{port}/health", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return 0 if response.status == 200 else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(check())
