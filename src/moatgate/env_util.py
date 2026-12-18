"""Safe subprocess environment construction: explicit allowlist + secret-key stripping."""

from __future__ import annotations

import os
import re

# Explicit allowlist of safe OS, locale, proxy, Python/C++ runtime, and Tenstorrent runtime env vars.
ALLOWED_ENV_KEYS: frozenset[str] = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    # Windows essentials
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    # Python / native runtime / TLS certs / proxy
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "PYTHONPATH",
    "PYTHONHOME",
    "LD_LIBRARY_PATH",
    "LD_PRELOAD",
    "LIBRARY_PATH",
    "CPATH",
    "PKG_CONFIG_PATH",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    # ML / Tenstorrent non-secret runtime controls
    "HF_HOME",
    "HF_HUB_OFFLINE",
    "TRANSFORMERS_OFFLINE",
    "TORCH_HOME",
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "ARCH_NAME",
    "TT_METAL_HOME",
    "TT_METAL_RUNTIME_ROOT",
    "TT_ARCH_NAME",
    "TT_METAL_LOGGER_LEVEL",
    "TT_METAL_DPRINT_CORES",
    "TT_METAL_CACHE",
    "TT_MESH_GRAPH_DESC_PATH",
    "MESH_DEVICE",
    "WH_ARCH_YAML",
})

_SECRET_KEY_RE = re.compile(
    r"(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL|AUTH)",
    re.IGNORECASE,
)


def is_secret_env_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key))


def clean_subprocess_env(
    extra: dict[str, str] | None = None,
    *,
    extra_allow: tuple[str, ...] = (),
) -> dict[str, str]:
    """Build a sanitized environment for child processes using an explicit allowlist.

    Secrets in ``os.environ`` (``MOATGATE_ADMIN_PASSWORD``, ``HF_TOKEN``, ``*_PASSWORD``,
    ``*_API_KEY``, ``*_SECRET``, ``*_TOKEN``, etc.) are never inherited.
    """
    allow_upper = {k.upper() for k in ALLOWED_ENV_KEYS} | {k.upper() for k in extra_allow}
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku not in allow_upper:
            continue
        if is_secret_env_key(k):
            continue
        env[k] = v
    if extra:
        for k, v in extra.items():
            if v is not None:
                env[k] = str(v)
    return env
