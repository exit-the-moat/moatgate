"""The signed plugin index (plan section 3b): fetch ``index.json`` + ``index.json.minisig``, verify, cache.

Sources: a local folder, ``file://`` or ``https://``. An index that doesn't verify against a configured public key is
refused (the last verified copy stays in use). Extra indexes (someone's own or private index) carry their own key and
are shown as "third-party index".
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx

from ..minisign import MinisignError, PublicKey, load_public_key, verify

log = logging.getLogger("moatgate.index")


@dataclass
class IndexSource:
    name: str
    url: str
    keys: list[PublicKey]
    official: bool = True


@dataclass
class IndexState:
    data: dict = field(default_factory=dict)
    checked: float | None = None
    verified_at: float | None = None
    error: str | None = None
    trusted_comment: str | None = None
    source: str = ""


def _read(url: str, name: str) -> bytes:
    u = urlparse(url)
    if u.scheme in ("http", "https"):
        r = httpx.get(url.rstrip("/") + "/" + name, timeout=30, follow_redirects=True)
        r.raise_for_status()
        return r.content
    if url.startswith("file://"):
        p = url[7:]
        base = Path(p[1:] if re.match(r"^/[A-Za-z]:", p) else p)
    else:
        base = Path(url)
    return (base / name).read_bytes()


def _signed_date(tc: str | None) -> str | None:
    m = re.search(r"\d{4}-\d{2}-\d{2}", tc or "")
    return m.group(0) if m else None


def load_keys(paths: list[Path]) -> list[PublicKey]:
    keys = []
    for p in paths:
        try:
            keys.append(load_public_key(Path(p).read_text(encoding="utf-8")))
        except (OSError, MinisignError) as e:
            log.warning("index key %s not usable: %s", p, e)
    # Built-in keys shipped with this release (moatgate/keys/*.pub): the official index key B36BBD3104EF4DD4.
    builtin = Path(__file__).resolve().parent.parent / "keys"
    for p in sorted(builtin.glob("*.pub")) if builtin.is_dir() else []:
        keys.append(load_public_key(p.read_text(encoding="utf-8")))
    return keys


class IndexClient:
    def __init__(self, cache_dir: Path, sources: list[IndexSource]):
        self.cache_dir = cache_dir
        self.sources = sources
        self.states: dict[str, IndexState] = {s.name: IndexState(source=s.url) for s in sources}
        for s in sources:  # last verified copy
            f = cache_dir / f"{s.name}.json"
            if f.is_file():
                st = self.states[s.name]
                cached = json.loads(f.read_text(encoding="utf-8"))
                st.data, st.verified_at, st.trusted_comment = cached["data"], cached["verified_at"], cached.get("tc")

    def refresh(self) -> dict[str, IndexState]:
        """Try each URL of a source in order; the first index that downloads and verifies wins. A mirror can't change
        what is accepted (the signature decides), and an index signed earlier than the cached one is refused
        (rollback protection via the date in the trusted comment)."""
        for s in self.sources:
            st = self.states[s.name]
            st.checked = time.time()
            urls = [u.strip() for u in s.url.split(",") if u.strip()]
            if not urls:
                st.error = "no index URL configured"
                continue
            if not s.keys:
                st.error = "MinisignError: no public key configured for this index"
                continue
            errors = []
            for url in urls:
                try:
                    raw = _read(url, "index.json")
                    sig = _read(url, "index.json.minisig").decode()
                    tc = verify(raw, sig, s.keys)
                    data = json.loads(raw)
                    if data.get("schema") != 1:
                        raise ValueError(f"unsupported index schema {data.get('schema')}")
                    if _signed_date(tc) and _signed_date(st.trusted_comment) and \
                            _signed_date(tc) < _signed_date(st.trusted_comment):
                        raise ValueError(f"index signed {_signed_date(tc)} is older than the cached one "
                                         f"({_signed_date(st.trusted_comment)}): refused (rollback)")
                except (OSError, httpx.HTTPError, MinisignError, ValueError) as e:
                    errors.append(f"{url}: {type(e).__name__}: {e}")
                    continue
                st.data, st.verified_at, st.error, st.trusted_comment = data, time.time(), None, tc
                st.source = url
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                (self.cache_dir / f"{s.name}.json").write_text(json.dumps(
                    {"data": data, "verified_at": st.verified_at, "tc": tc, "source": url}), encoding="utf-8")
                break
            else:
                st.error = " | ".join(errors)
                log.warning("index %s refused: %s", s.name, st.error)
        return self.states

    def entries(self) -> list[dict]:
        out = []
        for s in self.sources:
            for e in self.states[s.name].data.get("plugins", []):
                out.append({**e, "_index": s.name, "_third_party": not s.official})
        return out

    def entry(self, pid: str) -> dict | None:
        return next((e for e in self.entries() if e["id"] == pid), None)

    def releases(self) -> list[dict]:
        for s in self.sources:
            if s.official:
                return self.states[s.name].data.get("releases", [])
        return []

    def boards(self) -> dict:
        for s in self.sources:
            if s.official:
                return self.states[s.name].data.get("boards", {})
        return {}
