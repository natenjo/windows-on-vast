#!/usr/bin/env bash
# Install Sunshine and Tailscale in an existing Simplepod Ubuntu 24.04 Docker desktop.
# No systemd is available here, so supervisord keeps both programs running.
# Tailscale is started in userspace mode; it is not transparent VPN networking.
set -Eeuo pipefail

[[ $EUID -eq 0 ]] || { echo "Run as root." >&2; exit 1; }
[[ -d /home/ubuntu/Desktop && -S /tmp/.X11-unix/X20 && -r /home/ubuntu/.Xauthority ]] || {
  echo "Expected the existing ubuntu X11 desktop on display :20." >&2; exit 1;
}
[[ -f /root/simplepod-storage.json && -f /root/simplepod-sunshine-login.json ]] || {
  echo "Root-only setup JSON files are missing." >&2; exit 1;
}
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04* ]] || { echo "Expected Ubuntu 24.04." >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
LOG=/var/log/simplepod-gaming-setup.log
exec > >(tee -a "$LOG") 2>&1
log() { printf '\n[%s] %s\n' "$(date --iso-8601=seconds)" "$*"; }
trap 'rc=$?; log "Setup finished with exit code $rc."' EXIT

log "Installing container-compatible utilities."
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl gnupg supervisor cifs-utils qemu-utils ntfs-3g kio-extras sshfs

log "Installing Sunshine from LizardByte's official stable Ubuntu repository."
curl -1sLf 'https://dl.cloudsmith.io/public/lizardbyte/stable/cfg/setup/bash.deb.sh' | bash
apt-get update
apt-get install -y sunshine

log "Installing Tailscale packages from the official installer."
curl -fsSL https://tailscale.com/install.sh | sh
command -v tailscaled >/dev/null 2>&1 || { echo "tailscaled binary missing after install." >&2; exit 1; }

log "Writing protected storage configuration."
python3 - <<'PY'
import json, os, re
from grp import getgrnam
from pathlib import Path
storage = json.loads(Path('/root/simplepod-storage.json').read_text(encoding='utf-8'))
share = str(storage.get('Share') or '').strip().replace('\\', '/')
username = str(storage.get('Username') or '').strip()
password = str(storage.get('Password') or '')
raw = str(storage.get('Vhdx') or '') if storage.get('MountVhdx', True) else ''
if not re.fullmatch(r'//[^/]+/[^/]+', share) or not username or not password:
    raise SystemExit('Saved SMB configuration is incomplete.')
if any('\n' in value or '\r' in value for value in (share, username, password, raw)):
    raise SystemExit('Storage settings cannot contain line breaks.')
if raw and not re.fullmatch(r'(?i)H:\\.+\.vhdx', raw):
    raise SystemExit('Saved VHDX path must be an H: path ending in .vhdx.')
relative = raw[2:].replace('\\', '/').lstrip('/') if raw else ''
if '..' in relative:
    raise SystemExit('VHDX path cannot contain parent-directory components.')
cred = Path('/etc/hetzner-storage-box.credentials')
cred.write_text(f'username={username}\npassword={password}\n', encoding='utf-8')
os.chmod(cred, 0o600)
conf = Path('/etc/default/simplepod-storage')
conf.write_text(f'SMB_SHARE={share}\nVHDX_FILE=/mnt/hetzner-storage-box/{relative}\n', encoding='utf-8')
os.chmod(conf, 0o600)
endpoint = Path('/etc/default/simplepod-storage-sftp')
host = share[2:].split('/', 1)[0]
endpoint.write_text(f'SFTP_HOST={host}\nSFTP_USER={username}\n', encoding='utf-8')
os.chown(endpoint, 0, getgrnam('ubuntu').gr_gid)
os.chmod(endpoint, 0o640)
PY

log "Installing the mount helper and desktop launchers."
cat > /usr/local/sbin/simplepod-storage-mount.sh <<'MOUNT_HELPER'
#!/usr/bin/env bash
set -Eeuo pipefail
. /etc/default/simplepod-storage
credentials=/etc/hetzner-storage-box.credentials
share_mount=/mnt/hetzner-storage-box
vhdx_mount=/mnt/hetzner-vhdx
mode=${1-}
log() { printf '\n[%s] %s\n' "$(date --iso-8601=seconds)" "$*"; }
if [[ "$mode" == --unmount ]]; then
  mountpoint -q "$vhdx_mount" && umount "$vhdx_mount" || true
  [[ ! -b /dev/nbd0 ]] || qemu-nbd --disconnect /dev/nbd0 >/dev/null 2>&1 || true
  mountpoint -q "$share_mount" && umount "$share_mount" || true
  exit 0
fi
install -d -m 0755 "$share_mount" "$vhdx_mount"
if ! grep -Eq '(^|[[:space:]])cifs$' /proc/filesystems; then
  modprobe cifs 2>/dev/null || true
fi
if ! grep -Eq '(^|[[:space:]])cifs$' /proc/filesystems; then
  echo "CIFS is not exposed by this container's host kernel. Ask Simplepod to expose CIFS and permit mounts." >&2
  exit 2
fi
if ! mountpoint -q "$share_mount"; then
  mount -t cifs "$SMB_SHARE" "$share_mount" -o "credentials=$credentials,vers=3.1.1,iocharset=utf8,uid=$(id -u ubuntu),gid=$(id -g ubuntu),file_mode=0660,dir_mode=0770"
fi
[[ -f "$VHDX_FILE" ]] || { echo "VHDX not found on the share: $VHDX_FILE" >&2; exit 3; }
mountpoint -q "$vhdx_mount" && { echo "VHDX is already mounted."; exit 0; }
if [[ ! -b /dev/nbd0 ]]; then modprobe nbd max_part=16 2>/dev/null || true; fi
if [[ ! -b /dev/nbd0 ]]; then
  echo "SMB is mounted, but /dev/nbd0 is absent and the NBD kernel module cannot be loaded here." >&2
  echo "Ask Simplepod to pass through an NBD device/module." >&2
  exit 4
fi
if ! attach_output=$(qemu-nbd --connect=/dev/nbd0 "$VHDX_FILE" 2>&1); then
  printf '%s\n' "$attach_output" >&2
  echo "Check that no other VM or PC has this VHDX open read/write." >&2
  exit 5
fi
udevadm settle
device=
for candidate in /dev/nbd0p* /dev/nbd0; do
  [[ -b "$candidate" ]] || continue
  [[ "$(blkid -s TYPE -o value "$candidate" 2>/dev/null || true)" == ntfs ]] && { device=$candidate; break; }
done
[[ -n "$device" ]] || { echo "No NTFS partition found in VHDX." >&2; exit 6; }
if grep -qw ntfs3 /proc/filesystems; then
  mount -t ntfs3 -o rw "$device" "$vhdx_mount"
elif [[ -c /dev/fuse ]]; then
  ntfs-3g -o rw "$device" "$vhdx_mount"
else
  echo "NTFS3 and /dev/fuse are unavailable in this container." >&2
  exit 7
fi
echo "Mounted the VHDX read/write at $vhdx_mount."
MOUNT_HELPER
chmod 0755 /usr/local/sbin/simplepod-storage-mount.sh

cat > /home/ubuntu/Desktop/hetzner-storage-mount.sh <<'DESKTOP_SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
if [[ ! -t 0 ]] && command -v konsole >/dev/null 2>&1; then
  exec konsole -e sudo /usr/local/sbin/simplepod-storage-mount.sh
fi
exec sudo /usr/local/sbin/simplepod-storage-mount.sh
DESKTOP_SCRIPT
cat > /home/ubuntu/Desktop/Hetzner-Storage-Mount.desktop <<'DESKTOP_ENTRY'
[Desktop Entry]
Type=Application
Name=Mount Hetzner Storage
Comment=Mount SMB share and its NTFS VHDX
Exec=konsole -e sudo /usr/local/sbin/simplepod-storage-mount.sh
Icon=folder-network
Terminal=false
Categories=System;
DESKTOP_ENTRY

cat > /usr/local/bin/simplepod-storage-sftp.sh <<'SFTP_HELPER'
#!/usr/bin/env bash
set -Eeuo pipefail
. /etc/default/simplepod-storage-sftp
[[ -n "$SFTP_HOST" && -n "$SFTP_USER" ]] || { echo "Storage Box endpoint is incomplete." >&2; exit 1; }
exec dolphin "sftp://${SFTP_USER}@${SFTP_HOST}:23/"
SFTP_HELPER
chmod 0755 /usr/local/bin/simplepod-storage-sftp.sh

cat > /home/ubuntu/Desktop/hetzner-storage-sftp.sh <<'SFTP_DESKTOP_SCRIPT'
#!/usr/bin/env bash
exec /usr/local/bin/simplepod-storage-sftp.sh
SFTP_DESKTOP_SCRIPT
cat > /home/ubuntu/Desktop/Hetzner-Storage-SFTP.desktop <<'SFTP_DESKTOP_ENTRY'
[Desktop Entry]
Type=Application
Name=Open Hetzner Storage (SFTP)
Comment=Browse Storage Box files over SSH without a filesystem mount
Exec=/usr/local/bin/simplepod-storage-sftp.sh
Icon=folder-network
Terminal=false
Categories=Network;FileTransfer;
SFTP_DESKTOP_ENTRY
cat > /usr/local/bin/simplepod-storage-sshfs.sh <<'SSHFS_HELPER'
#!/usr/bin/env bash
set -Eeuo pipefail
. /etc/default/simplepod-storage-sftp
host=$SFTP_HOST
user=$SFTP_USER
mount_dir=${HOME}/Hetzner-Storage-Box
[[ -n "$host" && -n "$user" ]] || { echo "Storage Box host could not be read from configuration." >&2; exit 1; }
if [[ "${1-}" == --unmount ]]; then
  if mountpoint -q "$mount_dir"; then fusermount3 -u "$mount_dir"; echo "Unmounted $mount_dir."; else echo "The SSHFS share is not mounted."; fi
  exit 0
fi
if [[ ! -c /dev/fuse ]]; then
  echo "SSHFS is installed and FUSE is registered by the kernel, but /dev/fuse is not exposed to this container." >&2
  echo "Ask SimplePod to pass through /dev/fuse and permit FUSE mounts, then try again." >&2
  [[ ! -t 0 ]] || read -r -p "Press Enter to close... " _
  exit 2
fi
mkdir -p "$mount_dir"
if ! mountpoint -q "$mount_dir"; then
  echo "Connecting to ${user}@${host}:23. SSHFS will prompt for the Storage Box SSH password if no key is available."
  sshfs -p 23 -o reconnect,ServerAliveInterval=15,ServerAliveCountMax=3 "${user}@${host}:/" "$mount_dir"
fi
echo "Storage Box mounted at $mount_dir."
exec dolphin "$mount_dir"
SSHFS_HELPER
chmod 0755 /usr/local/bin/simplepod-storage-sshfs.sh
cat > /home/ubuntu/Desktop/Hetzner-Storage-SSHFS.desktop <<'SSHFS_DESKTOP_ENTRY'
[Desktop Entry]
Type=Application
Name=Mount Hetzner Storage (SSHFS)
Comment=Mount Storage Box over SSHFS and open it in Dolphin
Exec=konsole -e /usr/local/bin/simplepod-storage-sshfs.sh
Icon=folder-network
Terminal=false
Categories=Network;FileTransfer;
SSHFS_DESKTOP_ENTRY
chown ubuntu:ubuntu /home/ubuntu/Desktop/hetzner-storage-mount.sh /home/ubuntu/Desktop/Hetzner-Storage-Mount.desktop /home/ubuntu/Desktop/hetzner-storage-sftp.sh /home/ubuntu/Desktop/Hetzner-Storage-SFTP.desktop
chown ubuntu:ubuntu /home/ubuntu/Desktop/Hetzner-Storage-SSHFS.desktop
chmod 0755 /home/ubuntu/Desktop/hetzner-storage-mount.sh /home/ubuntu/Desktop/Hetzner-Storage-Mount.desktop /home/ubuntu/Desktop/hetzner-storage-sftp.sh /home/ubuntu/Desktop/Hetzner-Storage-SFTP.desktop /home/ubuntu/Desktop/Hetzner-Storage-SSHFS.desktop

log "Configuring Sunshine Web UI login and WAN origin policy."
SUN_USER=$(python3 -c "import json; print(json.load(open('/root/simplepod-sunshine-login.json'))['username'])")
SUN_PASS=$(python3 -c "import json; print(json.load(open('/root/simplepod-sunshine-login.json'))['password'])")
[[ -n "$SUN_USER" && -n "$SUN_PASS" ]] || { echo "Sunshine login JSON is incomplete." >&2; exit 1; }
install -d -o ubuntu -g ubuntu -m 0700 /home/ubuntu/.config/sunshine
SUN_CONF=/home/ubuntu/.config/sunshine/sunshine.conf
touch "$SUN_CONF"
if grep -q '^origin_web_ui_allowed[[:space:]]*=' "$SUN_CONF"; then
  sed -i 's/^origin_web_ui_allowed[[:space:]]*=.*/origin_web_ui_allowed = wan/' "$SUN_CONF"
else
  printf '\norigin_web_ui_allowed = wan\n' >> "$SUN_CONF"
fi
chown ubuntu:ubuntu "$SUN_CONF"
chmod 0600 "$SUN_CONF"
runuser -u ubuntu -- env HOME=/home/ubuntu DISPLAY=:20 XAUTHORITY=/home/ubuntu/.Xauthority /usr/bin/sunshine --creds "$SUN_USER" "$SUN_PASS" >/dev/null 2>&1
unset SUN_PASS

log "Configuring Sunshine and Tailscale userspace services under supervisord."
install -d -o ubuntu -g ubuntu -m 0700 /home/ubuntu/.local/state/sunshine
cat > /etc/supervisor/conf.d/sunshine.conf <<'SUPERVISOR_SUNSHINE'
[program:sunshine]
command=/usr/bin/sunshine
directory=/home/ubuntu
user=ubuntu
autostart=true
autorestart=true
startsecs=5
startretries=10
stopsignal=TERM
stopwaitsecs=10
environment=HOME="/home/ubuntu",USER="ubuntu",DISPLAY=":20",XAUTHORITY="/home/ubuntu/.Xauthority",XDG_RUNTIME_DIR="/tmp/runtime-ubuntu"
stdout_logfile=/home/ubuntu/.local/state/sunshine/supervisor.log
stderr_logfile=/home/ubuntu/.local/state/sunshine/supervisor-error.log
SUPERVISOR_SUNSHINE
install -d -o ubuntu -g ubuntu -m 0700 /home/ubuntu/.local/state/tailscale /home/ubuntu/.local/run
TAILSCALED=$(command -v tailscaled)
cat > /etc/supervisor/conf.d/tailscaled-userspace.conf <<SUPERVISOR_TAILSCALE
[program:tailscaled-userspace]
command=$TAILSCALED --tun=userspace-networking --socks5-server=127.0.0.1:1055 --outbound-http-proxy-listen=127.0.0.1:1055 --state=/home/ubuntu/.local/state/tailscale/tailscaled.state --socket=/home/ubuntu/.local/run/tailscaled.sock
user=ubuntu
autostart=true
autorestart=true
startsecs=5
startretries=10
stopsignal=TERM
stopwaitsecs=10
environment=HOME="/home/ubuntu",USER="ubuntu"
stdout_logfile=/home/ubuntu/.local/state/tailscale/supervisor.log
stderr_logfile=/home/ubuntu/.local/state/tailscale/supervisor-error.log
SUPERVISOR_TAILSCALE
supervisorctl reread
supervisorctl update
sleep 3
supervisorctl status sunshine tailscaled-userspace || true
ss -ltnup | grep -E ':(47984|47989|47990|48010|1055)([[:space:]]|$)' || true
if [[ -c /dev/uinput ]]; then
  log "/dev/uinput is present."
else
  log "WARNING: /dev/uinput is absent; Moonlight keyboard/mouse/gamepad injection may not work until Simplepod passes it through."
fi
if grep -Eq '(^|[[:space:]])cifs$' /proc/filesystems && [[ -b /dev/nbd0 ]]; then
  /usr/local/sbin/simplepod-storage-mount.sh || log "Storage mount failed; run the desktop helper for its diagnostic."
else
  log "Mount helper is ready, but CIFS and/or NBD support is missing in this container."
fi
rm -f /root/simplepod-storage.json /root/simplepod-sunshine-login.json
log "Setup complete; staged root copies of credentials have been removed."
