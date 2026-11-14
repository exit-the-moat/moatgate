"""``python -m drawbridge`` / ``drawbridge``: run the control plane (one uvicorn worker, plan section 8)."""

from __future__ import annotations

import argparse
import os


def main() -> None:
    ap = argparse.ArgumentParser(prog="drawbridge")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--data", default=None, help="data folder (default $DRAWBRIDGE_DATA or /data)")
    ap.add_argument("--fake", action="store_true", help="fake mode: no cards, fake runners (DRAWBRIDGE_FAKE=1)")
    a = ap.parse_args()
    if a.data:
        os.environ["DRAWBRIDGE_DATA"] = a.data
    if a.fake:
        os.environ["DRAWBRIDGE_FAKE"] = "1"
    import uvicorn

    from .app import create_app
    from .config import load_settings

    s = load_settings()
    if a.host:
        s.host = a.host
    if a.port:
        s.port = a.port
    uvicorn.run(create_app(s), host=s.host, port=s.port, workers=1, log_level=s.log_level.lower(),
                timeout_graceful_shutdown=int(s.stop_timeout_s) + 30)


if __name__ == "__main__":
    main()
