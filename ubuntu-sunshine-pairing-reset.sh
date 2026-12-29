#!/usr/bin/env bash
# Clear Sunshine's saved Moonlight client certificates and restart Sunshine.
# This deliberately unpairs every client; a timestamped state backup is kept.
set -Eeuo pipefail

USER_NAME=vast
CONFIG=/home/vast/.config/sunshine/sunshine_state.json
[[ -s "$CONFIG" ]] || { echo "Sunshine state file is missing: $CONFIG" >&2; exit 1; }

BACKUP="${CONFIG}.backup-$(date +%Y%m%d-%H%M%S)"
cp -a "$CONFIG" "$BACKUP"

python3 - "$CONFIG" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
data = json.loads(path.read_text(encoding="utf-8"))
root = data.get("root")
if not isinstance(root, dict):
    raise SystemExit("Unexpected Sunshine state format: root object is missing.")
devices = root.get("named_devices")
if devices is None:
    print("No paired-client records were present.")
elif isinstance(devices, dict):
    root["named_devices"] = {}
elif isinstance(devices, list):
    root["named_devices"] = []
else:
    raise SystemExit("Unexpected Sunshine state format: named_devices is not a map or list.")

with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
    temp = Path(handle.name)
    json.dump(data, handle, indent=2)
    handle.write("\n")
os.chmod(temp, 0o600)
os.chown(temp, path.stat().st_uid, path.stat().st_gid)
temp.replace(path)
PY

uid=$(id -u "$USER_NAME")
if [[ -S "/run/user/$uid/bus" ]]; then
  runuser -u "$USER_NAME" -- env HOME=/home/vast XDG_CONFIG_HOME=/home/vast/.config \
    XDG_RUNTIME_DIR="/run/user/$uid" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
    systemctl --user restart sunshine.service
  echo "Sunshine restarted; all Moonlight clients must pair again."
else
  echo "Pairing records cleared, but the vast user session bus is not running. Start the desktop session or reboot to reload Sunshine."
fi
echo "Backup: $BACKUP"
