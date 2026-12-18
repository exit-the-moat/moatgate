"""The signed plugin index (plan section 3b): fetch ``index.json`` + ``index.json.minisig``, verify, cache.

Sources: a local folder, ``file://`` or ``https://``. An index that doesn't verify against a configured public key is
refused (the last verified copy stays in use). Extra indexes (someone's own or private index) carry their own key and
are shown as "third-party index".
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from ..minisign import MinisignError, PublicKey, load_public_key, verify

log = logging.getLogger("moatgate.index")

INDEX_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
MAX_INDEX_BYTES = 10 * 1024 * 1024  # 10 MiB cap on index.json / index.json.minisig
MAX_INDEX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _is_disallowed_host(host: str | None) -> bool:
    if not host:
        return True
    h = host.strip().lower().rstrip(".")
    if h in ("localhost", "localhost.localdomain") or h.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_index_name(name: str, *, allow_official: bool = False) -> str:
    if not isinstance(name, str) or not INDEX_NAME_RE.match(name):
        raise ValueError("index name must match ^[a-z0-9][a-z0-9-]{1,40}$")
    if not allow_official and name == "official":
        raise ValueError("index name 'official' is reserved")
    return name


def validate_index_url(url: str, *, allow_insecure: bool = False, single: bool = False) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("index url is required")
    parts = [url.strip()] if single else [u.strip() for u in url.split(",") if u.strip()]
    if not parts or not parts[0]:
        raise ValueError("index url is required")
    for part in parts:
        u = urlparse(part)
        if u.scheme == "https" and u.netloc:
            if not allow_insecure and _is_disallowed_host(u.hostname):
                raise ValueError(f"index url '{part}' points to a disallowed internal host")
            continue
        if allow_insecure and (u.scheme in ("http", "file") or (not u.scheme and Path(part).is_dir())):
            continue
        raise ValueError(f"index url '{part}' must use https://")
    return url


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
    raw_sha256: str | None = None


def _read(url: str, name: str) -> bytes:
    u = urlparse(url)
    if u.scheme in ("http", "https"):
        allow_insecure_env = os.environ.get("MOATGATE_ALLOW_INSECURE_INDEX", "").strip().lower() in ("1", "true", "yes")
        target = url.rstrip("/") + "/" + name
        initial_scheme = u.scheme
        hops = 0
        while True:
            chunks: list[bytes] = []
            total = 0
            with httpx.stream("GET", target, timeout=30, follow_redirects=False) as r:
                if r.status_code in _REDIRECT_STATUSES:
                    if hops >= MAX_INDEX_REDIRECTS:
                        raise ValueError(f"index fetch for '{name}' exceeded {MAX_INDEX_REDIRECTS} redirects")
                    loc = r.headers.get("location")
                    if not loc or not loc.strip():
                        raise ValueError(f"index redirect for '{name}' missing Location header")
                    next_url = urljoin(target, loc.strip())
                    nu = urlparse(next_url)
                    if nu.scheme not in ("http", "https"):
                        raise ValueError(f"index redirect target '{next_url}' must use https://")
                    if initial_scheme == "https" and nu.scheme != "https":
                        raise ValueError(f"index redirect downgrade refused: '{next_url}' must use https://")
                    validate_index_url(
                        next_url,
                        allow_insecure=(allow_insecure_env and initial_scheme == "http"),
                        single=True,
                    )
                    target = next_url
                    hops += 1
                    continue
                r.raise_for_status()
                for chunk in r.iter_bytes():
                    total += len(chunk)
                    if total > MAX_INDEX_BYTES:
                        raise ValueError(f"index file '{name}' exceeds {MAX_INDEX_BYTES} byte limit")
                    chunks.append(chunk)
            return b"".join(chunks)
    if url.startswith("file://"):
        p = url[7:]
        base = Path(p[1:] if re.match(r"^/[A-Za-z]:", p) else p)
    else:
        base = Path(url)
    fp = base / name
    if fp.stat().st_size > MAX_INDEX_BYTES:
        raise ValueError(f"index file '{name}' exceeds {MAX_INDEX_BYTES} byte limit")
    return fp.read_bytes()


_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_UNIX_TS_RE = re.compile(r"\btimestamp:(\d+)\b")


def _signed_timestamp(tc: str | None) -> tuple[float, str] | None:
    """Parse a trusted-comment timestamp: full ISO-8601 UTC, legacy YYYY-MM-DD, or minisign timestamp:<int>."""
    s = tc or ""
    m = _ISO_TS_RE.search(s)
    if m:
        raw = m.group(0)
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp(), raw
        except ValueError:
            return None
    m = _DATE_RE.search(s)
    if m:
        raw = m.group(0)
        try:
            dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return dt.timestamp(), raw
        except ValueError:
            return None
    m = _UNIX_TS_RE.search(s)
    if m:
        return float(int(m.group(1))), m.group(0)
    return None


def _signed_date(tc: str | None) -> str | None:
    parsed = _signed_timestamp(tc)
    return parsed[1] if parsed else None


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
        valid_sources: list[IndexSource] = []
        for s in sources:
            try:
                validate_index_name(s.name, allow_official=s.official)
            except ValueError as e:
                log.warning("ignoring index source with invalid name %r: %s", s.name, e)
                continue
            valid_sources.append(s)
        self.sources = valid_sources
        self.states: dict[str, IndexState] = {s.name: IndexState(source=s.url) for s in valid_sources}
        root = cache_dir.resolve()
        for s in valid_sources:  # last verified copy (must pass minisign signature verification on load)
            f = (cache_dir / f"{s.name}.json").resolve()
            sig_f = (cache_dir / f"{s.name}.json.minisig").resolve()
            meta_f = (cache_dir / f"{s.name}.meta.json").resolve()
            if not f.is_relative_to(root) or not sig_f.is_relative_to(root):
                continue
            if f.is_file():
                st = self.states[s.name]
                try:
                    if not s.keys:
                        raise MinisignError("no public key configured for cached index")
                    if not sig_f.is_file():
                        raise MinisignError("cached index signature (.minisig) missing")
                    if f.stat().st_size > MAX_INDEX_BYTES or sig_f.stat().st_size > MAX_INDEX_BYTES:
                        raise ValueError("cached index exceeds size limit")
                    raw = f.read_bytes()
                    sig = sig_f.read_text(encoding="utf-8")
                    tc = verify(raw, sig, s.keys)
                    if _signed_timestamp(tc) is None:
                        raise ValueError("cached index signature missing timestamp in trusted comment")
                    data = json.loads(raw)
                    if not isinstance(data, dict) or data.get("schema") != 1:
                        raise ValueError("invalid cached index payload or schema")
                    verified_at = f.stat().st_mtime
                    if meta_f.is_relative_to(root) and meta_f.is_file():
                        try:
                            meta = json.loads(meta_f.read_text(encoding="utf-8"))
                            if isinstance(meta, dict):
                                if isinstance(meta.get("verified_at"), (int, float)):
                                    verified_at = float(meta["verified_at"])
                                if isinstance(meta.get("source"), str) and meta["source"]:
                                    st.source = meta["source"]
                        except (OSError, ValueError, TypeError):
                            pass
                    st.data, st.verified_at, st.trusted_comment = data, verified_at, tc
                    st.raw_sha256 = hashlib.sha256(raw).hexdigest()
                except (OSError, MinisignError, ValueError, TypeError, KeyError) as e:
                    log.warning("ignoring untrusted or corrupt cached index %s: %s", f, e)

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
                    new_ts = _signed_timestamp(tc)
                    if new_ts is None:
                        raise ValueError("index signature trusted comment missing timestamp: refused")
                    data = json.loads(raw)
                    if data.get("schema") != 1:
                        raise ValueError(f"unsupported index schema {data.get('schema')}")
                    raw_hash = hashlib.sha256(raw).hexdigest()
                    old_ts = _signed_timestamp(st.trusted_comment) if st.trusted_comment else None
                    if old_ts is not None:
                        if new_ts[0] < old_ts[0]:
                            raise ValueError(
                                f"index signed {new_ts[1]} is older than the cached one "
                                f"({old_ts[1]}): refused (rollback)"
                            )
                        if new_ts[0] == old_ts[0] and st.raw_sha256 is not None and raw_hash != st.raw_sha256:
                            raise ValueError(
                                f"index signed {new_ts[1]} has same timestamp as cached ({old_ts[1]}) "
                                f"with different content: refused (rollback)"
                            )
                except (OSError, httpx.HTTPError, MinisignError, ValueError) as e:
                    errors.append(f"{url}: {type(e).__name__}: {e}")
                    continue
                st.data, st.verified_at, st.error, st.trusted_comment = data, time.time(), None, tc
                st.raw_sha256 = raw_hash
                st.source = url
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                cache_root = self.cache_dir.resolve()
                cache_path = (self.cache_dir / f"{s.name}.json").resolve()
                sig_path = (self.cache_dir / f"{s.name}.json.minisig").resolve()
                meta_path = (self.cache_dir / f"{s.name}.meta.json").resolve()
                if not cache_path.is_relative_to(cache_root) or not sig_path.is_relative_to(cache_root):
                    raise ValueError(f"invalid cache path for index '{s.name}'")
                cache_path.write_bytes(raw)
                sig_path.write_text(sig, encoding="utf-8")
                if meta_path.is_relative_to(cache_root):
                    meta_path.write_text(json.dumps({"verified_at": st.verified_at, "source": url}), encoding="utf-8")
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
