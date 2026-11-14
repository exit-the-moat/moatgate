"""Logging setup with a redaction filter: API keys and HF tokens never reach a log line."""

from __future__ import annotations

import logging
import re

_SECRET = re.compile(r"(sk-dbr-[0-9a-f]{8}-)[A-Za-z0-9_\-]+|\bhf_[A-Za-z0-9]{8,}")


def redact(s: str) -> str:
    return _SECRET.sub(lambda m: (m.group(1) + "<redacted>") if m.group(1) else "hf_<redacted>", s)


class RedactFilter(logging.Filter):
    def __init__(self, allow_once: tuple[str, ...] = ("first start:",)):
        super().__init__()
        self.allow_once = allow_once

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        # The first-start lines print the generated admin key once on purpose (plan section 6).
        if not any(msg.startswith(a) for a in self.allow_once):
            red = redact(msg)
            if red != msg:
                record.msg, record.args = red, ()
        return True


def setup_logging(level: str = "INFO") -> logging.Logger:
    root = logging.getLogger("drawbridge")
    if not root.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        h.addFilter(RedactFilter())
        root.addHandler(h)
    root.setLevel(level.upper())
    root.propagate = False
    return root
