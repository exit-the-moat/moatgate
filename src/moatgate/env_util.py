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

ALLOWED_ENV_PREFIXES: tuple[str, ...] = (
    "MOATGATE_",
    "TT_",
    "TTNN_",
    "FLASH_",
    "Q4_",
    "Q38_",
    "LTX_",
    "H3_",
    "H3IMG_",
    "MM3_",
    "DRAMA3_",
    "SEEDVR2_",
    "QWEN38_",
    "QWEN4_",
    "QWEN_",
    "MUSE_",
    "INK_",
    "SERVE_",
    "DF2_",
    "PFL_",
    "QI21_",
    "H2_",
    "WHISPER_",
)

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
    strict: bool = False,
) -> dict[str, str]:
    """Build a sanitized environment for child processes using an explicit allowlist.

    When ``strict=False`` (default, for runners and quantizers), non-secret operator/plugin
    prefixes in ``ALLOWED_ENV_PREFIXES`` are also inherited. When ``strict=True`` (for git
    fetches, plugin builds, and fake smoke tests), only ``ALLOWED_ENV_KEYS`` + ``extra_allow``
    are inherited.

    Secrets in ``os.environ`` (``MOATGATE_ADMIN_PASSWORD``, ``HF_TOKEN``, ``*_PASSWORD``,
    ``*_API_KEY``, ``*_SECRET``, ``*_TOKEN``, ``*_CREDENTIAL``, ``*_AUTH``, ``*_PRIVATE_KEY``)
    are NEVER inherited regardless of prefix or strict mode.
    """
    allow_upper = {k.upper() for k in ALLOWED_ENV_KEYS} | {k.upper() for k in extra_allow}
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if is_secret_env_key(k):
            continue
        ku = k.upper()
        if ku in allow_upper or (not strict and ku.startswith(ALLOWED_ENV_PREFIXES)):
            env[k] = v
    if extra:
        for k, v in extra.items():
            if v is not None:
                env[k] = str(v)
    return env
