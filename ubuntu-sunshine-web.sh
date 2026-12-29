#!/usr/bin/env bash
# Set the Sunshine Web UI password and keep its allowed browser addresses current.
# The Wizard sends the password over SSH. Sunshine stores its own credential record.
set -euo pipefail
: "${VAST_SUNSHINE_PASSWORD:?Missing Sunshine Web UI password}"

config_home=/home/vast/.config
helper=/usr/local/libexec/vast-sunshine-origins
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
  echo "Opening Sunshine Web UI and streaming ports in the active UFW firewall."
  for port in 47990 47984 47989 48010; do ufw allow "$port/tcp"; done
  for port in 47998 47999 48000 48002 48010; do ufw allow "$port/udp"; done
fi
install -d -m 0755 /usr/local/libexec
cat > "$helper" <<'PYTHON'
#!/usr/bin/env python3
"""Keep Sunshine's Web UI origins in sync with this guest's addresses."""
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def command_json(*command):
    try:
        result = subprocess.run(command, capture_output=True, timeout=4, check=False)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def address_origin(address):
    ip = ipaddress.ip_address(address)
    return f"https://[{ip}]" if ip.version == 6 else f"https://{ip}"


def update_config(path):
    interfaces = command_json("ip", "-j", "address", "show", "scope", "global")
    if interfaces is None:
        raise RuntimeError("Could not read the guest's network addresses.")
    origins = {
        address_origin(address["local"])
        for interface in interfaces
        for address in interface.get("addr_info", [])
        if address.get("scope") == "global"
    }
    status = command_json("tailscale", "status", "--json") or {}
    if status.get("BackendState") == "Running":
        origins.update(address_origin(ip) for ip in status.get("TailscaleIPs") or [])
        dns = ((status.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
        if re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.ts\.net", dns):
            origins.add(f"https://{dns}")

    original = path.read_text(encoding="utf-8")
    manual = {}
    previous_managed = set()
    remaining = []
    for line in original.splitlines():
        key, _, value = line.partition("=")
        key = key.strip()
        items = [item.strip() for item in value.split(",") if item.strip()]
        if key == "csrf_allowed_origins":
            manual.update(dict.fromkeys(items))
        elif key == "# vast-wizard-origins":
            previous_managed.update(items)
        elif key != "origin_web_ui_allowed":
            remaining.append(line)
    preserved = [origin for origin in manual if origin not in previous_managed]
    allowed = list(dict.fromkeys(preserved + sorted(origins)))
    remaining.append("origin_web_ui_allowed = wan")
    remaining.append("# vast-wizard-origins = " + ",".join(sorted(origins - set(preserved))))
    if allowed:
        remaining.append("csrf_allowed_origins = " + ",".join(allowed))
    updated = "\n".join(remaining) + "\n"
    if updated == original:
        return False

    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(updated)
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return True


config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
# Reload only when an origin has changed, such as when a new VM joins Tailscale.
if update_config(config_home / "sunshine" / "sunshine.conf") and "--restart" in sys.argv:
    subprocess.run(["systemctl", "--user", "--no-block", "try-restart", "sunshine.service"], check=True)
PYTHON
chmod 0755 "$helper"

as_vast() {
  runuser -u vast -- env HOME=/home/vast XDG_CONFIG_HOME="$config_home" \
    XDG_RUNTIME_DIR="/run/user/$(id -u vast)" "$@"
}
as_vast "$helper"
# Prevent both the SSH output and the guest setup log from containing the password.
if ! as_vast /usr/bin/sunshine --creds vast "$VAST_SUNSHINE_PASSWORD" >/dev/null 2>&1; then
  echo "Sunshine could not set its Web UI credentials." >&2
  exit 1
fi
unset VAST_SUNSHINE_PASSWORD
test -s "$config_home/sunshine/sunshine_state.json"
chmod 0600 "$config_home/sunshine/sunshine_state.json"

cat > /etc/systemd/user/vast-sunshine-web.service <<'UNIT'
[Unit]
Description=Update the Sunshine Web UI's allowed browser addresses

[Service]
Type=oneshot
ExecStart=/usr/local/libexec/vast-sunshine-origins --restart
UNIT
cat > /etc/systemd/user/vast-sunshine-web.timer <<'UNIT'
[Unit]
Description=Check for changes to the Sunshine guest's addresses

[Timer]
OnStartupSec=10s
OnUnitActiveSec=15s
AccuracySec=5s

[Install]
WantedBy=timers.target
UNIT
systemctl --global enable vast-sunshine-web.timer
if [[ -S "/run/user/$(id -u vast)/bus" ]]; then
  as_vast systemctl --user daemon-reload
  as_vast systemctl --user start vast-sunshine-web.timer
  as_vast systemctl --user try-restart sunshine.service
fi
