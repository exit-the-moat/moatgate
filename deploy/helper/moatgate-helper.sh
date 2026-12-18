#!/usr/bin/env bash
# moatgate-helper: the host side of Moatgate's self-update (plan sections 7b and 7c).
#
# Moatgate (in the container) writes   $DATA/control/update-request   (JSON: id, action, version, digest, backup)
# this helper answers in                 $DATA/control/update-result    (JSON: id, status, version, detail, log_tail)
# and announces itself in                $DATA/control/helper.json      (JSON: engine, version, mode, heartbeat)
#
# Steps: verify the digest against the minisign-signed index (releases list) -> remember the previous image ->
# check the backup exists -> pull -> switch -> health check (healthy + /api/health reports the version) ->
# on failure roll back (previous image + DB backup). The container never gets an engine socket.
#
# Usage:  moatgate-helper.sh --engine podman|docker|fake --data /path/to/data [--once] [--heartbeat-only]
#         [--compose-dir /opt/moatgate] [--unit moatgate] [--pubkey /etc/moatgate/index.pub]
#         [--index-url URL[,URL...]]   (index.json + .minisig; default index.moatgate.app, then GitHub raw)
# Run by the systemd path unit (moatgate-helper.path) whenever update-request appears, and periodically by
# moatgate-helper-heartbeat.timer (--heartbeat-only). In loop mode (without --once), emits a heartbeat every <= 15 s.
# `--engine fake` changes nothing on the host; it exists to test the request/result protocol.
set -euo pipefail

ENGINE=""; DATA=""; ONCE=0; HEARTBEAT_ONLY=0; COMPOSE_DIR="/opt/moatgate"; UNIT="moatgate"
PUBKEY="/etc/moatgate/index.pub"; INDEX_URL="${MOATGATE_INDEX_URL:-}"; PORT="${MOATGATE_PORT:-8090}"
QUADLET="/etc/containers/systemd/moatgate.container"; HELPER_VERSION="1"
HEARTBEAT_INTERVAL="${MOATGATE_HELPER_HEARTBEAT_S:-10}"
POLL_INTERVAL="${MOATGATE_HELPER_POLL_S:-2}"
while [ $# -gt 0 ]; do
  case "$1" in
    --engine) ENGINE="$2"; shift 2;;
    --data) DATA="$2"; shift 2;;
    --once) ONCE=1; shift;;
    --heartbeat-only) HEARTBEAT_ONLY=1; ONCE=1; shift;;
    --compose-dir) COMPOSE_DIR="$2"; shift 2;;
    --unit) UNIT="$2"; shift 2;;
    --pubkey) PUBKEY="$2"; shift 2;;
    --index-url) INDEX_URL="$2"; shift 2;;
    --port) PORT="$2"; shift 2;;
    *) echo "unknown argument $1" >&2; exit 2;;
  esac
done
[ -n "$ENGINE" ] && [ -n "$DATA" ] || { echo "need --engine and --data" >&2; exit 2; }
if [ "$ONCE" = 1 ]; then HELPER_MODE="oneshot"; else HELPER_MODE="loop"; fi
CTL="$DATA/control"; REQ="$CTL/update-request"; RES="$CTL/update-result"
PY=""; for c in python3 python; do if command -v "$c" >/dev/null && "$c" -c "pass" 2>/dev/null; then PY="$c"; break; fi; done
[ -n "$PY" ] || { echo "python3 is required on the host" >&2; exit 2; }

if [ "$(id -u)" = 0 ] && [ "$ENGINE" != fake ]; then
  STAGE_DIR="/run/moatgate-helper"
  STATE_DIR="/var/lib/moatgate-helper"
  [ ! -L "$STAGE_DIR" ] || { echo "refusing symlink stage dir: $STAGE_DIR" >&2; exit 1; }
  [ ! -L "$STATE_DIR" ] || { echo "refusing symlink state dir: $STATE_DIR" >&2; exit 1; }
  mkdir -p -m 700 "$STAGE_DIR" "$STATE_DIR"
  chmod 700 "$STAGE_DIR" "$STATE_DIR"
else
  STAGE_DIR="$(mktemp -d)"
  STATE_DIR="${MOATGATE_HELPER_STATE_DIR:-$STAGE_DIR}"
  mkdir -p -m 700 "$STATE_DIR" 2>/dev/null || true
  chmod 700 "$STAGE_DIR" 2>/dev/null || true
  trap 'rm -rf "$STAGE_DIR"' EXIT
fi

json_get() {
  "$PY" - "$1" "$2" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        d = json.load(f)
except (OSError, ValueError) as exc:
    sys.stderr.write(f"moatgate-helper: invalid JSON in {sys.argv[1]}: {exc}\n")
    sys.exit(1)
if not isinstance(d, dict):
    sys.stderr.write(f"moatgate-helper: expected JSON object in {sys.argv[1]}\n")
    sys.exit(1)
val = d.get(sys.argv[2])
print("" if val is None else val)
PYEOF
}

write_json() {  # write_json <file> key=value ...  (values are strings; "log_tail" is read from $LOG_TAIL_FILE)
  local out="$1"; shift
  "$PY" - "$CTL" "$STAGE_DIR" "$(basename "$out")" "$@" <<'PYEOF'
import errno, json, os, secrets, sys, tempfile, time
ctl_dir, stage_dir, filename, pairs = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
    raise SystemExit(f"invalid control filename: {filename}")
if os.path.islink(ctl_dir):
    raise SystemExit(f"refusing symlink control dir: {ctl_dir}")
ctl_real = os.path.realpath(ctl_dir)
target = os.path.join(ctl_real, filename)

def unlink_if_symlink(path):
    if os.path.islink(path):
        sys.stderr.write(f"SECURITY WARNING: unlinking symlink target before atomic replace: {path}\n")
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

unlink_if_symlink(target)
d = dict(p.split("=", 1) for p in pairs)
d["finished"] = time.time()
lt = os.environ.get("LOG_TAIL_FILE")
if lt and os.path.exists(lt) and not os.path.islink(lt):
    with open(lt, errors="replace") as lf:
        d["log_tail"] = lf.read().splitlines()[-200:]
payload = (json.dumps(d, indent=2) + "\n").encode("utf-8")
fd, staged = tempfile.mkstemp(prefix=filename + ".", dir=stage_dir)
try:
    with os.fdopen(fd, "wb") as f:
        f.write(payload)
    try:
        os.chmod(staged, 0o644)
    except OSError:
        pass
    unlink_if_symlink(target)
    try:
        os.replace(staged, target)
        staged = None
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        ctl_tmp = os.path.join(ctl_real, f".{filename}.{secrets.token_hex(12)}.tmp")
        cfd = os.open(ctl_tmp, flags, 0o644)
        try:
            with os.fdopen(cfd, "wb") as cf:
                cf.write(payload)
            try:
                os.chmod(ctl_tmp, 0o644)
            except OSError:
                pass
            unlink_if_symlink(target)
            os.replace(ctl_tmp, target)
            ctl_tmp = None
        finally:
            if ctl_tmp and os.path.exists(ctl_tmp):
                try:
                    os.unlink(ctl_tmp)
                except OSError:
                    pass
finally:
    if staged and os.path.exists(staged):
        try:
            os.unlink(staged)
        except OSError:
            pass
PYEOF
}

heartbeat() {
  "$PY" - "$CTL" "$STAGE_DIR" "$ENGINE" "$HELPER_VERSION" "$HELPER_MODE" <<'PYEOF'
import errno, json, os, secrets, sys, tempfile, time
ctl_dir, stage_dir, engine, ver, mode = sys.argv[1:6]
if os.path.islink(ctl_dir):
    raise SystemExit(f"refusing symlink control dir: {ctl_dir}")
ctl_real = os.path.realpath(ctl_dir)
target = os.path.join(ctl_real, "helper.json")

def unlink_if_symlink(path):
    if os.path.islink(path):
        sys.stderr.write(f"SECURITY WARNING: unlinking symlink target before atomic replace: {path}\n")
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

unlink_if_symlink(target)
payload = json.dumps({"engine": engine, "version": ver, "mode": mode, "heartbeat": time.time()}).encode("utf-8")
fd, staged = tempfile.mkstemp(prefix="helper.json.", dir=stage_dir)
try:
    with os.fdopen(fd, "wb") as f:
        f.write(payload)
    try:
        os.chmod(staged, 0o644)
    except OSError:
        pass
    unlink_if_symlink(target)
    try:
        os.replace(staged, target)
        staged = None
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        ctl_tmp = os.path.join(ctl_real, f".helper.json.{secrets.token_hex(12)}.tmp")
        cfd = os.open(ctl_tmp, flags, 0o644)
        try:
            with os.fdopen(cfd, "wb") as cf:
                cf.write(payload)
            try:
                os.chmod(ctl_tmp, 0o644)
            except OSError:
                pass
            unlink_if_symlink(target)
            os.replace(ctl_tmp, target)
            ctl_tmp = None
        finally:
            if ctl_tmp and os.path.exists(ctl_tmp):
                try:
                    os.unlink(ctl_tmp)
                except OSError:
                    pass
finally:
    if staged and os.path.exists(staged):
        try:
            os.unlink(staged)
        except OSError:
            pass
PYEOF
}

verify_digest() {  # verify_digest <version> <digest>: digest must be listed for that version in the signed index
  # INDEX_URL: comma-separated mirrors, tried in order (default: index.moatgate.app, then GitHub raw). The domain is only
  # a pointer: the first index whose minisign signature verifies with $PUBKEY and passes rollback checks is used.
  local version="$1" digest="$2" tmp url ok=0 ts_file="$STATE_DIR/last-release-ts"
  if [ "$ENGINE" = fake ] && [ -z "$INDEX_URL" ]; then return 0; fi
  tmp="$(mktemp -d "$STAGE_DIR/idx.XXXXXX")"
  command -v minisign >/dev/null || { rm -rf "$tmp"; echo "minisign not installed on the host"; return 1; }
  local urls="${INDEX_URL:-https://index.moatgate.app,https://raw.githubusercontent.com/exit-the-moat/moatgate-index/main}"
  for url in ${urls//,/ }; do
    url="${url%/}"
    if curl -fsSL "$url/index.json" -o "$tmp/index.json" \
      && curl -fsSL "$url/index.json.minisig" -o "$tmp/index.json.minisig" \
      && minisign -Vq -p "$PUBKEY" -m "$tmp/index.json" -x "$tmp/index.json.minisig"; then
      if "$PY" - "$tmp/index.json" "$tmp/index.json.minisig" "$ts_file" <<'PYEOF'
import datetime, hashlib, json, os, re, sys, tempfile

idx_path, sig_path, ts_file = sys.argv[1:4]
raw = open(idx_path, "rb").read()
raw_sha = hashlib.sha256(raw).hexdigest()
lines = [l for l in open(sig_path, "r", encoding="utf-8").read().splitlines() if l.strip()]
if len(lines) < 3 or not lines[2].startswith("trusted comment: "):
    sys.stderr.write("index signature missing trusted comment\n")
    sys.exit(1)
tc = lines[2][len("trusted comment: "):]

def parse_ts(s):
    m = re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})", s)
    if m:
        dt = datetime.datetime.fromisoformat(m.group(0).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp(), m.group(0)
    m = re.search(r"\d{4}-\d{2}-\d{2}", s)
    if m:
        dt = datetime.datetime.strptime(m.group(0), "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp(), m.group(0)
    m = re.search(r"\btimestamp:(\d+)\b", s)
    if m:
        return float(int(m.group(1))), m.group(0)
    return None

parsed = parse_ts(tc)
if parsed is None:
    sys.stderr.write("index signature trusted comment missing timestamp: refused\n")
    sys.exit(1)
new_ts, new_raw = parsed

if os.path.islink(ts_file):
    sys.stderr.write(f"refusing symlink timestamp file: {ts_file}\n")
    sys.exit(1)
if os.path.isfile(ts_file):
    try:
        prev_txt = open(ts_file, "r", encoding="utf-8").read().strip()
        prev = json.loads(prev_txt) if prev_txt.startswith("{") else None
    except (OSError, ValueError):
        prev = None
    if isinstance(prev, dict) and isinstance(prev.get("ts"), (int, float)):
        prev_ts = float(prev["ts"])
        prev_raw = str(prev.get("raw_ts") or prev_ts)
        prev_sha = prev.get("sha256")
        if new_ts < prev_ts:
            sys.stderr.write(f"index rollback refused ({new_raw} < {prev_raw})\n")
            sys.exit(1)
        if new_ts == prev_ts and prev_sha and raw_sha != prev_sha:
            sys.stderr.write(f"index same-timestamp rollback refused ({new_raw})\n")
            sys.exit(1)

state_dir = os.path.dirname(ts_file)
fd, staged = tempfile.mkstemp(prefix="last-release-ts.", dir=state_dir)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"ts": new_ts, "raw_ts": new_raw, "sha256": raw_sha}, f)
    try:
        os.chmod(staged, 0o600)
    except OSError:
        pass
    os.replace(staged, ts_file)
    staged = None
finally:
    if staged and os.path.exists(staged):
        try:
            os.unlink(staged)
        except OSError:
            pass
PYEOF
      then
        ok=1
        break
      fi
    fi
    echo "index mirror $url not usable (download, signature, or rollback check failed); trying the next" >&2
  done
  [ "$ok" = 1 ] || { rm -rf "$tmp"; echo "no index mirror delivered a verified non-rollback index"; return 1; }
  if ! "$PY" - "$tmp/index.json" "$version" "$digest" <<'PYEOF'
import json, sys
idx, v, d = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3]
ok = any(r.get("version") == v and r.get("image_digest") == d and not r.get("yanked") for r in idx.get("releases", []))
sys.exit(0 if ok else 1)
PYEOF
  then
    rm -rf "$tmp"
    echo "version/digest not in the signed release list"
    return 1
  fi
  rm -rf "$tmp"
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
    fake) cat "$STATE_DIR/fake-image" 2>/dev/null || echo "ghcr.io/exit-the-moat/moatgate@sha256:fake-current";;
  esac
}
set_image() {
  case "$ENGINE" in
    docker) sed -i "s|^MOATGATE_IMAGE=.*|MOATGATE_IMAGE=$1|" "$COMPOSE_DIR/.env";;
    podman) sed -i "s|^Image=.*|Image=$1|" "$QUADLET";;
    fake) printf '%s\n' "$1" > "$STATE_DIR/fake-image";;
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
  local id action version digest backup prev img backups_root backup_real db_backup_real req_staged
  if [ -L "$CTL" ]; then
    echo "SECURITY WARNING: refusing symlink control dir: $CTL" >&2
    return 1
  fi
  if [ -L "$REQ" ]; then
    echo "SECURITY WARNING: refusing and unlinking symlinked update-request: $REQ" >&2
    rm -f "$REQ"
    return 0
  fi
  req_staged="$STAGE_DIR/update-request.processing"
  if ! "$PY" - "$REQ" "$req_staged" <<'PYEOF'
import os, sys
src, dst = sys.argv[1], sys.argv[2]
if os.path.islink(src):
    raise SystemExit(f"refusing symlink request: {src}")
flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
fd = os.open(src, flags)
with os.fdopen(fd, "rb") as rf:
    data = rf.read(1 << 20)
with open(dst, "wb") as wf:
    wf.write(data)
PYEOF
  then
    rm -f "$REQ" "$req_staged"
    return 1
  fi
  rm -f "$REQ"
  if ! "$PY" - "$req_staged" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        d = json.load(f)
except (OSError, ValueError) as exc:
    sys.stderr.write(f"moatgate-helper: malformed update-request JSON: {exc}\n")
    sys.exit(1)
if not isinstance(d, dict):
    sys.stderr.write("moatgate-helper: malformed update-request: expected JSON object\n")
    sys.exit(1)
PYEOF
  then
    rm -f "$req_staged"
    return 1
  fi
  # Clear any previous update-result as host helper (root) so the container
  # never needs to unlink root-owned files inside sticky 1775 $DATA/control.
  if [ -L "$RES" ]; then
    echo "SECURITY WARNING: unlinking symlinked update-result: $RES" >&2
    rm -f "$RES"
  elif [ -f "$RES" ]; then
    rm -f "$RES"
  fi
  if ! id="$(json_get "$req_staged" id)" || ! action="$(json_get "$req_staged" action)" || ! version="$(json_get "$req_staged" version)" || ! digest="$(json_get "$req_staged" digest)" || ! backup="$(json_get "$req_staged" backup)"; then
    rm -f "$req_staged"
    return 1
  fi
  if ! msg="$(verify_digest "$version" "$digest" 2>&1)"; then
    rm -f "$req_staged"; write_json "$RES" id="$id" status=refused version="$version" detail="$msg"; return; fi
  if [ -z "$backup" ] || [ -L "$backup" ] || [ -L "$backup/moatgate.sqlite" ]; then
    rm -f "$req_staged"; write_json "$RES" id="$id" status=refused version="$version" detail="backup invalid or symlink: $backup"; return; fi
  backups_root="$(realpath -m "$DATA/backups")"
  if ! backup_real="$(realpath -e "$backup" 2>/dev/null)"; then
    rm -f "$req_staged"; write_json "$RES" id="$id" status=refused version="$version" detail="backup missing: $backup"; return; fi
  case "$backup_real" in
    "$backups_root"/*) ;;
    *) rm -f "$req_staged"; write_json "$RES" id="$id" status=refused version="$version" detail="backup path outside $backups_root: $backup"; return;;
  esac
  if ! db_backup_real="$(realpath -e "$backup_real/moatgate.sqlite" 2>/dev/null)" || [ ! -f "$db_backup_real" ] || [ -L "$backup_real/moatgate.sqlite" ]; then
    rm -f "$req_staged"; write_json "$RES" id="$id" status=refused version="$version" detail="backup db missing or invalid: $backup"; return; fi
  case "$db_backup_real" in
    "$backups_root"/*) ;;
    *) rm -f "$req_staged"; write_json "$RES" id="$id" status=refused version="$version" detail="backup db path outside $backups_root"; return;;
  esac
  if ! prev="$(current_image)" || [ -z "$prev" ]; then
    rm -f "$req_staged"; write_json "$RES" id="$id" status=failed version="$version" detail="could not determine current image"; return 1; fi
  if [ ! -L "$STATE_DIR/previous-image" ]; then
    printf '%s\n' "$prev" > "$STATE_DIR/previous-image"
  fi
  img="ghcr.io/exit-the-moat/moatgate@$digest"
  [ "$ENGINE" = fake ] && img="fake/moatgate@$digest"
  if ! pull "$img" >/dev/null 2>&1; then
    rm -f "$req_staged"; write_json "$RES" id="$id" status=failed version="$version" detail="pull failed; nothing changed"; return; fi
  if ! set_image "$img"; then
    rm -f "$req_staged"; write_json "$RES" id="$id" status=failed version="$version" detail="failed to update image config"; return 1; fi
  # The result is written before the restart: the new container reads it at start.
  write_json "$RES" id="$id" status=switching version="$version" detail="restarting on $img"
  if restart && { [ "$ENGINE" = fake ] || health_ok "$version"; }; then
    write_json "$RES" id="$id" status=updated version="$version" detail="now on $img (previous: $prev)"
  else
    LOG_TAIL_FILE="$(mktemp "$STAGE_DIR/logs.XXXXXX")"; export LOG_TAIL_FILE; logs_tail "$LOG_TAIL_FILE"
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
    rm -f "$LOG_TAIL_FILE"
    unset LOG_TAIL_FILE
  fi
  rm -f "$req_staged"
}

mkdir -p "$CTL"
if [ "$HEARTBEAT_ONLY" = 1 ]; then
  heartbeat
  exit 0
fi
heartbeat
if [ "$ONCE" = 1 ]; then
  if [ -L "$REQ" ]; then
    echo "SECURITY WARNING: refusing and unlinking symlinked update-request: $REQ" >&2
    rm -f "$REQ"
    heartbeat
    exit 0
  fi
  if [ -f "$REQ" ]; then
    if ! handle; then
      echo "moatgate-helper: handle failed" >&2
    fi
  fi
  heartbeat
  exit 0
fi
last_hb="$(date +%s)"
while true; do  # without systemd: poll
  if [ -L "$REQ" ]; then
    echo "SECURITY WARNING: refusing and unlinking symlinked update-request: $REQ" >&2
    rm -f "$REQ"
  elif [ -f "$REQ" ]; then
    if ! handle; then
      echo "moatgate-helper: handle failed" >&2
    fi
    heartbeat
    last_hb="$(date +%s)"
  fi
  now="$(date +%s)"
  if [ $(( now - last_hb )) -ge "$HEARTBEAT_INTERVAL" ]; then
    heartbeat
    last_hb="$now"
  fi
  sleep "$POLL_INTERVAL"
done
