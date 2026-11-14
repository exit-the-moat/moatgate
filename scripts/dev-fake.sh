#!/usr/bin/env bash
# Run Moatgate locally in fake mode (no cards) with the sibling plugin repos as local dev plugins and the
signed index of the sibling moatgate-index repo. Data goes to .data/ in this checkout.
#   scripts/dev-fake.sh            -> http://127.0.0.1:8090  (admin password: dev-admin-pw)
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
parent="$(dirname "$here")"
if command -v cygpath >/dev/null 2>&1; then here="$(cygpath -m "$here")"; parent="$(cygpath -m "$parent")"; fi
py="$here/.venv/bin/python"; [ -x "$py" ] || py="$here/.venv/Scripts/python"
sep=":"; case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) sep=";";; esac
export MOATGATE_FAKE=1
export MOATGATE_DATA="${MOATGATE_DATA:-$here/.data}"
export MOATGATE_ADMIN_PASSWORD="${MOATGATE_ADMIN_PASSWORD:-dev-admin-pw}"
export MOATGATE_FAKE_CARDS="${MOATGATE_FAKE_CARDS:-2}"
# sibling checkouts: moatgate-* (current names), drawbridge-* (old folder names) as a fallback
sib() { if [ -d "$parent/moatgate-$1" ]; then echo "$parent/moatgate-$1"; else echo "$parent/drawbridge-$1"; fi; }
export MOATGATE_DEV_PLUGINS="${MOATGATE_DEV_PLUGINS:-$(sib plugin-qwen38-27b)${sep}$(sib plugin-drama3)${sep}$(sib plugin-whisper)}"
export MOATGATE_FAKE_PLUGIN_SOURCES="${MOATGATE_FAKE_PLUGIN_SOURCES:-$parent}"
export MOATGATE_INDEX_URL="${MOATGATE_INDEX_URL:-$(sib index)}"   # verified with the built-in key
exec "$py" -m moatgate --port "${MOATGATE_PORT:-8090}" "$@"
