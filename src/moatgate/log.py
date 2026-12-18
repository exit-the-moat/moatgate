"""Logging setup with a redaction filter: API keys, tokens, passwords, and secrets never reach a log line."""

from __future__ import annotations

import logging
import re
import traceback

_PATTERNS: tuple[tuple[re.Pattern[str], object], ...] = (
    # Moatgate API keys: preserve prefix + 8-hex key id, redact secret
    (re.compile(r"(sk-mg-[0-9a-f]{8}-)[A-Za-z0-9_\-]+"), lambda m: m.group(1) + "<redacted>"),
    # Hugging Face tokens
    (re.compile(r"\bhf_[A-Za-z0-9]{8,}"), lambda _m: "hf_<redacted>"),
    # Bearer tokens / Authorization headers
    (re.compile(r"(?i)\b(Bearer\s+)([^\s\"',;]+)"), lambda m: m.group(1) + "<redacted>"),
    # otpauth:// TOTP provisioning secret query parameter
    (re.compile(r"(?i)(otpauth://[^\s\"']*?[?&]secret=)([^&\s\"']+)"), lambda m: m.group(1) + "<redacted>"),
    # JSON / key=value secrets (password, client_secret, totp_secret, totp_code, recovery_code, x-api-key, api_key)
    (
        re.compile(
            r'(?i)(["\']?(?:password|passwd|client_secret|totp_secret|totp_code|recovery_code|'
            r'x-api-key|api_key|apikey|secret_hash|MOATGATE_ADMIN_PASSWORD|HF_TOKEN)["\']?\s*[:=]\s*)'
            r'(?:"[^"]*"|\'[^\']*\'|[^\s,}&;]+)'
        ),
        lambda m: m.group(1) + '"<redacted>"',
    ),
)


def redact(s: str) -> str:
    out = s
    for pat, repl in _PATTERNS:
        out = pat.sub(repl, out)  # type: ignore[arg-type]
    return out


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
        if record.exc_info:
            tb = "".join(traceback.format_exception(*record.exc_info))
            red_tb = redact(tb)
            if red_tb != tb:
                record.exc_text = red_tb.rstrip("\n")
                record.exc_info = None
        elif record.exc_text:
            red_tb = redact(record.exc_text)
            if red_tb != record.exc_text:
                record.exc_text = red_tb
        return True


def _attach_filter(logger_name: str, flt: RedactFilter) -> None:
    lg = logging.getLogger(logger_name)
    if not any(isinstance(f, RedactFilter) for f in lg.filters):
        lg.addFilter(flt)
    for h in lg.handlers:
        if not any(isinstance(f, RedactFilter) for f in h.filters):
            h.addFilter(flt)


def setup_logging(level: str = "INFO") -> logging.Logger:
    flt = RedactFilter()
    root = logging.getLogger("moatgate")
    if not root.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        h.addFilter(flt)
        root.addHandler(h)
    else:
        for h in root.handlers:
            if not any(isinstance(f, RedactFilter) for f in h.filters):
                h.addFilter(flt)
    root.setLevel(level.upper())
    root.propagate = False
    for ext in ("uvicorn.access", "uvicorn.error", "httpx", "httpcore"):
        _attach_filter(ext, flt)
    return root
