#!/bin/sh
# Container entrypoint (plan section 7c, "User/groups"): starts as root, prepares /data, drops privileges.
# The control plane runs as `moatgate`. Card access comes from the device nodes' group (group_add / --group-add
# with the host gid of /dev/tenstorrent/*, written to .env by deploy/install.sh).
# TODO(phase 2): runners as the `runner` user and builds as `builder` need a small privileged launcher; until then
# runners run as `moatgate` (DECISIONS.md D-14).
set -eu
DATA="${MOATGATE_DATA:-/data}"
for d in models/hf cache plugins runtimes index control backups outputs/images outputs/audio outputs/video voices db logs logs/builds secrets licences; do
  mkdir -p "$DATA/$d"
done
chmod 700 "$DATA/secrets"
if [ "$(id -u)" = "0" ]; then
  chown -R moatgate:moatgate "$DATA/db" "$DATA/secrets" "$DATA/logs" "$DATA/index" "$DATA/backups" "$DATA/outputs" \
    "$DATA/voices" "$DATA/plugins" "$DATA/cache" "$DATA/runtimes" "$DATA/models" "$DATA/licences" 2>/dev/null || true
  # control/ is shared with the host helper (root on the host): group-writable for moatgate.
  chown root:moatgate "$DATA/control" && chmod 2775 "$DATA/control"
  groups=""
  for dev in /dev/tenstorrent/*; do
    [ -e "$dev" ] || continue
    gid="$(stat -c %g "$dev")"
    case ",$groups," in *",$gid,"*) ;; *) groups="${groups:+$groups,}$gid";; esac
  done
  exec setpriv --reuid=moatgate --regid=moatgate --init-groups ${groups:+--groups "$groups"} -- "$@"
fi
exec "$@"
