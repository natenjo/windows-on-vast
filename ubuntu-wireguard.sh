#!/usr/bin/env bash
# Install one validated, split-tunnel FRITZ!Box WireGuard profile on an Ubuntu guest.
# The Wizard supplies the profile over verified SSH; this script never prints its keys.
set -Eeuo pipefail
export DEBIAN_FRONTEND=noninteractive
: "${VAST_WG_CONFIG_B64:?Missing validated WireGuard profile}"

LOG_FILE=/var/log/vast-gaming-wireguard-setup.log
exec > >(tee -a "$LOG_FILE") 2>&1
log() { printf '\n[%s] %s\n' "$(date --iso-8601=seconds)" "$*"; }
fail() { log "ERROR: $*"; exit 1; }

log "Installing the WireGuard tools."
apt-get update
apt-get install -y --no-install-recommends wireguard-tools

install -d -o root -g root -m 0700 /etc/wireguard
config=/etc/wireguard/fritz-home.conf
# wg-quick validates the profile filename as an interface name, so keep the
# temporary basename valid (at most 15 characters before .conf).
temporary=$(mktemp /etc/wireguard/fritzXXXXXX.conf)
trap 'rm -f "$temporary"' EXIT
printf '%s' "$VAST_WG_CONFIG_B64" | base64 -d > "$temporary" || fail "Could not decode the profile."
unset VAST_WG_CONFIG_B64
chown root:root "$temporary"
chmod 0600 "$temporary"

# Check wg-quick can parse it and reject default routes even if a future local
# config edit accidentally reintroduces them.
wg-quick strip "$temporary" >/dev/null || fail "WireGuard rejected the saved profile."
if grep -Eq '^[[:space:]]*AllowedIPs[[:space:]]*=[[:space:]]*([^#]*)(0\.0\.0\.0/0|::/0)' "$temporary"; then
  fail "The profile must not route the guest's default internet path through FRITZ!Box."
fi
mv -f "$temporary" "$config"
trap - EXIT

log "Enabling the FRITZ!Box split tunnel."
systemctl enable wg-quick@fritz-home.service >/dev/null
if ! systemctl is-active --quiet wg-quick@fritz-home.service; then
  systemctl start wg-quick@fritz-home.service
fi
systemctl is-active --quiet wg-quick@fritz-home.service || fail "The WireGuard service did not become active."
ip -o -4 addr show dev fritz-home | grep -q 'inet ' || fail "The WireGuard interface has no IPv4 address."
ip -4 route show default | grep -q 'dev fritz-home' && fail "WireGuard changed the guest's default route."
log "FRITZ!Box WireGuard is active. The Vast default route remains unchanged."
printf 'VAST_WIREGUARD_SETUP=complete\n'
