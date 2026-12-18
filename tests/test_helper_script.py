"""The host helper script's request/result protocol, with its `fake` engine (changes nothing on the host)."""

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "helper" / "moatgate-helper.sh"


def _find_bash() -> str | None:
    if os.name == "nt":
        for cand in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if Path(cand).is_file():
                return cand
        for p in os.environ.get("PATH", "").split(os.pathsep):
            b = Path(p) / "bash.exe"
            if b.is_file() and "system32" not in str(b).lower() and "windowsapps" not in str(b).lower():
                return str(b)
        return None
    return shutil.which("bash")


bash = _find_bash()


@pytest.mark.skipif(not bash, reason="bash not available")
@pytest.mark.parametrize(
    "backup_mode, expect",
    [("inside", "updated"), ("missing", "refused"), ("outside", "refused")],
)
def test_helper_fake_engine(tmp_path, backup_mode, expect):
    data = tmp_path / "data"
    (data / "control").mkdir(parents=True)
    (data / "db").mkdir()
    (data / "backups").mkdir()
    if backup_mode == "inside":
        backup = data / "backups" / "20261218-000000"
        backup.mkdir()
        sqlite3.connect(backup / "moatgate.sqlite").close()
    elif backup_mode == "outside":
        backup = tmp_path / "outside-backup"
        backup.mkdir()
        sqlite3.connect(backup / "moatgate.sqlite").close()
    else:
        backup = data / "backups" / "missing-backup"
    req = {"id": "r1", "action": "update", "version": "0.2.0", "digest": "sha256:" + "a" * 64,
           "backup": backup.as_posix()}
    (data / "control" / "update-request").write_text(json.dumps(req))
    p = subprocess.run([bash, SCRIPT.as_posix(), "--engine", "fake", "--data", data.as_posix(), "--once"],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    res = json.loads((data / "control" / "update-result").read_text())
    assert res["id"] == "r1" and res["status"] == expect, res
    helper = json.loads((data / "control" / "helper.json").read_text())
    assert helper["engine"] == "fake"
    assert not (data / "control" / "update-request").exists()
