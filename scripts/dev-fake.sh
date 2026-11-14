#!/usr/bin/env bash
# Run Drawbridge locally in fake mode (no cards) with the sibling plugin repos as local dev plugins and the
# drawbridge-index example (signed with the TEST key). Data goes to .data/ in this checkout.
#   scripts/dev-fake.sh            -> http://127.0.0.1:8090  (admin password: dev-admin-pw)
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
parent="$(dirname "$here")"
if command -v cygpath >/dev/null 2>&1; then here="$(cygpath -m "$here")"; parent="$(cygpath -m "$parent")"; fi
py="$here/.venv/bin/python"; [ -x "$py" ] || py="$here/.venv/Scripts/python"
sep=":"; case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) sep=";";; esac
export DRAWBRIDGE_FAKE=1
export DRAWBRIDGE_DATA="${DRAWBRIDGE_DATA:-$here/.data}"
export DRAWBRIDGE_ADMIN_PASSWORD="${DRAWBRIDGE_ADMIN_PASSWORD:-dev-admin-pw}"
export DRAWBRIDGE_FAKE_CARDS="${DRAWBRIDGE_FAKE_CARDS:-2}"
export DRAWBRIDGE_DEV_PLUGINS="${DRAWBRIDGE_DEV_PLUGINS:-$parent/drawbridge-plugin-qwen38-27b${sep}$parent/drawbridge-plugin-drama3${sep}$parent/drawbridge-plugin-whisper}"
export DRAWBRIDGE_FAKE_PLUGIN_SOURCES="${DRAWBRIDGE_FAKE_PLUGIN_SOURCES:-$parent}"
export DRAWBRIDGE_INDEX_URL="${DRAWBRIDGE_INDEX_URL:-$parent/drawbridge-index/examples/local}"
export DRAWBRIDGE_INDEX_PUBKEYS="${DRAWBRIDGE_INDEX_PUBKEYS:-$parent/drawbridge-index/examples/local/test-index.pub}"
exec "$py" -m drawbridge --port "${DRAWBRIDGE_PORT:-8090}" "$@"
