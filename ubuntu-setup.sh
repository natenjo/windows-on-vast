#!/usr/bin/env bash
# Configure a fresh Ubuntu 26.10 KVM guest as a headless game-streaming desktop.
# This script runs as root after the fresh disk installation has booted.
# It installs Ubuntu's recommended NVIDIA driver, Tailscale, Sunshine and PipeWire audio.
# It applies the selected time zone and keyboard layout, creates a vast desktop account,
# and starts an auto-login Xfce X11 session through LightDM with a synthetic 1080p monitor.
# Sunshine runs as a restartable systemd user service. The selected remote-access
# method is either unauthenticated Tailscale or a separately staged FRITZ!Box tunnel.
# Optional SMB/VHDX setup
# is handled separately by ubuntu-storage.sh.
set -Eeuo pipefail

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a

LOG_FILE=/var/log/vast-gaming-setup.log
exec > >(tee -a "$LOG_FILE") 2>&1

TIMEZONE=${VAST_TIMEZONE:-Europe/Berlin}
KEYBOARD=${VAST_KEYBOARD:-de}
DESKTOP_PASSWORD=${VAST_DESKTOP_PASSWORD:?VAST_DESKTOP_PASSWORD must be set by the Wizard}
NETWORK_MODE=${VAST_NETWORK_MODE:-tailscale}

log() { printf '\n[%s] %s\n' "$(date --iso-8601=seconds)" "$*"; }
fail() { log "ERROR: $*"; exit 1; }

[[ -r /etc/os-release ]] || fail "Cannot read /etc/os-release."
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 26.10 ]] || fail "Expected Ubuntu 26.10; found ${PRETTY_NAME:-unknown}."
[[ "$TIMEZONE" =~ ^[A-Za-z0-9_+./-]+$ ]] || fail "Invalid time zone."
[[ "$KEYBOARD" =~ ^[A-Za-z0-9_-]+$ ]] || fail "Invalid keyboard layout."
[[ "$NETWORK_MODE" == tailscale || "$NETWORK_MODE" == fritz-wireguard ]] || fail "Invalid remote-access mode."

log "Updating the fresh Ubuntu system and installing desktop, display, and audio prerequisites."
apt-get update
apt-get -y full-upgrade
printf '%s\n' 'lightdm shared/default-x-display-manager select lightdm' | debconf-set-selections
apt-get install -y --no-install-recommends \
  ubuntu-desktop-minimal gdm3 lightdm lightdm-gtk-greeter xorg xinit dbus-x11 x11-xserver-utils \
  xfce4-session xfce4-panel xfdesktop4 xfwm4 xfce4-settings thunar accountsservice \
  ubuntu-drivers-common edid-decode curl ca-certificates \
  firefox xdg-utils \
  pipewire pipewire-pulse pipewire-alsa pulseaudio-utils wireplumber pavucontrol \
  openssh-server sudo

log "Creating the local desktop account."
if ! id vast >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash vast
fi
usermod -aG adm,audio,video,render,input,sudo vast
printf 'vast:%s\n' "$DESKTOP_PASSWORD" | chpasswd
unset DESKTOP_PASSWORD

log "Verifying Firefox and its Ubuntu Snap package are installed."
systemctl enable --now snapd.socket
snap wait system seed.loaded
snap list firefox >/dev/null 2>&1 || snap install firefox
command -v firefox >/dev/null 2>&1 || fail "Firefox desktop launcher was not installed."
command -v xdg-settings >/dev/null 2>&1 || fail "xdg-settings is missing; install xdg-utils."
runuser -u vast -- firefox --version

log "Applying regional settings."
timedatectl set-timezone "$TIMEZONE"
if ! localectl set-x11-keymap "$KEYBOARD"; then
  log "localectl could not update the X11 keymap directly; writing /etc/default/keyboard below."
fi
install -d -m 0755 /etc/console-setup
cat > /etc/default/keyboard <<EOF
XKBMODEL="pc105"
XKBLAYOUT="$KEYBOARD"
XKBVARIANT=""
XKBOPTIONS=""
BACKSPACE="guess"
EOF

log "Installing the Ubuntu-recommended NVIDIA driver for the detected GPU."
ubuntu-drivers list | tee /var/log/vast-nvidia-driver-choices.log
ubuntu-drivers install
command -v nvidia-smi >/dev/null 2>&1 || fail "ubuntu-drivers completed without installing nvidia-smi."

log "Installing the stable Ubuntu 26.10 Sunshine package from the official LizardByte release."
SUNSHINE_DEB=/tmp/sunshine-ubuntu-26.10-amd64.deb
SUNSHINE_SHA256=1cedccbf3ce7836f1e83a74c23dd8dd7b49e2a0d341198f5b3ca47145244aedd
curl -fL 'https://github.com/SunshineStream/Sunshine/releases/download/v2026.914.233613/sunshine_2026.914.233613-1%2Bubuntu26.10_amd64.deb' -o "$SUNSHINE_DEB"
printf '%s  %s\n' "$SUNSHINE_SHA256" "$SUNSHINE_DEB" | sha256sum -c -
apt-get install -y "$SUNSHINE_DEB"

if [[ "$NETWORK_MODE" == tailscale ]]; then
  log "Installing Tailscale and enabling its daemon without joining a tailnet."
  curl -fsSL https://tailscale.com/install.sh | sh
  systemctl enable --now tailscaled
else
  log "Installing WireGuard tools. The Wizard will apply the saved split-tunnel profile after desktop setup."
  apt-get install -y --no-install-recommends wireguard-tools
fi

log "Creating a checksummed 1920x1080 60 Hz EDID for the NVIDIA virtual monitor."
python3 - <<'PY'
from pathlib import Path

edid = bytearray(128)
edid[0:8] = bytes.fromhex("00 ff ff ff ff ff ff 00")
# VST is a synthetic monitor manufacturer; the product and serial are local placeholders.
manufacturer = (22 << 10) | (19 << 5) | 20
edid[8:10] = manufacturer.to_bytes(2, "big")
edid[10:12] = (0x1080).to_bytes(2, "little")
edid[12:16] = (1).to_bytes(4, "little")
edid[16:20] = bytes((1, 36, 1, 4))
edid[20:25] = bytes((0x80, 52, 29, 120, 0x0A))
edid[35:38] = bytes((0x20, 0x00, 0x00))
for i in range(38, 54, 2):
    edid[i:i + 2] = b"\x01\x01"

# 1920x1080 @ 60 Hz, 148.50 MHz pixel clock, standard CVT/CEA blanking.
dtd = bytes((
    0x02, 0x3A, 0x80, 0x18, 0x71, 0x38, 0x2D, 0x40,
    0x58, 0x2C, 0x45, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x1E,
))
edid[54:72] = dtd
edid[72:90] = bytes((0, 0, 0, 0xFC, 0, *b"Vast 1080p\n", 0, 0))
edid[90:108] = bytes((0, 0, 0, 0xFD, 0, 50, 75, 30, 90, 0, 0, 0, 0, 0, 0, 0, 0, 0))
edid[108:126] = bytes((0, 0, 0, 0x10, 0, *([0] * 13)))
edid[126] = 0
edid[127] = (-sum(edid[:127])) & 0xFF
if len(edid) != 128 or sum(edid) % 256:
    raise SystemExit("Generated EDID failed its length/checksum validation")
Path("/etc/X11/edid-headless.bin").write_bytes(edid)
PY
edid-decode /etc/X11/edid-headless.bin | tee /var/log/vast-headless-edid.log
grep -q '1920x1080' /var/log/vast-headless-edid.log || fail "The EDID does not advertise 1920x1080."

log "Configuring NVIDIA Xorg to expose the synthetic display at boot."
install -d -m 0755 /etc/X11/xorg.conf.d
cat > /etc/X11/xorg.conf.d/10-vast-nvidia-headless.conf <<'EOF'
Section "ServerLayout"
    Identifier "VastHeadlessLayout"
    Screen 0 "VastScreen"
EndSection

Section "Files"
    ModulePath "/usr/lib/x86_64-linux-gnu/nvidia/xorg"
    ModulePath "/usr/lib/xorg/modules"
EndSection

Section "Device"
    Identifier "VastNvidiaGPU"
    Driver "nvidia"
    Option "AllowEmptyInitialConfiguration" "true"
    Option "ConnectedMonitor" "DFP-0"
    Option "CustomEDID" "DFP-0:/etc/X11/edid-headless.bin"
    Option "UseDisplayDevice" "DFP-0"
    Option "HardDPMS" "false"
EndSection

Section "Monitor"
    Identifier "VastVirtualMonitor"
    Option "PreferredMode" "1920x1080"
    HorizSync 30-90
    VertRefresh 50-75
EndSection

Section "Screen"
    Identifier "VastScreen"
    Device "VastNvidiaGPU"
    Monitor "VastVirtualMonitor"
    DefaultDepth 24
    SubSection "Display"
        Depth 24
        Modes "1920x1080"
    EndSubSection
EndSection
EOF

log "Configuring LightDM to start an Xorg Xfce desktop for the vast account automatically."
dpkg-reconfigure -f noninteractive lightdm
install -d -m 0755 /etc/lightdm/lightdm.conf.d
cat > /etc/lightdm/lightdm.conf.d/50-vast-headless.conf <<'EOF'
[Seat:*]
autologin-user=vast
autologin-user-timeout=0
autologin-session=xfce
user-session=xfce
greeter-session=lightdm-gtk-greeter
EOF
install -d -m 0755 /var/lib/AccountsService/users
cat > /var/lib/AccountsService/users/vast <<'EOF'
[User]
SystemAccount=false
Session=xfce
XSession=xfce
EOF
chmod 0644 /var/lib/AccountsService/users/vast
systemctl set-default graphical.target
systemctl disable gdm.service 2>/dev/null || true
systemctl enable lightdm.service

log "Disabling Sunshine's tray icon and enabling it as a user service."
# Create the XDG config root as the desktop account before creating nested paths.
# `install -d` on a nested path can leave a newly-created parent owned by root,
# which prevents Xfce's D-Bus settings daemon from creating ~/.config/xfce4.
install -d -o vast -g vast -m 0700 /home/vast/.config
chown -R vast:vast /home/vast/.config
install -d -o vast -g vast -m 0700 \
  /home/vast/.config/sunshine \
  /home/vast/.config/systemd/user/default.target.wants
cat > /home/vast/.config/sunshine/sunshine.conf <<'EOF'
system_tray = disabled
EOF
cat > /home/vast/.config/systemd/user/sunshine.service <<'EOF'
[Unit]
Description=Sunshine game-streaming host
After=graphical-session-pre.target

[Service]
Type=simple
Environment=DISPLAY=:0
Environment=XAUTHORITY=/home/vast/.Xauthority
Environment=XDG_SESSION_TYPE=x11
ExecStart=/usr/bin/sunshine
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
chown vast:vast /home/vast/.config/sunshine/sunshine.conf /home/vast/.config/systemd/user/sunshine.service
chmod 0600 /home/vast/.config/sunshine/sunshine.conf
chmod 0644 /home/vast/.config/systemd/user/sunshine.service
install -d -o vast -g vast -m 0700 /home/vast/.config/autostart
cat > /home/vast/.config/autostart/sunshine.desktop <<'EOF'
[Desktop Entry]
Type=Application
Name=Sunshine game-streaming host
Exec=systemctl --user start sunshine.service
X-GNOME-Autostart-enabled=true
NoDisplay=true
EOF
chown vast:vast /home/vast/.config/autostart/sunshine.desktop
chmod 0644 /home/vast/.config/autostart/sunshine.desktop
ln -sfn ../sunshine.service /home/vast/.config/systemd/user/default.target.wants/sunshine.service

log "Starting the graphical login now so Sunshine's user service is available without an extra reboot."
systemctl start lightdm.service
for _ in $(seq 1 30); do
  if ss -ltnH 'sport = :47990' 2>/dev/null | grep -q .; then
    log "Sunshine Web UI is listening on TCP port 47990."
    break
  fi
  sleep 2
done
if ! ss -ltnH 'sport = :47990' 2>/dev/null | grep -q .; then
  log "ERROR: Sunshine did not open TCP port 47990 after LightDM started."
  systemctl status --no-pager lightdm.service || true
  exit 1
fi

if [[ "$NETWORK_MODE" == tailscale ]]; then
  log "Setup complete. Tailscale is enabled but not authenticated; use 'sudo tailscale up' to sign in."
else
  log "Setup complete. The Wizard will now connect the FRITZ!Box WireGuard tunnel."
fi
printf 'VAST_UBUNTU_SETUP=complete\n'
