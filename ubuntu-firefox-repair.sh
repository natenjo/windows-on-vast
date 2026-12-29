#!/usr/bin/env bash
# Install or repair the Ubuntu Firefox Snap and print focused diagnostics.
# This helper preserves the user's Firefox profile and settings except for a
# targeted IPv6-DNS workaround needed by one Ubuntu 26.10 kernel/Snap version.
set -Eeuo pipefail

log() { printf '[%s] %s\n' "$(date --iso-8601=seconds)" "$*"; }
fail() { log "ERROR: $*"; exit 1; }

[[ $EUID -eq 0 ]] || fail "Run this helper as root (for example with sudo)."
id vast >/dev/null 2>&1 || fail "The desktop account 'vast' does not exist."

log "Checking apt and snapd for the desktop Firefox installation."
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y firefox snapd xdg-utils
systemctl enable --now snapd.socket
snap wait system seed.loaded

if ! snap list firefox >/dev/null 2>&1; then
  log "Firefox Snap is missing; installing it from the Ubuntu package integration."
  snap install firefox
fi

log "Checking the Firefox launcher as the desktop user."
command -v firefox >/dev/null 2>&1 || fail "The firefox launcher is missing from PATH."
command -v xdg-settings >/dev/null 2>&1 || fail "xdg-settings is still missing after installing xdg-utils."
runuser -u vast -- firefox --version || fail "Firefox is installed but its version check failed for user vast."

# Ubuntu 26.10's kernel 7.3.0-23 and Firefox Snap 162.0.2 can hit an IPv6
# getaddrinfo assertion on some hosts. Keep the workaround scoped to Firefox:
# disable IPv6 DNS lookups in the user's existing Snap profile, not system IPv6.
log "Applying the Firefox-only IPv6 DNS workaround to an existing profile, if present."
python3 - <<'PY'
from configparser import ConfigParser
from pathlib import Path
import os
import pwd
import re

home = Path("/home/vast")
root = home / "snap/firefox/common/.mozilla/firefox"
profiles_ini = root / "profiles.ini"
if not profiles_ini.is_file():
    print("No Firefox profile exists yet; start Firefox once, then rerun this helper.")
    raise SystemExit(0)

config = ConfigParser(interpolation=None)
config.read(profiles_ini, encoding="utf-8")
preferred = []
for section in config.sections():
    if section.startswith("Install"):
        value = config.get(section, "Default", fallback="").strip()
        if value:
            path = Path(value)
            preferred.insert(0, path if path.is_absolute() else root / path)
for section in config.sections():
    if not section.startswith("Profile"):
        continue
    value = config.get(section, "Path", fallback="").strip()
    if not value:
        continue
    path = Path(value)
    if config.getboolean(section, "IsRelative", fallback=True):
        path = root / path
    if config.getboolean(section, "Default", fallback=False):
        preferred.insert(0, path)
    else:
        preferred.append(path)

profile = next((path for path in preferred if path.is_dir() and (path / "prefs.js").exists()), None)
if profile is None:
    print("Firefox profiles.ini has no initialized profile; start Firefox once, then rerun this helper.")
    raise SystemExit(0)

user_js = profile / "user.js"
old = user_js.read_text(encoding="utf-8") if user_js.exists() else ""
pref = 'user_pref("network.dns.disableIPv6", true);'
pattern = re.compile(r'^\s*user_pref\([\"\']network\.dns\.disableIPv6[\"\']\s*,.*?\);\s*$', re.M)
updated = pattern.sub(pref, old)
if updated == old and pref not in old.splitlines():
    updated = old.rstrip() + ("\n" if old.strip() else "") + pref + "\n"
user_js.write_text(updated, encoding="utf-8")
account = pwd.getpwnam("vast")
os.chown(user_js, account.pw_uid, account.pw_gid)
os.chmod(user_js, 0o600)
print("Firefox IPv6 DNS workaround saved in the selected existing profile.")
PY

log "Current Firefox Snap state:"
snap list firefox
log "Checking for profile directories that are not owned by vast."
for path in /home/vast/.mozilla /home/vast/snap/firefox; do
  if [[ -e "$path" ]]; then
    stat -c '%A %U:%G %n' "$path"
    find "$path" -xdev ! -user vast -printf '%u:%g %p\n' 2>/dev/null | head -n 20 || true
  fi
done

log "Firefox installation check is complete. The profile was not reset or deleted."
log "If the GUI still crashes, capture the desktop user's crash output with:"
log "  sudo -u vast env DISPLAY=:0 XAUTHORITY=/home/vast/.Xauthority firefox --safe-mode"
log "Then inspect recent Firefox crash reports under /home/vast/.mozilla/firefox/*/crashes/ and attach the newest report or terminal output."
