#!/usr/bin/env bash
# Open the Hetzner Storage Box in Dolphin over SFTP.
# This is file browsing, not a local filesystem mount; it needs no CIFS/FUSE module.
set -Eeuo pipefail

. /etc/default/simplepod-storage-sftp
[[ -n "$SFTP_HOST" && -n "$SFTP_USER" ]] || {
  echo "Storage Box endpoint is incomplete in /etc/default/simplepod-storage-sftp." >&2
  exit 1
}

exec dolphin "sftp://${SFTP_USER}@${SFTP_HOST}:23/"
