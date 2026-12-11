"""Provenance metadata embedding (PNG tEXt, WAV RIFF LIST/INFO, JSON sidecar) and outputs registry."""

from __future__ import annotations

import hashlib
import json
import struct
import time
import zlib
from pathlib import Path
from typing import Any


def embed_png_provenance(data: bytes, meta: dict[str, Any]) -> bytes:
    """Inject PNG tEXt metadata chunks (ai_generated, model, Software, Moatgate-Provenance) before IEND."""
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data
    iend = data.rfind(b"IEND")
    if iend < 8:
        return data
    chunk_start = iend - 4
    if chunk_start < 8:
        return data

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    pairs = [
        ("ai_generated", str(bool(meta.get("ai_generated", True))).lower()),
        ("Software", "Moatgate"),
    ]
    if meta.get("model"):
        pairs.append(("model", str(meta["model"])[:200]))
    if meta.get("prompt"):
        pairs.append(("prompt", str(meta["prompt"])[:1000]))
    if meta.get("seed") is not None:
        pairs.append(("seed", str(meta["seed"])))
    pairs.append(("Moatgate-Provenance", json.dumps(meta, sort_keys=True, default=str)[:4000]))

    extra = b"".join(
        _chunk(b"tEXt", k.encode("latin-1", "replace") + b"\x00" + v.encode("latin-1", "replace"))
        for k, v in pairs
    )
    return data[:chunk_start] + extra + data[chunk_start:]


def embed_wav_provenance(data: bytes, meta: dict[str, Any]) -> bytes:
    """Append a standard RIFF LIST/INFO metadata chunk to a WAV file without altering audio frames."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return data

    def _sub(tag: bytes, text: str) -> bytes:
        b = text.encode("utf-8", "replace") + b"\x00"
        if len(b) % 2:
            b += b"\x00"
        return tag + struct.pack("<I", len(b)) + b

    subchunks = [
        _sub(b"ISFT", f"Moatgate ({meta.get('model', 'unknown')})"),
        _sub(b"ICMT", json.dumps(meta, sort_keys=True, default=str)[:2000]),
    ]
    if meta.get("prompt"):
        subchunks.append(_sub(b"INAM", str(meta["prompt"])[:256]))
    info_payload = b"INFO" + b"".join(subchunks)
    list_chunk = b"LIST" + struct.pack("<I", len(info_payload)) + info_payload
    out = data + list_chunk
    # Update total RIFF size field (bytes 4..8 = total_len - 8)
    new_size = struct.pack("<I", len(out) - 8)
    return out[:4] + new_size + out[8:]


def apply_provenance(path: Path, data: bytes, mime: str, meta: dict[str, Any]) -> bytes:
    """Embed inline metadata for PNG/WAV and write a ``<file>.meta.json`` sidecar alongside ``path``."""
    out = data
    if mime == "image/png" or path.suffix.lower() == ".png":
        out = embed_png_provenance(out, meta)
    elif mime in ("audio/wav", "audio/x-wav") or path.suffix.lower() == ".wav":
        out = embed_wav_provenance(out, meta)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(out)
    sidecar = path.with_name(path.name + ".meta.json")
    full_meta = {
        **meta,
        "sha256": hashlib.sha256(out).hexdigest(),
        "size_bytes": len(out),
        "mime": mime,
        "file": path.name,
    }
    sidecar.write_text(json.dumps(full_meta, indent=2, default=str), encoding="utf-8")
    return out


def record_output(db, *, out_id: str, kind: str, model: str, prompt: str, path: Path, mime: str,
                  metadata: dict[str, Any], principal: str | None = None,
                  poster_path: Path | None = None) -> None:
    """Insert or update an output record in the ``outputs`` gallery table."""
    size_bytes = path.stat().st_size if path.is_file() else 0
    now = time.time()
    db.execute(
        "INSERT OR REPLACE INTO outputs(id,kind,model,prompt,path,poster_path,mime,size_bytes,"
        "metadata_json,pinned,principal,created) VALUES(?,?,?,?,?,?,?,?,?,0,?,?)",
        (out_id, kind, model, prompt[:2000], str(path), str(poster_path) if poster_path else None,
         mime, size_bytes, json.dumps(metadata, default=str), principal, now),
    )
