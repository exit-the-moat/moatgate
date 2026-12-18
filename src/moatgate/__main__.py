"""``python -m moatgate`` / ``moatgate``: run the control plane (one uvicorn worker, plan section 8)."""

from __future__ import annotations

import argparse
import os


def main() -> None:
    ap = argparse.ArgumentParser(prog="moatgate")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--data", default=None, help="data folder (default $MOATGATE_DATA or /data)")
    ap.add_argument("--fake", action="store_true", help="fake mode: no cards, fake runners (MOATGATE_FAKE=1)")
    a = ap.parse_args()
    if a.data:
        os.environ["MOATGATE_DATA"] = a.data
    if a.fake:
        os.environ["MOATGATE_FAKE"] = "1"
    import uvicorn

    from .app import create_app
    from .config import load_settings

    s = load_settings()
    if a.host:
        s.host = a.host
    if a.port:
        s.port = a.port
    uvicorn.run(
        create_app(s),
        host=s.host,
        port=s.port,
        workers=1,
        log_level=s.log_level.lower(),
        proxy_headers=True,
        forwarded_allow_ips=s.trusted_proxies or "127.0.0.1",
        timeout_graceful_shutdown=int(s.stop_timeout_s) + 30,
    )


if __name__ == "__main__":
    main()
