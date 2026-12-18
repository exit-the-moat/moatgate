#!/usr/bin/env bash
# moatgate-helper: the host side of Moatgate's self-update (plan sections 7b and 7c).
#
# Moatgate (in the container) writes   $DATA/control/update-request   (JSON: id, action, version, digest, backup)
# this helper answers in                 $DATA/control/update-result    (JSON: id, status, version, detail, log_tail)
# and announces itself in                $DATA/control/helper.json      (JSON: engine, version, heartbeat)
#
# Steps: verify the digest against the minisign-signed index (releases list) -> remember the previous image ->
# check the backup exists -> pull -> switch -> health check (healthy + /api/health reports the version) ->
# on failure roll back (previous image + DB backup). The container never gets an engine socket.
#
# Usage:  moatgate-helper.sh --engine podman|docker|fake --data /path/to/data [--once]
#         [--compose-dir /opt/moatgate] [--unit moatgate] [--pubkey /etc/moatgate/index.pub]
#         [--index-url URL[,URL...]]   (index.json + .minisig; default index.moatgate.app, then GitHub raw)
# Run by the systemd path unit (moatgate-helper.path) whenever update-request appears.
# `--engine fake` changes nothing on the host; it exists to test the request/result protocol.
set -euo pipefail

ENGINE=""; DATA=""; ONCE=0; COMPOSE_DIR="/opt/moatgate"; UNIT="moatgate"
PUBKEY="/etc/moatgate/index.pub"; INDEX_URL="${MOATGATE_INDEX_URL:-}"; PORT="${MOATGATE_PORT:-8090}"
QUADLET="/etc/containers/systemd/moatgate.container"; HELPER_VERSION="1"
while [ $# -gt 0 ]; do
  case "$1" in
    --engine) ENGINE="$2"; shift 2;;
    --data) DATA="$2"; shift 2;;
    --once) ONCE=1; shift;;
    --compose-dir) COMPOSE_DIR="$2"; shift 2;;
    --unit) UNIT="$2"; shift 2;;
    --pubkey) PUBKEY="$2"; shift 2;;
    --index-url) INDEX_URL="$2"; shift 2;;
    --port) PORT="$2"; shift 2;;
    *) echo "unknown argument $1" >&2; exit 2;;
  esac
done
[ -n "$ENGINE" ] && [ -n "$DATA" ] || { echo "need --engine and --data" >&2; exit 2; }
CTL="$DATA/control"; REQ="$CTL/update-request"; RES="$CTL/update-result"
PY=""; for c in python3 python; do if command -v "$c" >/dev/null && "$c" -c "pass" 2>/dev/null; then PY="$c"; break; fi; done
[ -n "$PY" ] || { echo "python3 is required on the host" >&2; exit 2; }

json_get() { "$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get(sys.argv[2]) or "")' "$1" "$2"; }

write_json() {  # write_json <file> key=value ...  (values are strings; "log_tail" is read from $LOG_TAIL_FILE)
  local out="$1"; shift
  "$PY" - "$out" "$@" <<'PYEOF'
import json, os, sys, time
out, pairs = sys.argv[1], sys.argv[2:]
d = dict(p.split("=", 1) for p in pairs)
d["finished"] = time.time()
lt = os.environ.get("LOG_TAIL_FILE")
if lt and os.path.exists(lt):
    d["log_tail"] = open(lt, errors="replace").read().splitlines()[-200:]
tmp = out + ".tmp"
with open(tmp, "w") as f:
    json.dump(d, f, indent=2)
os.replace(tmp, out)
PYEOF
}

heartbeat() { "$PY" -c 'import json,sys,time,os; p=sys.argv[1]; json.dump({"engine":sys.argv[2],"version":sys.argv[3],"heartbeat":time.time()},open(p+".tmp","w")); os.replace(p+".tmp",p)' "$CTL/helper.json" "$ENGINE" "$HELPER_VERSION"; }

verify_digest() {  # verify_digest <version> <digest>: digest must be listed for that version in the signed index
  # INDEX_URL: comma-separated mirrors, tried in order (default: index.moatgate.app, then GitHub raw). The domain is only
  # a pointer: the first index whose minisign signature verifies with $PUBKEY is used.
  local version="$1" digest="$2" tmp url ok=0; tmp="$(mktemp -d)"
  if [ "$ENGINE" = fake ] && [ -z "$INDEX_URL" ]; then return 0; fi
  command -v minisign >/dev/null || { echo "minisign not installed on the host"; return 1; }
  local urls="${INDEX_URL:-https://index.moatgate.app,https://raw.githubusercontent.com/exit-the-moat/moatgate-index/main}"
  for url in ${urls//,/ }; do
    url="${url%/}"
    curl -fsSL "$url/index.json" -o "$tmp/index.json" && curl -fsSL "$url/index.json.minisig" -o "$tmp/index.json.minisig" \
      && minisign -Vq -p "$PUBKEY" -m "$tmp/index.json" -x "$tmp/index.json.minisig" && { ok=1; break; }
    echo "index mirror $url not usable (download or signature failed); trying the next" >&2
  done
  [ "$ok" = 1 ] || { echo "no index mirror delivered a verified index"; return 1; }
  "$PY" - "$tmp/index.json" "$version" "$digest" <<'PYEOF' || { echo "version/digest not in the signed release list"; return 1; }
import json, sys
idx, v, d = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3]
ok = any(r.get("version") == v and r.get("image_digest") == d and not r.get("yanked") for r in idx.get("releases", []))
sys.exit(0 if ok else 1)
PYEOF
}

health_ok() {  # health_ok <expected version>
  local want="$1" i
  for i in $(seq 1 60); do
    if v="$(curl -fsS "http://127.0.0.1:$PORT/api/health" 2>/dev/null | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["version"])')"; then
      [ "$v" = "$want" ] && return 0
    fi
    sleep 5
  done
  return 1
}

# ---- engine backends: current_image / set_image / restart / logs ----
current_image() {
  case "$ENGINE" in
    docker) grep -E '^MOATGATE_IMAGE=' "$COMPOSE_DIR/.env" | cut -d= -f2-;;
    podman) grep -E '^Image=' "$QUADLET" | cut -d= -f2-;;
    fake) cat "$CTL/fake-image" 2>/dev/null || echo "ghcr.io/exit-the-moat/moatgate@sha256:fake-current";;
  esac
}
set_image() {
  case "$ENGINE" in
    docker) sed -i "s|^MOATGATE_IMAGE=.*|MOATGATE_IMAGE=$1|" "$COMPOSE_DIR/.env";;
    podman) sed -i "s|^Image=.*|Image=$1|" "$QUADLET";;
    fake) echo "$1" > "$CTL/fake-image";;
  esac
}
pull() {
  case "$ENGINE" in
    docker) (cd "$COMPOSE_DIR" && docker compose pull);;
    podman) podman pull "$1";;
    fake) true;;
  esac
}
restart() {
  case "$ENGINE" in
    docker) (cd "$COMPOSE_DIR" && docker compose up -d --wait --wait-timeout 300);;
    podman) systemctl daemon-reload && systemctl restart "$UNIT" && { podman healthcheck run systemd-"$UNIT" >/dev/null 2>&1 || true; };;
    fake) true;;
  esac
}
stop_container() {
  case "$ENGINE" in
    docker) (cd "$COMPOSE_DIR" && docker compose stop -t 150);;
    podman) systemctl stop "$UNIT";;
    fake) true;;
  esac
}
logs_tail() {
  case "$ENGINE" in
    docker) (cd "$COMPOSE_DIR" && docker compose logs --tail 200) > "$1" 2>&1 || true;;
    podman) journalctl -u "$UNIT" -n 200 --no-pager > "$1" 2>&1 || true;;
    fake) echo "fake engine: no logs" > "$1";;
  esac
}

handle() {
  local id action version digest backup prev img backups_root backup_real db_backup_real
  id="$(json_get "$REQ" id)"; action="$(json_get "$REQ" action)"; version="$(json_get "$REQ" version)"
  digest="$(json_get "$REQ" digest)"; backup="$(json_get "$REQ" backup)"
  mv "$REQ" "$REQ.processing"
  if ! msg="$(verify_digest "$version" "$digest" 2>&1)"; then
    write_json "$RES" id="$id" status=refused version="$version" detail="$msg"; return; fi
  if [ -z "$backup" ] || [ -L "$backup" ] || [ -L "$backup/moatgate.sqlite" ]; then
    write_json "$RES" id="$id" status=refused version="$version" detail="backup invalid or symlink: $backup"; return; fi
  backups_root="$(realpath -m "$DATA/backups")"
  if ! backup_real="$(realpath -e "$backup" 2>/dev/null)"; then
    write_json "$RES" id="$id" status=refused version="$version" detail="backup missing: $backup"; return; fi
  case "$backup_real" in
    "$backups_root"/*) ;;
    *) write_json "$RES" id="$id" status=refused version="$version" detail="backup path outside $backups_root: $backup"; return;;
  esac
  if ! db_backup_real="$(realpath -e "$backup_real/moatgate.sqlite" 2>/dev/null)" || [ ! -f "$db_backup_real" ] || [ -L "$backup_real/moatgate.sqlite" ]; then
    write_json "$RES" id="$id" status=refused version="$version" detail="backup db missing or invalid: $backup"; return; fi
  case "$db_backup_real" in
    "$backups_root"/*) ;;
    *) write_json "$RES" id="$id" status=refused version="$version" detail="backup db path outside $backups_root"; return;;
  esac
  prev="$(current_image)"; echo "$prev" > "$CTL/previous-image"
  img="ghcr.io/exit-the-moat/moatgate@$digest"
  [ "$ENGINE" = fake ] && img="fake/moatgate@$digest"
  if ! pull "$img" >/dev/null 2>&1; then
    write_json "$RES" id="$id" status=failed version="$version" detail="pull failed; nothing changed"; return; fi
  set_image "$img"
  # The result is written before the restart: the new container reads it at start.
  write_json "$RES" id="$id" status=switching version="$version" detail="restarting on $img"
  if restart && { [ "$ENGINE" = fake ] || health_ok "$version"; }; then
    write_json "$RES" id="$id" status=updated version="$version" detail="now on $img (previous: $prev)"
  else
    LOG_TAIL_FILE="$(mktemp)"; export LOG_TAIL_FILE; logs_tail "$LOG_TAIL_FILE"
    stop_container || true
    set_image "$prev"
    if [ ! -L "$DATA/db" ] && [ ! -L "$DATA/db/moatgate.sqlite" ]; then
      cp --no-dereference "$db_backup_real" "$DATA/db/moatgate.sqlite"
      if id -u moatgate >/dev/null 2>&1; then
        chown moatgate:moatgate "$DATA/db/moatgate.sqlite" 2>/dev/null || true
      else
        chown --reference="$DATA/db" "$DATA/db/moatgate.sqlite" 2>/dev/null || true
      fi
    fi
    rm -f "$DATA/db/moatgate.sqlite-wal" "$DATA/db/moatgate.sqlite-shm"
    restart || true
    write_json "$RES" id="$id" status=rolled_back version="$version" detail="$version did not become healthy; restored $prev and the DB backup"
    unset LOG_TAIL_FILE
  fi
  rm -f "$REQ.processing"
}

mkdir -p "$CTL"
heartbeat
if [ "$ONCE" = 1 ]; then
  [ -f "$REQ" ] && handle
  heartbeat
  exit 0
fi
while true; do  # without systemd: poll
  [ -f "$REQ" ] && handle && heartbeat
  sleep 2
done
