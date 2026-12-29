#!/usr/bin/env bash
# Mount the Hetzner Storage Box through SFTP/SSHFS in the ubuntu user's home.
# No CIFS module is needed; the container must still be given access to /dev/fuse.
set -Eeuo pipefail

. /etc/default/simplepod-storage-sftp
host=$SFTP_HOST
user=$SFTP_USER
mount_dir=${HOME}/Hetzner-Storage-Box

[[ -n "$host" && -n "$user" ]] || {
  echo "Storage Box host could not be read from /etc/default/simplepod-storage." >&2
  exit 1
}

if [[ "${1-}" == --unmount ]]; then
  if mountpoint -q "$mount_dir"; then
    fusermount3 -u "$mount_dir"
    echo "Unmounted $mount_dir."
  else
    echo "The SSHFS share is not mounted."
  fi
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
