#!/usr/bin/env python3
"""Provision an Ubuntu 26.04/26.10 Hetzner host for Sunshine game streaming.

The SSH password is prompted with getpass and is never saved or passed in a
remote command argument. First connections use explicit SSH host-key trust
confirmation; accepted host keys are stored in the ignored private/ directory.
"""

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import sys
import time

import paramiko

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / "private"
KNOWN_HOSTS = PRIVATE / "hetzner-known-hosts.json"
LOGIN_FILE = PRIVATE / "hetzner-linux-login.json"
SETUP_SCRIPT = ROOT / "ubuntu-setup.sh"
REMOTE_STAGE = "/usr/local/sbin/vast-gaming-hetzner-provision"
REMOTE_UNIT = "/etc/systemd/system/vast-gaming-hetzner-provision.service"
REMOTE_ENV = "/etc/vast-gaming-hetzner.env"
REMOTE_SETUP = "/usr/local/sbin/vast-gaming-ubuntu-setup.sh"
REMOTE_SUNSHINE_SETUP = "/usr/local/sbin/vast-gaming-sunshine-web.sh"
REMOTE_LOG = "/var/log/vast-gaming-hetzner-provision.log"

STAGE_SCRIPT = r'''#!/usr/bin/env bash
set -Eeuo pipefail
exec >> /var/log/vast-gaming-hetzner-provision.log 2>&1
log() { printf '[%s] %s\n' "$(date --iso-8601=seconds)" "$*"; }
trap 'rc=$?; log "VAST_HETZNER_SETUP=error exit=$rc"' ERR
state=/var/lib/vast-gaming-hetzner-provision
mkdir -p "$state"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
export DPKG_FRONTEND_LOCKED=1

version() { . /etc/os-release; printf '%s' "$VERSION_ID"; }
current=$(version)
log "Provisioning worker started on Ubuntu $current."

if [[ ! -e "$state/release-upgrade-complete" ]]; then
  if [[ "$current" == 26.04 ]]; then
    if [[ ! -e "$state/packages-prepared" ]]; then
      log "Updating Ubuntu 26.04 and preparing the supported release upgrader."
      apt-get update
      apt-get -y -o Dpkg::Options::=--force-confold full-upgrade
      apt-get install -y ubuntu-release-upgrader-core
      sed -i 's/^Prompt=.*/Prompt=normal/' /etc/update-manager/release-upgrades
      grep -q '^Prompt=' /etc/update-manager/release-upgrades ||
        printf '\nPrompt=normal\n' >> /etc/update-manager/release-upgrades
      touch "$state/packages-prepared"
    fi
    if [[ -e /run/reboot-required ]]; then
      log "Package updates require a reboot; rebooting automatically before release upgrade."
      systemctl reboot
      exit 0
    fi
    log "Running do-release-upgrade toward the released interim version."
    do-release-upgrade -f DistUpgradeViewNonInteractive
    current=$(version)
    [[ "$current" == 26.10 ]] || {
      log "ERROR: release upgrader returned on Ubuntu $current; expected 26.10."
      exit 1
    }
    touch "$state/release-upgrade-complete"
    log "Ubuntu 26.10 is installed; rebooting before desktop setup."
    systemctl reboot
    exit 0
  elif [[ "$current" == 26.10 ]]; then
    touch "$state/release-upgrade-complete"
  else
    log "ERROR: expected Ubuntu 26.04 or 26.10; found $current."
    exit 1
  fi
fi

current=$(version)
[[ "$current" == 26.10 ]] || {
  log "ERROR: upgrade marker exists but Ubuntu is $current."
  exit 1
}

if [[ ! -e "$state/desktop-setup-complete" ]]; then
  log "Installing Xfce/X11, NVIDIA driver, virtual display, Tailscale and Sunshine."
  set -a
  # This root-only file is created by the local launcher and removed on success.
  source /etc/vast-gaming-hetzner.env
  set +a
  bash /usr/local/sbin/vast-gaming-ubuntu-setup.sh
  bash /usr/local/sbin/vast-gaming-sunshine-web.sh
  if [[ -n "${VAST_SMB_SHARE:-}" ]]; then
    log "Configuring the saved SMB share and optional writable NTFS VHDX."
    bash /usr/local/sbin/vast-gaming-storage-setup.sh
    unset VAST_SMB_PASSWORD
  else
    log "No private/storage.json was present when this provisioning run started; SMB/VHDX setup skipped."
  fi
  unset VAST_DESKTOP_PASSWORD
  unset VAST_SUNSHINE_PASSWORD
  touch "$state/desktop-setup-complete"
  rm -f /etc/vast-gaming-hetzner.env
  log "Ubuntu gaming desktop setup completed."
fi

systemctl disable vast-gaming-hetzner-provision.service || true
rm -f /etc/systemd/system/vast-gaming-hetzner-provision.service
systemctl daemon-reload
log "VAST_HETZNER_SETUP=complete"
'''

SERVICE_UNIT = f'''[Unit]
Description=Provision Ubuntu gaming desktop and Sunshine
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart={REMOTE_STAGE}
TimeoutStartSec=0

[Install]
WantedBy=multi-user.target
'''


def read_known_hosts():
    if not KNOWN_HOSTS.exists():
        return {}
    try:
        return json.loads(KNOWN_HOSTS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read {KNOWN_HOSTS}: {exc}") from exc


def save_private(path, data):
    PRIVATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".new")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def connect(host, username, password, expected_key):
    # Complete a key-exchange before sending the password. SSHClient.connect()
    # authenticates before exposing its negotiated server key to the caller.
    sock = socket.create_connection((host, 22), timeout=15)
    transport = paramiko.Transport(sock)
    transport.start_client(timeout=20)
    key = transport.get_remote_server_key()
    encoded = key.get_base64()
    fingerprint = "SHA256:" + __import__("base64").b64encode(
        hashlib.sha256(key.asbytes()).digest()
    ).decode("ascii").rstrip("=")
    actual = {"type": key.get_name(), "key": encoded}
    if expected_key and expected_key != actual:
        transport.close()
        raise RuntimeError("SSH host key changed since the first accepted connection. Stop and verify it out of band.")
    if not expected_key:
        print(f"\nFirst-seen SSH host key for {username}@{host}: {fingerprint}")
        if input("Trust and save this host key for future runs? Type YES: ").strip() != "YES":
            transport.close()
            raise RuntimeError("SSH host key was not accepted; no server changes were made.")
        hosts = read_known_hosts()
        hosts[host] = actual | {"fingerprint": fingerprint}
        save_private(KNOWN_HOSTS, hosts)
    transport.close()

    client = paramiko.SSHClient()
    client.get_host_keys().add(host, key.get_name(), key)
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(
        hostname=host, username=username, password=password,
        allow_agent=False, look_for_keys=False, timeout=15,
        banner_timeout=20, auth_timeout=20,
    )
    return client


def run(client, command, password, timeout=60, check=True):
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout, get_pty=False)
    stdin.write(password + "\n")
    stdin.flush()
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    code = stdout.channel.recv_exit_status()
    if check and code:
        raise RuntimeError(f"Remote command failed ({code}): {(out + err).strip()[-3000:]}")
    return code, out, err


def inspect(client, password):
    command = """sudo -S -p '' bash -c '
. /etc/os-release
printf "OS=%s\\n" "$PRETTY_NAME"
printf "VERSION=%s\\n" "$VERSION_ID"
printf "ROOT_FREE_GB="
df -BG --output=avail / | tail -1 | tr -cd "0-9"
printf "\\n"
printf "NVIDIA_PCI="
found=no
for d in /sys/bus/pci/devices/*; do
  if [ -r "$d/vendor" ] && [ "$(cat "$d/vendor")" = 0x10de ]; then found=yes; break; fi
done
printf "%s\\n" "$found"
printf "MEMORY_KB="
grep "^MemTotal:" /proc/meminfo | cut -d: -f2 | tr -cd "0-9"
printf "\\n"
printf "ARCH=%s\\n" "$(dpkg --print-architecture)"
'"""
    _, out, _ = run(client, command, password)
    values = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    return values, out


def load_storage_settings():
    """Return validated private storage settings, or None when not configured."""
    config_path = PRIVATE / "storage.json"
    if not config_path.is_file():
        return None
    try:
        storage = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read private/storage.json: {exc}") from exc
    share = str(storage.get("Share") or "").strip().replace("\\", "/")
    username = str(storage.get("Username") or "").strip()
    password = str(storage.get("Password") or "")
    vhdx_path = str(storage.get("Vhdx") or "") if storage.get("MountVhdx", True) else ""
    if not re.fullmatch(r"//[^/]+/[^/]+", share) or not username or not password:
        raise RuntimeError("private/storage.json must contain a valid SMB Share, Username and Password.")
    if any("\n" in value or "\r" in value for value in (share, username, password, vhdx_path)):
        raise RuntimeError("Storage configuration values cannot contain line breaks.")
    if vhdx_path and not re.fullmatch(r"(?i)H:\\.+\.vhdx", vhdx_path):
        raise RuntimeError("Vhdx must be an H: path ending in .vhdx, for example H:\\NTFS.vhdx.")
    return {"share": share, "username": username, "password": password, "vhdx_path": vhdx_path}


def stage(client, username, password, desktop_password, sunshine_password):
    storage = load_storage_settings()
    env_lines = [
        f"VAST_DESKTOP_PASSWORD={shlex.quote(desktop_password)}",
        f"VAST_SUNSHINE_PASSWORD={shlex.quote(sunshine_password)}",
        "VAST_TIMEZONE='Europe/Berlin'",
        "VAST_KEYBOARD='de'",
    ]
    if storage:
        env_lines.extend((
            f"VAST_SMB_SHARE={shlex.quote(storage['share'])}",
            f"VAST_SMB_USERNAME={shlex.quote(storage['username'])}",
            f"VAST_SMB_PASSWORD={shlex.quote(storage['password'])}",
            f"VAST_VHDX_PATH={shlex.quote(storage['vhdx_path'])}",
        ))
    sftp = client.open_sftp()
    uploads = {
        "/tmp/vast-gaming-hetzner-provision": STAGE_SCRIPT,
        "/tmp/vast-gaming-hetzner-provision.service": SERVICE_UNIT,
        "/tmp/vast-gaming-ubuntu-setup.sh": SETUP_SCRIPT.read_text(encoding="utf-8"),
        "/tmp/vast-gaming-sunshine-web.sh": (ROOT / "ubuntu-sunshine-web.sh").read_text(encoding="utf-8"),
        "/tmp/vast-gaming-sunshine-pairing-reset.sh": (ROOT / "ubuntu-sunshine-pairing-reset.sh").read_text(encoding="utf-8"),
        "/tmp/vast-gaming-storage-setup.sh": (ROOT / "ubuntu-storage.sh").read_text(encoding="utf-8"),
        "/tmp/vast-gaming-hetzner.env": "\n".join(env_lines) + "\n",
    }
    for remote, content in uploads.items():
        with sftp.file(remote, "w") as handle:
            handle.write(content)
        sftp.chmod(remote, 0o600 if remote.endswith(".env") else 0o700)
    sftp.close()

    # Sudo reads its password from the encrypted SSH channel; it never enters a shell argument.
    install = "sudo -S -p '' bash -c 'systemctl disable --now vast-gaming-hetzner-provision.service 2>/dev/null || true; systemctl reset-failed vast-gaming-hetzner-provision.service 2>/dev/null || true; install -o root -g root -m 0755 /tmp/vast-gaming-hetzner-provision /usr/local/sbin/vast-gaming-hetzner-provision; install -o root -g root -m 0644 /tmp/vast-gaming-hetzner-provision.service /etc/systemd/system/vast-gaming-hetzner-provision.service; install -o root -g root -m 0755 /tmp/vast-gaming-ubuntu-setup.sh /usr/local/sbin/vast-gaming-ubuntu-setup.sh; install -o root -g root -m 0755 /tmp/vast-gaming-sunshine-web.sh /usr/local/sbin/vast-gaming-sunshine-web.sh; install -o root -g root -m 0755 /tmp/vast-gaming-sunshine-pairing-reset.sh /usr/local/sbin/vast-sunshine-pairing-reset; install -o root -g root -m 0755 /tmp/vast-gaming-storage-setup.sh /usr/local/sbin/vast-gaming-storage-setup.sh; install -o root -g root -m 0600 /tmp/vast-gaming-hetzner.env /etc/vast-gaming-hetzner.env; rm -f /tmp/vast-gaming-hetzner-provision /tmp/vast-gaming-hetzner-provision.service /tmp/vast-gaming-ubuntu-setup.sh /tmp/vast-gaming-sunshine-web.sh /tmp/vast-gaming-sunshine-pairing-reset.sh /tmp/vast-gaming-storage-setup.sh /tmp/vast-gaming-hetzner.env; systemctl daemon-reload; systemctl enable vast-gaming-hetzner-provision.service; systemctl start --no-block vast-gaming-hetzner-provision.service'"
    _, out, err = run(client, install, password, timeout=90)
    return (out + err).strip()


def repair_sunshine(client, ssh_password, sunshine_password):
    """Set first-run credentials and refresh Sunshine's trusted browser origins."""
    helper_path = ROOT / "ubuntu-sunshine-web.sh"
    if not helper_path.is_file():
        raise FileNotFoundError("ubuntu-sunshine-web.sh is missing from this repository checkout.")
    sftp = client.open_sftp()
    with sftp.file("/tmp/vast-gaming-sunshine-web.sh", "w") as handle:
        handle.write(helper_path.read_text(encoding="utf-8"))
    sftp.chmod("/tmp/vast-gaming-sunshine-web.sh", 0o600)
    with sftp.file("/tmp/vast-gaming-sunshine.env", "w") as handle:
        handle.write(f"VAST_SUNSHINE_PASSWORD='{sunshine_password}'\n")
    sftp.chmod("/tmp/vast-gaming-sunshine.env", 0o600)
    sftp.close()

    command = "sudo -S -p '' bash -c 'set -e; install -o root -g root -m 0755 /tmp/vast-gaming-sunshine-web.sh /usr/local/sbin/vast-gaming-sunshine-web.sh; install -o root -g root -m 0600 /tmp/vast-gaming-sunshine.env /root/vast-gaming-sunshine.env; rm -f /tmp/vast-gaming-sunshine-web.sh /tmp/vast-gaming-sunshine.env; set -a; source /root/vast-gaming-sunshine.env; set +a; bash /usr/local/sbin/vast-gaming-sunshine-web.sh; rm -f /root/vast-gaming-sunshine.env'"
    code, out, err = run(client, command, ssh_password, timeout=90, check=False)
    if code:
        raise RuntimeError(f"Sunshine configuration failed with exit code {code}: {(out + err).strip()[-1500:]}")
    return (out + err).strip()


def reset_sunshine_pairing(client, ssh_password):
    """Back up Sunshine state, clear paired client certificates, and restart it."""
    helper_path = ROOT / "ubuntu-sunshine-pairing-reset.sh"
    if not helper_path.is_file():
        raise FileNotFoundError("ubuntu-sunshine-pairing-reset.sh is missing from this repository checkout.")
    sftp = client.open_sftp()
    with sftp.file("/tmp/vast-sunshine-pairing-reset.sh", "w") as handle:
        handle.write(helper_path.read_text(encoding="utf-8"))
    sftp.chmod("/tmp/vast-sunshine-pairing-reset.sh", 0o600)
    sftp.close()
    command = "sudo -S -p '' bash -c 'install -o root -g root -m 0755 /tmp/vast-sunshine-pairing-reset.sh /usr/local/sbin/vast-sunshine-pairing-reset; rm -f /tmp/vast-sunshine-pairing-reset.sh; /usr/local/sbin/vast-sunshine-pairing-reset'"
    code, out, err = run(client, command, ssh_password, timeout=60, check=False)
    if code:
        raise RuntimeError(f"Sunshine pairing reset failed with exit code {code}: {(out + err).strip()[-1500:]}")
    return (out + err).strip()


def repair_firefox(client, ssh_password):
    """Install or repair Ubuntu Firefox while preserving the desktop profile."""
    helper_path = ROOT / "ubuntu-firefox-repair.sh"
    if not helper_path.is_file():
        raise FileNotFoundError("ubuntu-firefox-repair.sh is missing from this repository checkout.")
    sftp = client.open_sftp()
    with sftp.file("/tmp/vast-gaming-firefox-repair.sh", "w") as handle:
        handle.write(helper_path.read_text(encoding="utf-8"))
    sftp.chmod("/tmp/vast-gaming-firefox-repair.sh", 0o600)
    sftp.close()
    command = "sudo -S -p '' bash -c 'install -o root -g root -m 0755 /tmp/vast-gaming-firefox-repair.sh /usr/local/sbin/vast-gaming-firefox-repair; rm -f /tmp/vast-gaming-firefox-repair.sh; /usr/local/sbin/vast-gaming-firefox-repair'"
    code, out, err = run(client, command, ssh_password, timeout=600, check=False)
    if code:
        raise RuntimeError(f"Firefox repair failed with exit code {code}: {(out + err).strip()[-2500:]}")
    return (out + err).strip()


def configure_storage(client, ssh_password):
    """Apply the repository's private SMB/VHDX settings to an Ubuntu host."""
    helper_path = ROOT / "ubuntu-storage.sh"
    if not helper_path.is_file():
        raise FileNotFoundError("ubuntu-storage.sh is missing from this repository checkout.")
    storage = load_storage_settings()
    if not storage:
        raise FileNotFoundError("private/storage.json is missing. Copy storage.example.json there and fill in the SMB credentials.")

    env_content = "\n".join((
        f"export VAST_SMB_SHARE={shlex.quote(storage['share'])}",
        f"export VAST_SMB_USERNAME={shlex.quote(storage['username'])}",
        f"export VAST_SMB_PASSWORD={shlex.quote(storage['password'])}",
        f"export VAST_VHDX_PATH={shlex.quote(storage['vhdx_path'])}",
        "",
    ))
    sftp = client.open_sftp()
    with sftp.file("/tmp/vast-gaming-storage.env", "w") as handle:
        handle.write(env_content)
    sftp.chmod("/tmp/vast-gaming-storage.env", 0o600)
    with sftp.file("/tmp/vast-gaming-storage.sh", "w") as handle:
        handle.write(helper_path.read_text(encoding="utf-8"))
    sftp.chmod("/tmp/vast-gaming-storage.sh", 0o600)
    sftp.close()

    command = "sudo -S -p '' bash -c 'set -e; trap \"rm -f /tmp/vast-gaming-storage.env /tmp/vast-gaming-storage.sh\" EXIT; install -o root -g root -m 0755 /tmp/vast-gaming-storage.sh /usr/local/sbin/vast-gaming-storage-setup.sh; source /tmp/vast-gaming-storage.env; bash /usr/local/sbin/vast-gaming-storage-setup.sh'"
    code, out, err = run(client, command, ssh_password, timeout=1800, check=False)
    output = (out + err).strip()
    output = output.replace(storage["password"], "[redacted]")
    if code:
        raise RuntimeError(f"SMB/VHDX setup failed with exit code {code}: {output[-2500:]}")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="Hetzner server IP or DNS name")
    parser.add_argument("username", help="SSH username, usually root")
    parser.add_argument("--yes", action="store_true", help="Skip the final deployment confirmation")
    parser.add_argument("--stop-failed-service", action="store_true",
                        help="Stop and disable the remote provisioning worker without making other changes")
    parser.add_argument("--repair-sunshine", action="store_true",
                        help="Set Sunshine Web UI credentials and refresh allowed IP origins on an already provisioned host")
    parser.add_argument("--reset-sunshine-pairing", action="store_true",
                        help="Back up Sunshine state, unpair every Moonlight client, and restart Sunshine")
    parser.add_argument("--repair-firefox", action="store_true",
                        help="Install or repair Firefox on an already provisioned Ubuntu desktop without resetting its profile")
    parser.add_argument("--configure-storage", action="store_true",
                        help="Configure the SMB share and optional VHDX from private/storage.json on an already provisioned Ubuntu host")
    args = parser.parse_args()
    if not SETUP_SCRIPT.is_file():
        parser.error("ubuntu-setup.sh is missing from this project directory")

    PRIVATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    password = getpass.getpass(f"SSH password for {args.username}@{args.host}: ")
    if not password:
        parser.error("SSH password cannot be empty")
    hosts = read_known_hosts()
    entry = hosts.get(args.host)
    expected = {"type": entry["type"], "key": entry["key"]} if entry else None
    client = connect(args.host, args.username, password, expected)
    try:
        if args.stop_failed_service:
            command = """sudo -S -p '' bash -c 'was_active=no; if systemctl is-active --quiet vast-gaming-hetzner-provision.service; then was_active=yes; fi; systemctl disable --now vast-gaming-hetzner-provision.service >/dev/null 2>&1 || true; systemctl reset-failed vast-gaming-hetzner-provision.service >/dev/null 2>&1 || true; if systemctl is-active --quiet vast-gaming-hetzner-provision.service; then echo VAST_STOP_RESULT=FAILED; systemctl status --no-pager vast-gaming-hetzner-provision.service; exit 1; fi; if [ "$was_active" = yes ]; then echo VAST_STOP_RESULT=STOPPED; else echo VAST_STOP_RESULT=ALREADY_STOPPED; fi; echo VAST_STOP_ENABLED=$(systemctl is-enabled vast-gaming-hetzner-provision.service 2>/dev/null || echo no); echo ---RECENT_LOG---; tail -n 12 /var/log/vast-gaming-hetzner-provision.log 2>/dev/null || true'"""
            _, out, err = run(client, command, password, timeout=60, check=False)
            marker = next((line.strip() for line in out.splitlines()
                           if line.strip().startswith("VAST_STOP_RESULT=")), "")
            if marker == "VAST_STOP_RESULT=STOPPED":
                print("STOP CONFIRMED: the remote provisioning worker was running and is now stopped.")
            elif marker == "VAST_STOP_RESULT=ALREADY_STOPPED":
                print("STOP CONFIRMED: the remote provisioning worker was already stopped; it is now disabled.")
            else:
                print("STOP NOT CONFIRMED: check the service output below before continuing.")
            print("The worker is disabled, so it will not resume automatically at boot.")
            print("To continue provisioning, rerun the normal command below and confirm with PROVISION:")
            print(f"  python provision-hetzner.py {args.host} {args.username}")
            if out.strip():
                print("\nRemote result and recent log:\n" + out.strip())
            if err.strip():
                print(err.strip())
            if "VAST_STOP_RESULT=FAILED" in out or not marker:
                return 1
            return 0

        if args.repair_sunshine:
            sunshine_password = secrets.token_urlsafe(24)
            output = repair_sunshine(client, password, sunshine_password)
            save_private(PRIVATE / "hetzner-sunshine-login.json", {
                "host": args.host,
                "username": "vast",
                "password": sunshine_password,
                "note": "Generated by provision-hetzner.py for the Sunshine Web UI.",
            })
            print("Sunshine Web UI repair completed.")
            print("The UI is allowed from any source IP; browser origins are synchronized with the server's public and Tailscale addresses.")
            print("Login: username `vast`; the generated password is stored in private/hetzner-sunshine-login.json.")
            print(f"Open https://{args.host}:47990 and log in using that file. Accept Sunshine's local certificate warning if prompted.")
            if output:
                print(output)
            return 0

        if args.reset_sunshine_pairing:
            print("This clears every paired Moonlight client from Sunshine. They will all need to pair again.")
            if input("Type UNPAIR ALL to continue: ").strip() != "UNPAIR ALL":
                print("Cancelled; Sunshine client pairings were not changed.")
                return 0
            output = reset_sunshine_pairing(client, password)
            print("Sunshine client pairing reset completed.")
            print("In Moonlight, remove the old Hetzner host entry, add the server again using one address, and complete PIN pairing.")
            if output:
                print("\n" + output)
            return 0

        if args.repair_firefox:
            output = repair_firefox(client, password)
            print("Firefox installation/repair completed; the existing Firefox profile was preserved.")
            print("Try Firefox from the vast desktop. If it still crashes, capture the terminal output or the newest report under /home/vast/.mozilla/firefox/*/crashes/.")
            if output:
                print("\n" + output)
            return 0

        if args.configure_storage:
            output = configure_storage(client, password)
            print("SMB/VHDX setup completed using the local private/storage.json settings.")
            print("The share is configured for boot-time mounting at /mnt/hetzner-storage-box; the optional NTFS VHDX is mounted read/write at /mnt/hetzner-vhdx.")
            print("Manual mount command on the server: sudo /usr/local/sbin/hetzner-vhdx-mount.sh")
            print("Setup log: /var/log/vast-gaming-storage-setup.log")
            if output:
                print("\n" + output)
            return 0

        info, raw = inspect(client, password)
        print("\nRead-only server preflight:\n" + raw.strip())
        if info.get("VERSION") not in {"26.04", "26.10"}:
            raise RuntimeError("This provisioner supports Ubuntu 26.04 or 26.10 only.")
        if info.get("ARCH") != "amd64":
            raise RuntimeError("This setup currently supports amd64 hosts only.")
        if info.get("NVIDIA_PCI") != "yes":
            raise RuntimeError("No NVIDIA PCI device was detected. No changes were made; Sunshine can run, but this gaming setup needs an NVIDIA GPU for the requested driver and NVENC path.")
        try:
            free_gb = int(info.get("ROOT_FREE_GB", "0"))
        except ValueError:
            free_gb = 0
        if free_gb < 30:
            raise RuntimeError(f"Only {free_gb} GB is free on /; at least 30 GB is needed for the desktop and release upgrade.")

        print("\nPlanned actions: upgrade 26.04 to 26.10 if needed; install current Ubuntu NVIDIA driver, Xfce/X11, a 1080p virtual display, Tailscale and Sunshine; reboot as needed.")
        print("Ubuntu 26.10 is an interim release with support through July 2027.")
        if not args.yes and input("Proceed with these system changes? Type PROVISION: ").strip() != "PROVISION":
            print("Cancelled; no changes were made.")
            return 0

        desktop_password = secrets.token_urlsafe(18)
        sunshine_password = secrets.token_urlsafe(24)
        message = stage(client, args.username, password, desktop_password, sunshine_password)
        save_private(LOGIN_FILE, {
            "host": args.host,
            "username": "vast",
            "password": desktop_password,
            "note": "Generated by provision-hetzner.py for the Linux desktop account.",
        })
        save_private(PRIVATE / "hetzner-sunshine-login.json", {
            "host": args.host,
            "username": "vast",
            "password": sunshine_password,
            "note": "Generated by provision-hetzner.py for the Sunshine Web UI.",
        })
        print("\n" + (message or "Provisioning service started."))
        print(f"Desktop login will be saved locally in {LOGIN_FILE}.")
        print(f"Remote progress log: {REMOTE_LOG}")
        print("Waiting for the server to finish. This can take 30–90 minutes and includes a release-upgrade reboot.")

        deadline = time.monotonic() + 2 * 60 * 60
        last_log = ""
        while time.monotonic() < deadline:
            time.sleep(20)
            try:
                client.close()
            except Exception:
                pass
            try:
                client = connect(args.host, args.username, password, expected)
            except Exception:
                continue
            code, out, _ = run(
                client,
                f"sudo -S -p '' tail -n 18 {REMOTE_LOG}",
                password, timeout=30, check=False,
            )
            if out and out != last_log:
                print("\n--- Server setup log ---\n" + out.rstrip())
                last_log = out
            if "VAST_HETZNER_SETUP=complete" in out:
                print("\nProvisioning completed. Tailscale is installed but not signed in; complete Tailscale and Moonlight pairing next.")
                return 0
            if "VAST_HETZNER_SETUP=error" in out:
                raise RuntimeError("The remote provisioning worker stopped on an error. Review the log above; no automatic retry was started.")
        raise TimeoutError(f"Provisioning is still running or needs attention. Inspect {REMOTE_LOG} on the server; do not start a second run.")
    finally:
        client.close()
        password = ""


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nStopped waiting. The remote systemd provisioning service will continue; inspect its log before retrying.", file=sys.stderr)
        raise SystemExit(130)
