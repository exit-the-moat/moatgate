# Host helper protocol (updates and rollback)

Moatgate never gets the container engine's socket (that would be root on the host). To update itself it asks a small
helper on the host through files in the data volume (plan sections 7b and 7c). One helper, two backends (podman
Quadlet, Docker Compose), one result format.

## Files in `/data/control/`

| File | Written by | Content |
|---|---|---|
| `helper.json` | helper, at start, periodically (<=15s in loop mode; timer in systemd mode), and after each run | `{"engine": "podman"\|"docker"\|"fake", "version": "1", "mode": "oneshot"\|"loop"\|"fake", "heartbeat": <unix s>}` |
| `update-request` | Moatgate (atomic rename) | `{"id", "action": "update"\|"rollback", "version", "digest": "sha256:…", "backup": "/data/backups/<time>", "requested", "reapply_plan"}` |
| `update-result` | helper (atomic rename) | `{"id", "status", "version", "detail", "log_tail": [...], "finished"}` |

`status`: `switching` (interim, written before the restart), `updated`, `rolled_back`, `failed` (nothing changed),
`refused` (signature, digest or backup check failed; nothing changed).

## What each side does

Moatgate, before writing the request: drains and stops every runner cleanly (no card reset left over), then takes a
backup (SQLite online backup + `backup.json` with the plugin versions and the current plan).

The helper (`deploy/helper/moatgate-helper.sh`, run by `moatgate-helper.path` when the request appears):

1. verifies that `version` + `digest` are in the releases list of the **minisign-signed** index (`minisign -V` with the
   key installed by `install.sh`);
2. checks that the backup exists;
3. remembers the current image (`previous-image`), pulls the new one (a failed pull changes nothing);
4. writes `switching`, pins the new digest (Quadlet `Image=` line or `.env`), restarts;
5. success = healthy and `/api/health` reports the requested version;
6. otherwise rolls back: previous image, DB restored from the backup, restart, `rolled_back` with the last 200 log lines.

The new container reads `update-result` at start and shows it in the UI.

## Without the helper

The UI shows the exact commands (sed on the unit/.env, then restart). Updates still work, just not by click.

## Testing

`--engine fake` runs the whole protocol without touching an engine (`tests/test_helper_script.py`). In fake mode
Moatgate also runs an in-process fake helper unless `MOATGATE_FAKE_HELPER=0`.
