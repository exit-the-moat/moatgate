#!/usr/bin/env bash
# One-time host install for Moatgate (plan sections 7b/7c, decision 16):
#   - checks the host prerequisites (tt-kmd device nodes, 1 GB hugepages, rootful engine, minisign);
#   - writes the Quadlet unit (podman) or compose.yaml + .env (docker), with the image pinned by digest;
#   - installs the update helper (moatgate-helper.sh + systemd path/service units).
#
#   sudo deploy/install.sh --engine podman|docker --data /srv/moatgate \
#        (--digest sha256:<...> | --image <ref> | --local-build) \
#        [--port 8090] [--compose-dir /opt/moatgate] [--index-url URL] [--pubkey FILE] [--dry-run]
#
# Set MOATGATE_IMAGE (e.g. MOATGATE_IMAGE=localhost/moatgate:tt) or pass --image / --local-build to use a
# locally built image instead of a published GHCR digest.
# Nothing is pulled or started; the last lines print the commands to start it. --dry-run prints what would be
# written without touching the host.
set -euo pipefail
ENGINE=""; DATA=""; DIGEST=""; IMAGE="${MOATGATE_IMAGE:-}"; LOCAL_BUILD=0
PORT=8090; COMPOSE_DIR=/opt/moatgate; INDEX_URL=""; PUBKEY=""; DRY=0
HERE="$(cd "$(dirname "$0")" && pwd)"
while [ $# -gt 0 ]; do
  case "$1" in
    --engine) ENGINE="$2"; shift 2;;
    --data) DATA="$2"; shift 2;;
    --digest) DIGEST="$2"; shift 2;;
    --image) IMAGE="$2"; shift 2;;
    --local-build) LOCAL_BUILD=1; shift;;
    --port) PORT="$2"; shift 2;;
    --compose-dir) COMPOSE_DIR="$2"; shift 2;;
    --index-url) INDEX_URL="$2"; shift 2;;
    --pubkey) PUBKEY="$2"; shift 2;;
    --dry-run) DRY=1; shift;;
    -h|--help) sed -n '2,15p' "$0"; exit 0;;
    *) echo "unknown argument $1" >&2; exit 2;;
  esac
done
case "$ENGINE" in podman|docker) ;; *) echo "--engine podman|docker is required" >&2; exit 2;; esac
[ -n "$DATA" ] || { echo "--data is required (a folder on a fast disk, e.g. the NVMe)" >&2; exit 2; }
if [ "$LOCAL_BUILD" = 1 ]; then
  IMAGE="${IMAGE:-localhost/moatgate:tt}"
elif [ -n "$DIGEST" ]; then
  IMAGE="ghcr.io/exit-the-moat/moatgate@$DIGEST"
elif [ -z "$IMAGE" ]; then
  echo "one of --digest sha256:..., --image <ref> (or MOATGATE_IMAGE), or --local-build is required" >&2
  exit 2
fi

say() { echo "[install] $*"; }
put() {  # put <path> <mode>  (content on stdin)
  if [ "$DRY" = 1 ]; then echo "----- would write $1"; cat; echo; return; fi
  install -D -m "$2" /dev/stdin "$1"; say "wrote $1"
}

# ---- prerequisites (warnings, not hard failures: the UI explains what's missing too)
[ "$DRY" = 1 ] || [ "$(id -u)" = 0 ] || { echo "run as root (rootful engine only)" >&2; exit 1; }
devs=(); for d in /dev/tenstorrent/*; do [ -e "$d" ] && devs+=("$d"); done
[ ${#devs[@]} -gt 0 ] || say "WARNING: no /dev/tenstorrent/* found (tt-kmd not loaded?). Fake mode still works."
hp=$(cat /sys/kernel/mm/hugepages/hugepages-1048576kB/nr_hugepages 2>/dev/null || echo 0)
need=$(( ${#devs[@]} * 4 ))
[ "$hp" -ge "$need" ] || say "WARNING: $hp x 1 GB hugepages, $need needed (4 per card)"
mountpoint -q /dev/hugepages-1G 2>/dev/null || say "WARNING: /dev/hugepages-1G is not mounted"
command -v "$ENGINE" >/dev/null || say "WARNING: $ENGINE not found"
command -v minisign >/dev/null || say "WARNING: minisign not found: the helper can't verify updates without it"
GID=0
if [ ${#devs[@]} -gt 0 ]; then
  GID=$(stat -c %g "${devs[0]}")
  MODE=$(stat -c %a "${devs[0]}")
  if [ "$GID" = 0 ] && [ "$MODE" != 666 ]; then
    say "NOTE: device nodes are root-only (gid 0, mode $MODE); add a udev rule (MODE=0666 or a group) or run runners as root"
  fi
fi
if [ "$DRY" != 1 ]; then
  mkdir -p "$DATA/control"
  chmod 1775 "$DATA/control"
  mkdir -p -m 700 /var/lib/moatgate-helper /run/moatgate-helper
  chmod 700 /var/lib/moatgate-helper /run/moatgate-helper
fi

if [ "$LOCAL_BUILD" = 1 ]; then
  if [ "$DRY" = 1 ]; then
    say "would build local card image $IMAGE from $HERE/.."
  else
    say "building local card image $IMAGE (--target tt)..."
    if [ "$ENGINE" = podman ]; then
      podman build --format docker --target tt -t "$IMAGE" "$HERE/.."
    else
      docker build --target tt -t "$IMAGE" "$HERE/.."
    fi
  fi
fi

# ---- the unit
if [ "$ENGINE" = podman ]; then
  sed -e "s|^Image=.*|Image=$IMAGE|" -e "s|^Volume=/srv/moatgate:/data|Volume=$DATA:/data|" \
      -e "s|^PublishPort=.*|PublishPort=127.0.0.1:$PORT:8090|" "$HERE/podman/moatgate.container" \
    | put /etc/containers/systemd/moatgate.container 0644
else
  { sed -n '1,/^    devices:/{/^    devices:/!p;}' "$HERE/docker/compose.yaml"
    if [ ${#devs[@]} -gt 0 ]; then
      echo "    devices:                                      # the cards install.sh found"
      for d in "${devs[@]}"; do echo "      - $d:$d"; done
    else
      echo "    devices: []                                   # no cards found at install time"
    fi
    sed -n '/^    volumes:/,$p' "$HERE/docker/compose.yaml"; } | put "$COMPOSE_DIR/compose.yaml" 0644
  printf 'MOATGATE_IMAGE=%s\nMOATGATE_DATA=%s\nMOATGATE_BIND=127.0.0.1:%s\nMOATGATE_PORT=%s\nMOATGATE_CARD_LINKS=%s\nTT_DEVICE_GID=%s\nMOATGATE_TRUSTED_PROXIES=127.0.0.1,::1,172.16.0.0/12\n' "$IMAGE" "$DATA" "$PORT" "$PORT" "${MOATGATE_CARD_LINKS:-}" "$GID" \
    | put "$COMPOSE_DIR/.env" 0600
fi

# ---- the update helper
put /usr/local/libexec/moatgate-helper.sh 0755 < "$HERE/helper/moatgate-helper.sh"
PUBKEY="${PUBKEY:-$HERE/../src/moatgate/keys/moatgate-index.pub}"   # the shipped index key by default
put /etc/moatgate/index.pub 0644 < "$PUBKEY"
sed -e "s|@ENGINE@|$ENGINE|g" -e "s|@DATA@|$DATA|g" -e "s|@COMPOSE_DIR@|$COMPOSE_DIR|g" -e "s|@INDEX_ARG@|${INDEX_URL:+--index-url $INDEX_URL}|g" \
    -e "s|@PORT@|$PORT|g" "$HERE/helper/moatgate-helper.service" | put /etc/systemd/system/moatgate-helper.service 0644
sed -e "s|@DATA@|$DATA|g" "$HERE/helper/moatgate-helper.path" | put /etc/systemd/system/moatgate-helper.path 0644
sed -e "s|@ENGINE@|$ENGINE|g" -e "s|@DATA@|$DATA|g" "$HERE/helper/moatgate-helper-heartbeat.service" \
    | put /etc/systemd/system/moatgate-helper-heartbeat.service 0644
put /etc/systemd/system/moatgate-helper-heartbeat.timer 0644 < "$HERE/helper/moatgate-helper-heartbeat.timer"
if [ "$DRY" != 1 ]; then
  /usr/local/libexec/moatgate-helper.sh --engine "$ENGINE" --data "$DATA" --once --heartbeat-only || true
fi

say "done. Start it with:"
if [ "$ENGINE" = podman ]; then
  echo "  systemctl daemon-reload && systemctl start moatgate && systemctl enable --now moatgate-helper.path moatgate-helper-heartbeat.timer"
else
  echo "  systemctl daemon-reload && (cd $COMPOSE_DIR && docker compose up -d --wait) && systemctl enable --now moatgate-helper.path moatgate-helper-heartbeat.timer"
fi
echo "  The admin password is printed once in the container log at first start."
