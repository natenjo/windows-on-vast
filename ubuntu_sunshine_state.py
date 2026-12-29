"""Safe Sunshine client-certificate deduplication for Ubuntu guests."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


STATE = Path("/home/vast/.config/sunshine/sunshine_state.json")


def deduplicate_named_devices(document):
    """Keep one record for each exact client certificate, preserving enabled data."""
    root = document.get("root") if isinstance(document, dict) else None
    devices = root.get("named_devices") if isinstance(root, dict) else None
    if not isinstance(devices, list):
        raise ValueError("Sunshine state does not contain the expected named_devices list.")
    unique = []
    positions = {}
    for item in devices:
        if not isinstance(item, dict) or not isinstance(item.get("cert"), str) or not item["cert"].strip():
            raise ValueError("Sunshine has a client entry without a readable certificate; no state was changed.")
        certificate = "".join(item["cert"].split())
        if certificate not in positions:
            positions[certificate] = len(unique)
            unique.append(item)
            continue
        index = positions[certificate]
        enabled = lambda record: str(record.get("enabled", "")).lower() in ("true", "1", "yes")
        if enabled(item) and not enabled(unique[index]):
            unique[index] = item
    removed = len(devices) - len(unique)
    if removed:
        root["named_devices"] = unique
    return document, len(devices), len(unique), removed


def _systemctl_user(action):
    uid = os.stat("/home/vast").st_uid
    runtime = f"/run/user/{uid}"
    return subprocess.run(
        ["runuser", "-u", "vast", "--", "env", "HOME=/home/vast",
         f"XDG_RUNTIME_DIR={runtime}", f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
         "systemctl", "--user", action, "sunshine.service"],
        capture_output=True, text=True, timeout=30, check=False,
    )


def deduplicate_state(path=STATE):
    path = Path(path)
    before_service = _systemctl_user("is-active")
    if before_service.returncode:
        raise RuntimeError("Sunshine's user service is not active; its state was not changed.")
    stopped = _systemctl_user("stop")
    if stopped.returncode:
        raise RuntimeError("Sunshine could not be stopped safely; its state was not changed.")
    try:
        original_stat = path.stat()
        document = json.loads(path.read_text(encoding="utf-8"))
        document, before, after, removed = deduplicate_named_devices(document)
        if removed:
            backup_dir = Path("/var/backups/vast-sunshine")
            backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(backup_dir, 0o700)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = backup_dir / f"sunshine_state-{stamp}.json"
            shutil.copy2(path, backup)
            os.chmod(backup, 0o600)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                                 delete=False, newline="\n") as output:
                    temporary = Path(output.name)
                    json.dump(document, output, ensure_ascii=False, indent=2)
                    output.write("\n")
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(temporary, original_stat.st_mode & 0o777)
                os.chown(temporary, original_stat.st_uid, original_stat.st_gid)
                os.replace(temporary, path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return before, after, removed
    finally:
        restarted = _systemctl_user("start")
        if restarted.returncode:
            raise RuntimeError("Sunshine could not be restarted after its state check.")


if __name__ == "__main__":
    before, after, removed = deduplicate_state()
    print(f"SUNSHINE_CLIENT_CERTIFICATES before={before} after={after} removed={removed}")
