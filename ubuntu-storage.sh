#!/usr/bin/env bash
# Configure the optional Hetzner SMB share and writable NTFS VHDX for Ubuntu.
# Called by the local Wizard over SSH. Secrets arrive only through stdin and
# are stored in a root-only credentials file, never in the repository.
set -Eeuo pipefail

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a

LOG_FILE=/var/log/vast-gaming-storage-setup.log
exec > >(tee -a "$LOG_FILE") 2>&1
trap 'rc=$?; printf "[%s] ERROR: storage setup exited with status %s at line %s.\n" "$(date --iso-8601=seconds)" "$rc" "$LINENO"; exit "$rc"' ERR
log() { printf '\n[%s] %s\n' "$(date --iso-8601=seconds)" "$*"; }

SHARE=${VAST_SMB_SHARE:?VAST_SMB_SHARE must be set}
USERNAME=${VAST_SMB_USERNAME:?VAST_SMB_USERNAME must be set}
PASSWORD=${VAST_SMB_PASSWORD:?VAST_SMB_PASSWORD must be set}
WINDOWS_VHDX_PATH=${VAST_VHDX_PATH:-}

SHARE=${SHARE//\\//}
[[ "$SHARE" == //*/* && "$SHARE" != *$'\n'* ]] || { echo "Invalid SMB share path." >&2; exit 1; }
[[ "$USERNAME" != *$'\n'* && "$PASSWORD" != *$'\n'* ]] || { echo "Invalid SMB credentials." >&2; exit 1; }

log "Installing CIFS, QEMU NBD, and NTFS utilities."
apt-get update
apt-get install -y cifs-utils qemu-utils ntfs-3g

SHARE_MOUNT=/mnt/hetzner-storage-box
VHDX_MOUNT=/mnt/hetzner-vhdx
CREDENTIALS=/etc/hetzner-storage-box.credentials
install -d -m 0755 "$SHARE_MOUNT" "$VHDX_MOUNT"
umask 077
printf 'username=%s\npassword=%s\n' "$USERNAME" "$PASSWORD" > "$CREDENTIALS"
unset PASSWORD
umask 022

if [[ -n "$WINDOWS_VHDX_PATH" ]]; then
  VHDX_RELATIVE=${WINDOWS_VHDX_PATH#H:}
  VHDX_RELATIVE=${VHDX_RELATIVE#h:}
  VHDX_RELATIVE=${VHDX_RELATIVE//\\//}
  VHDX_RELATIVE=${VHDX_RELATIVE#/}
  [[ -n "$VHDX_RELATIVE" && "$VHDX_RELATIVE" != *..* && "$VHDX_RELATIVE" == *.vhdx ]] || {
    echo "Expected a VHDX path on H:, such as H:\\NTFS.vhdx." >&2
    exit 1
  }
else
  VHDX_RELATIVE=
fi

VAST_UID=$(id -u vast)
VAST_GID=$(id -g vast)
FSTAB_OPTIONS="credentials=$CREDENTIALS,vers=3.1.1,iocharset=utf8,_netdev,nofail,x-systemd.automount,uid=$VAST_UID,gid=$VAST_GID,file_mode=0660,dir_mode=0770"
if ! awk -v target="$SHARE_MOUNT" '$2 == target { found=1 } END { exit !found }' /etc/fstab; then
  printf '%s %s cifs %s 0 0\n' "$SHARE" "$SHARE_MOUNT" "$FSTAB_OPTIONS" >> /etc/fstab
fi

cat > /etc/default/hetzner-vhdx-mount <<EOF
VHDX_FILE="$SHARE_MOUNT/$VHDX_RELATIVE"
EOF
chmod 0600 /etc/default/hetzner-vhdx-mount

if [[ -n "$VHDX_RELATIVE" ]]; then
cat > /usr/local/sbin/hetzner-vhdx-mount.sh <<'MOUNT_SCRIPT'
#!/usr/bin/env bash
set -Eeuo pipefail
. /etc/default/hetzner-vhdx-mount
SHARE_MOUNT=/mnt/hetzner-storage-box
VHDX_MOUNT=/mnt/hetzner-vhdx
log() { printf '\n[%s] %s\n' "$(date --iso-8601=seconds)" "$*"; }

if [[ "${1:-}" == "--unmount" ]]; then
  mountpoint -q "$VHDX_MOUNT" && umount "$VHDX_MOUNT" || true
  qemu-nbd --disconnect /dev/nbd0 >/dev/null 2>&1 || true
  mountpoint -q "$SHARE_MOUNT" && umount "$SHARE_MOUNT" || true
  exit 0
fi

log "Mounting the Hetzner SMB share at $SHARE_MOUNT."
if mountpoint -q "$SHARE_MOUNT"; then
  log "The SMB share is already mounted at $SHARE_MOUNT."
else
  mount "$SHARE_MOUNT"
fi
[[ -f "$VHDX_FILE" ]] || { echo "VHDX not found: $VHDX_FILE" >&2; exit 1; }
if mountpoint -q "$VHDX_MOUNT"; then
  echo "VHDX is already mounted at $VHDX_MOUNT"
  exit 0
fi
modprobe nbd max_part=16
nbd_pid=
if [[ -r /sys/block/nbd0/pid ]]; then
  nbd_pid=$(tr -d '[:space:]' < /sys/block/nbd0/pid)
fi
if [[ ! "$nbd_pid" =~ ^[1-9][0-9]*$ ]]; then
  log "NBD is disconnected (kernel PID value: ${nbd_pid:-empty}); attaching the configured VHDX read/write."
  if ! attach_output=$(qemu-nbd --connect=/dev/nbd0 "$VHDX_FILE" 2>&1); then
    printf '%s\n' "$attach_output" >&2
    if grep -qi 'write.*lock\|lock.*write' <<< "$attach_output"; then
      echo "The VHDX is already open for writing by another process or another machine using this SMB share." >&2
      echo "Detach or shut down every other VM/client using this same VHDX, then retry. Do not force-remove the lock or attach it read/write twice." >&2
    fi
    exit 1
  fi
  [[ -z "$attach_output" ]] || printf '%s\n' "$attach_output"
else
  log "NBD is already connected to process $nbd_pid."
fi
udevadm settle

filesystem_device=
for candidate in /dev/nbd0p* /dev/nbd0; do
  [[ -b "$candidate" ]] || continue
  filesystem=$(blkid -s TYPE -o value "$candidate" 2>/dev/null || true)
  if [[ "$filesystem" == ntfs ]]; then
    filesystem_device=$candidate
    break
  fi
done
[[ -n "$filesystem_device" ]] || { echo "No NTFS partition was found in the VHDX." >&2; exit 1; }
log "Mounting NTFS device $filesystem_device read/write at $VHDX_MOUNT."
mount -t ntfs3 -o rw "$filesystem_device" "$VHDX_MOUNT"
echo "Mounted $filesystem_device read/write at $VHDX_MOUNT"
MOUNT_SCRIPT
chmod 0755 /usr/local/sbin/hetzner-vhdx-mount.sh

cat > /etc/systemd/system/hetzner-vhdx.service <<'UNIT'
[Unit]
Description=Mount Hetzner SMB storage and its NTFS VHDX
Wants=network-online.target
After=network-online.target
RequiresMountsFor=/mnt/hetzner-storage-box

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/hetzner-vhdx-mount.sh
ExecStop=/usr/local/sbin/hetzner-vhdx-mount.sh --unmount
RemainAfterExit=yes
TimeoutStartSec=90
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable hetzner-vhdx.service
chmod 0644 /etc/systemd/system/hetzner-vhdx.service
  /usr/local/sbin/hetzner-vhdx-mount.sh
else
  cat > /usr/local/sbin/hetzner-vhdx-mount.sh <<'SHARE_SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
mountpoint -q /mnt/hetzner-storage-box || mount /mnt/hetzner-storage-box
SHARE_SCRIPT
  chmod 0755 /usr/local/sbin/hetzner-vhdx-mount.sh
  mount "$SHARE_MOUNT"
fi

install -d -o vast -g vast -m 0755 /home/vast/Desktop
cat > /home/vast/Desktop/hetzner-vhdx-mount.sh <<'DESKTOP_SCRIPT'
#!/usr/bin/env bash
# Manually mount the Hetzner share and its configured NTFS VHDX.
set -euo pipefail
sudo /usr/local/sbin/hetzner-vhdx-mount.sh
DESKTOP_SCRIPT
chown vast:vast /home/vast/Desktop/hetzner-vhdx-mount.sh
chmod 0755 /home/vast/Desktop/hetzner-vhdx-mount.sh

echo "Hetzner SMB share and optional VHDX are configured. Credentials are stored in $CREDENTIALS."
