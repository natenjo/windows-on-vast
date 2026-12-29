#!/bin/bash
# SPDX-License-Identifier: ISC
# License: https://github.com/reindertpelsma/windows-on-vast/blob/main/LICENSE
#
# Windows gaming setup for a fresh Vast.ai KVM guest
#
# Run with --render-only DIRECTORY to inspect the generated scripts.
# Run as root with --erase-linux to prepare the guest for Windows.
# The next reboot starts the installer and erases the entire Linux boot disk.
#
# The Linux worker prepares WinPE and prints the future Windows SSH host key.
# Save that key before rebooting. Follow the worker with:
#   journalctl -fu vast-reinstall
#
# Windows installs SSH, RDP, the NVIDIA driver, Tailscale, Sunshine and Moonlight
# through a scheduled task. See C:\ProgramData\VastWindows\setup.log and
# state.json for progress. Windows Update is configured for manual use.
# The local Wizard finishes regional settings, optional SMB, Tailscale approval,
# and Moonlight pairing after the guest bootstrap has completed.

# --- 1. Check the execution mode and prepare private working directories ---
set -Eeuo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
work=/var/lib/vast-reinstall
render_only=false
target=windows11
if [[ ${1:-} == --render-only && ( $# == 2 || $# == 3 ) ]]; then
  work=$2
  target=${3:-windows11}
  render_only=true
else
  [[ ( $# == 1 || $# == 2 ) && ${1:-} == --erase-linux && $EUID == 0 && $(uname -m) == x86_64 ]]
  target=${2:-windows11}
  [[ $target == windows11 || $target == windows-server-2025 ]]
  [[ $(systemd-detect-virt --vm) == kvm ]]
  [[ $(systemd-detect-virt --container || true) == none ]]
  exec 9>/run/vast-reinstall-template.lock
  flock -n 9 || exit 0
  [[ ! -e "$work/started" ]] || exit 0
  systemctl is-active --quiet vast-reinstall.service && exit 0
  printf '\n*** DO NOT USE: this disk is being ERASED for Windows.\n*** Install nothing. If stuck, destroy it and rent again.\n\n' >/etc/motd
fi
[[ $target == windows11 || $target == windows-server-2025 ]]
mkdir -p "$work/payload"
chmod 700 "$work" "$work/payload"
# --- 2. Linux worker: preserve SSH access and prepare Windows Setup ---
# Write the worker to disk so systemd can run it independently of this SSH shell.
cat >"$work/worker.sh" <<'WORKER'
#!/bin/bash
set -Eeuo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin DEBIAN_FRONTEND=noninteractive
umask 077
cd -- "$(dirname -- "$0")"
export VAST_REINSTALL_WORK=$PWD
target=${1:-windows11}
[[ $target == windows11 || $target == windows-server-2025 ]]
exec 8>worker.lock
flock -n 8 || exit 0
[[ ! -e started ]] || exit 0
trap 'echo "FAILED line $LINENO; see journalctl -u vast-reinstall" >&2' ERR
[[ $EUID == 0 ]]
# Wait for Vast to finish configuring SSH. The Windows guest will reuse the
# authorized public keys and the same internal SSH port as this Linux guest.
ready=false
for ((i=0; i<150; i++)); do
  if [[ -s /root/.ssh/authorized_keys ]] && ssh-keygen -lf /root/.ssh/authorized_keys >/dev/null 2>&1 &&
   sshd -t && { systemctl is-active --quiet ssh || systemctl is-active --quiet sshd; }; then
    ready=true
    break
  fi
  sleep 2
done
$ready || { echo 'SSH/keys unavailable.' >&2; exit 1; }
touch started
if [[ $target == windows-server-2025 ]]; then
  # The evaluation image is selected by its WIM name; ServerDatacenter is
  # the Desktop Experience edition, while ServerDatacenterCore is headless.
  touch payload/server2025.mode
  image_name='Windows Server 2025 ServerDatacenter'
else
  image_name='Windows 11 Enterprise LTSC 2024 Evaluation'
fi
apt-get -o DPkg::Lock::Timeout=300 update
apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends git ca-certificates curl python3
# Export the active SSH port and public keys for the Windows bootstrap.
# The parser rejects key options it cannot translate into Windows OpenSSH.
sshd -T >sshd-effective.txt
python3 - <<'PY'
import json, pathlib, re, subprocess, tempfile
p = pathlib.Path('payload')
keys = []
for line in pathlib.Path('/root/.ssh/authorized_keys').read_text().splitlines():
  line = line.strip()
  if not line or line.startswith('#'): continue
  if not re.fullmatch(r'(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]+={0,2}(?: .*)?', line):
    raise SystemExit('Unsupported SSH key options/type')
  kind, body, *_ = line.split()
  with tempfile.NamedTemporaryFile(mode='w+') as f:
    f.write(kind + ' ' + body + '\n'); f.flush()
    subprocess.run(['ssh-keygen', '-lf', f.name], check=True, stdout=subprocess.DEVNULL)
  keys.append(kind + ' ' + body)
ports = {int(x.split()[1]) for x in pathlib.Path('sshd-effective.txt').read_text().splitlines() if x.startswith('port ')}
if not keys or len(ports) != 1: raise SystemExit('Need keys and one SSH port')
port = ports.pop()
(p/'inventory.json').write_text(json.dumps({'ssh': {'port': port, 'authorized_keys': keys}}))
(p/'authorized_keys').write_text('\n'.join(keys) + '\n')
PY
port=$(python3 -c 'import json; print(json.load(open("payload/inventory.json"))["ssh"]["port"])')
# Resolve the boot disk from the mounted root partition. This is the disk that
# Windows Setup will erase. Check disk capacity and Linux staging space first.
root_part=$(findmnt -nro SOURCE /)
[[ -b $root_part && $(lsblk -dnro TYPE "$root_part") == part ]]
disk=/dev/$(lsblk -nro PKNAME "$root_part")
[[ -b $disk && $(lsblk -dnro TYPE "$disk") == disk ]]
[[ $(blockdev --getsize64 "$disk") -ge 100000000000 ]]
[[ $(df -B1 --output=avail / | tail -1) -ge 2147483648 ]]
echo "Erasing $disk."
# Fetch the exact upstream installer revision the patcher expects.
# Stage the Windows OpenSSH installer before the Linux filesystem is erased.
upstream=80c3d5e175f39c2d2bbd267cd583842140154140
git init upstream
git -C upstream fetch --depth=1 https://github.com/bin456789/reinstall.git "$upstream"
git -C upstream checkout --detach FETCH_HEAD
curl --fail --location --proto '=https' --proto-redir '=https' --retry 5 --connect-timeout 30 \
  -o payload/OpenSSH-Win64.msi https://github.com/PowerShell/Win32-OpenSSH/releases/download/10.0.0.0p2-Preview/OpenSSH-Win64-v10.0.0.0.msi
printf '%s  %s\n' ddec9c53864280759cf9f74791cefd387100e3946aa849a1c138a4ed1b96b7d9 payload/OpenSSH-Win64.msi | sha256sum -c -
# Generate the Windows host key in advance for authenticated SSH after reboot.
ssh-keygen -q -t ed25519 -N '' -f payload/ssh_host_ed25519_key
echo 'Save this WINDOWS SSH HOST KEY before reboot:'
cat payload/ssh_host_ed25519_key.pub
ssh-keygen -lf payload/ssh_host_ed25519_key.pub
python3 patch.py upstream "$PWD"
bash -n reinstall.sh
printf '%s\r\n' '@echo off' 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%ProgramData%\VastWindows\bootstrap.ps1" -Register' 'exit /b %errorlevel%' >payload/vast-bootstrap.cmd
if [[ $target == windows-server-2025 ]]; then
  # Use Microsoft's official non-interactive evaluation ISO URL. The upstream
  # mirror resolver can fall back to an interactive prompt, which systemd
  # cannot answer. This ISO contains the ServerDatacenter GUI edition.
  bash reinstall.sh windows --image-name "$image_name" \
    --iso 'https://aka.ms/WinServ2025iso-enus' --username vast \
    --ssh-key "$PWD/payload/authorized_keys" --ssh-port "$port" --target-disk "$disk" </dev/null
else
  bash reinstall.sh windows --image-name "$image_name" \
    --iso 'https://go.microsoft.com/fwlink/?linkid=2289029&clcid=0x409&culture=en-us&country=us' \
    --username vast --ssh-key "$PWD/payload/authorized_keys" --ssh-port "$port" --target-disk "$disk" </dev/null
fi
# The boot files are ready. Keep Linux online so the operator can save the
# Windows host key before choosing when to reboot.
touch armed
sync
echo "Ready. Copy the Windows host key, then reboot with systemctl reboot."
WORKER
# --- 3. Patch the pinned WinPE workflow ---
# Embed the SSH inventory and Windows bootstrap in the temporary installer.
# The patcher stops if an upstream hook is missing or appears more than once.
cat >"$work/patch.py" <<'PATCHER'
import pathlib, subprocess, sys
source, work = map(pathlib.Path, sys.argv[1:])
revision = '80c3d5e175f39c2d2bbd267cd583842140154140'
def load(name):
    return subprocess.check_output(['git','-C',str(source),'show',revision+':'+name]).decode()
def once(text, old, new):
    if text.count(old) != 1:
        raise SystemExit('Upstream hook changed: ' + repr(old))
    return text.replace(old, new, 1)
front = load('reinstall.sh')
trans = load('trans.sh')
# Pin the secondary downloads too, then add public-key provisioning for Windows.
base = 'https://raw.githubusercontent.com/bin456789/reinstall/'
front = once(front, 'confhome='+base+'main', 'confhome='+base+revision)
front = once(front, 'confhome_cn=https://cnb.cool/bin456789/reinstall/-/git/raw/main', 'confhome_cn=')
front = once(front, '''    windows)
        [ -z "$ssh_keys" ] || error_and_exit "not support set ssh key for $distro."
        ;;
''', '')
front = once(front, '        cat <<<"$ssh_keys" >$initrd_dir/configs/ssh_keys', '''        cat <<<"$ssh_keys" >$initrd_dir/configs/ssh_keys
        if [ "$distro" = windows ]; then
            password=$(openssl rand -hex 32)
            save_password $initrd_dir/configs
            unset password
        fi''')
front = once(front, '    curl -Lo $initrd_dir/trans.sh $confhome/trans.sh', '''    cp "$VAST_REINSTALL_WORK/trans.sh" "$initrd_dir/trans.sh"
    mkdir -p "$initrd_dir/configs/vast-windows"
    cp -a "$VAST_REINSTALL_WORK/payload/." "$initrd_dir/configs/vast-windows/"''')
# Place the payload on the Windows disk and register it with the installer.
trans = once(trans, '    if $use_gpo; then\n', '''    vast_dir=$(get_path_in_correct_case "$os_dir/ProgramData/VastWindows")
    mkdir -p "$vast_dir"
    cp -r /configs/vast-windows/. "$vast_dir/"
    cp /configs/vast-windows/vast-bootstrap.cmd "$os_dir/vast-bootstrap.cmd"
    bats="$bats vast-bootstrap.cmd"
    if $use_gpo; then
''')
trans = once(trans, '    download $confhome/windows.xml /tmp/autounattend.xml', '''    download $confhome/windows.xml /tmp/autounattend.xml
    sed -i 's/<fDenyTSConnections>false/<fDenyTSConnections>true/' /tmp/autounattend.xml''')
trans = once(trans, '    use_default_rdp_port=$(is_need_change_rdp_port && echo false || echo true)',
             '    use_default_rdp_port=false')
(work/'reinstall.sh').write_text(front)
(work/'trans.sh').write_text(trans)
PATCHER
# --- 4. Windows bootstrap: install software and record progress ---
# This payload runs as SYSTEM. The scheduled task resumes after a reboot.
cat >"$work/payload/bootstrap.ps1" <<'POWERSHELL'
param([switch]$Register,[switch]$Server2025)
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\VastWindows'
Set-Location $root
# Native installers need explicit exit-code and timeout handling in PowerShell.
function Run($file, [string[]]$arguments, $success = @(0), $seconds = 3600) {
  $p = New-Object Diagnostics.Process
  $p.StartInfo.FileName = $file
  $p.StartInfo.Arguments = ($arguments | ForEach-Object { $_ -replace '^(.*\s.*)$','"$1"' }) -join ' '
  $p.StartInfo.UseShellExecute = $false
  try {
    if (!$p.Start()) { throw "Cannot start $file" }
    if (!$p.WaitForExit($seconds * 1000)) {
      & taskkill.exe /PID $p.Id /T /F | Out-Null
      $null = $p.WaitForExit(30000)
      throw "Timed out: $file"
    }
    $code = $p.ExitCode
    if ($null -eq $code -or $code -notin $success) { throw "$file exited $code" }
    return $code
  } finally { $p.Dispose() }
}
# Record each completed stage. Write to a temporary file before replacing the
# state file so a later run can continue from the last recorded stage.
function Save {
  $state | ConvertTo-Json -Depth 6 | Set-Content state.tmp -Encoding UTF8
  Move-Item state.tmp state.json -Force
}
function Reboot($reason) {
  if ($state.reboots -ge 2) { throw 'GPU setup exceeded two reboots' }
  $bootTime = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')
  $state | Add-Member -NotePropertyName rebootFrom -NotePropertyValue $bootTime -Force
  $state | Add-Member -NotePropertyName rebootReason -NotePropertyValue $reason -Force
  $state.reboots++; Save
  $null = Run shutdown.exe @('/r','/t','30','/c',$reason)
}
# The package list below pins versions. Where a SHA-256 digest is provided it is
# checked before the payload is used. NVIDIA and Tailscale use vendor signatures.
function Download($name) {
  $row = Get-Content packages.txt | Where-Object { $_.StartsWith("$name ") }
  $file, $hash, $url = $row -split ' '
  if (!(Test-Path $file) -or ($hash -ne "-" -and (Get-FileHash $file).Hash -ne $hash)) {
    Write-Output "DOWNLOAD $url" | Out-Host
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -UseBasicParsing $url -OutFile "$file.part" -TimeoutSec 1800
    if ($hash -ne "-" -and (Get-FileHash "$file.part").Hash -ne $hash) { throw "Bad checksum: $file" }
    Move-Item "$file.part" $file -Force
  }
  return "$root\$file"
}
function VendorSignature($file, $vendor) {
  $s = Get-AuthenticodeSignature $file
  if ($s.Status -ne 'Valid' -or $s.SignerCertificate.Subject -notlike "*$vendor*") {
    throw "Invalid vendor signature: $file"
  }
}
# Windows Setup calls this mode once to register the startup task and start it.
if ($Register) {
  $null = Run icacls.exe @($root,'/inheritance:r','/grant:r','*S-1-5-18:(OI)(CI)F','*S-1-5-32-544:(OI)(CI)F')
  $modeArgument = if (Test-Path "$root\server2025.mode") { ' -Server2025' } else { '' }
  $action = New-ScheduledTaskAction -Execute powershell.exe -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File $root\bootstrap.ps1$modeArgument"
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 1)
  $principal = New-ScheduledTaskPrincipal -UserId SYSTEM -LogonType ServiceAccount -RunLevel Highest
  Register-ScheduledTask VastWindowsSetup -Action $action -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $settings -Principal $principal -Force | Out-Null
  Start-ScheduledTask VastWindowsSetup
  exit
}
Start-Transcript "$root\setup.log" -Append | Out-Null
$ProgressPreference = 'SilentlyContinue'
$state = [pscustomobject]@{runs=0; failures=0; reboots=0; ssh=$false; rdp=$false; cpu=$false; driver=$false; tailscale=$false; sunshine=$false; moonlight=$false; complete=$false; error=$null}
if (Test-Path state.json) { $state = Get-Content -Raw state.json | ConvertFrom-Json }
try {
  if ($state.complete) { exit }
  if ($state.runs -ge 8 -or $state.failures -ge 3) { throw 'Setup retry limit reached' }
  $state.runs++; Save
  $cfg = Get-Content -Raw inventory.json | ConvertFrom-Json
  # Apply the Moonlight sign-in preference before SSH or the desktop is ready.
  # This is a local Windows policy and does not require a separate reboot.
  $secureLogonPolicy = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System'
  if (!(Test-Path $secureLogonPolicy)) { New-Item $secureLogonPolicy -Force | Out-Null }
  if ((Get-ItemPropertyValue $secureLogonPolicy -Name DisableCAD -ErrorAction SilentlyContinue) -ne 1) {
    Set-ItemProperty -Path $secureLogonPolicy -Name DisableCAD -Type DWord -Value 1
  }
  if ((Get-ItemPropertyValue $secureLogonPolicy -Name DisableCAD) -ne 1) {
    throw 'Windows sign-in still requires Ctrl+Alt+Delete'
  }
  # Leave Windows Update available for manual downloads and installs.
  $update = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate'
  New-Item "$update\AU" -Force | Out-Null
  New-ItemProperty "$update\AU" -Name NoAutoUpdate -Value 1 -PropertyType DWord -Force | Out-Null
  New-ItemProperty $update -Name ExcludeWUDriversInQualityUpdate -Value 1 -PropertyType DWord -Force | Out-Null
  # Install and configure OpenSSH first so the operator can inspect later
  # stages remotely. Keep inbound SSH blocked until public-key login is ready.
  if (!$state.ssh) {
    Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled True
    if (!(Get-NetFirewallRule -Name VastSSHGuard -ErrorAction SilentlyContinue)) {
      $ports = @('22',[string]$cfg.ssh.port) | Select-Object -Unique
      New-NetFirewallRule -Name VastSSHGuard -DisplayName 'SSH setup guard' -Direction Inbound -Protocol TCP -LocalPort $ports -Action Block -Profile Any | Out-Null
    }
    if (!(Get-Service sshd -ErrorAction SilentlyContinue)) {
      $null = Run msiexec.exe @('/i',"$root\OpenSSH-Win64.msi",'/qn','/norestart') @(0,3010) 600
    }
    Stop-Service sshd -ErrorAction SilentlyContinue
    $image = [Environment]::ExpandEnvironmentVariables((Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\sshd').ImagePath)
    if ($image -notmatch '^"?(.+?sshd\.exe)"?(?:\s|$)') { throw 'Unknown sshd path' }
    $sshd = $Matches[1]
    $ssh = 'C:\ProgramData\ssh'
    New-Item -ItemType Directory -Force $ssh | Out-Null
    [IO.File]::WriteAllLines("$ssh\administrators_authorized_keys",[string[]]$cfg.ssh.authorized_keys,[Text.Encoding]::ASCII)
    Copy-Item ssh_host_ed25519_key* $ssh -Force
    foreach ($name in @('administrators_authorized_keys','ssh_host_ed25519_key')) {
      $null = Run icacls.exe @("$ssh\$name",'/inheritance:r','/grant:r','*S-1-5-18:F','*S-1-5-32-544:F')
      $null = Run icacls.exe @("$ssh\$name",'/setowner','*S-1-5-18')
    }
    @"
Port $($cfg.ssh.port)
HostKey __PROGRAMDATA__/ssh/ssh_host_ed25519_key
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
AuthenticationMethods publickey
AllowUsers vast
AuthorizedKeysFile __PROGRAMDATA__/ssh/administrators_authorized_keys
Subsystem sftp sftp-server.exe
"@ | Set-Content "$ssh\sshd_config" -Encoding ascii
    $null = Run $sshd @('-t')
    New-Item 'HKLM:\SOFTWARE\OpenSSH' -Force | Out-Null
    New-ItemProperty 'HKLM:\SOFTWARE\OpenSSH' -Name DefaultShell -Value 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' -PropertyType String -Force | Out-Null
    Set-Service sshd -StartupType Automatic
    Start-Service sshd
    Get-NetFirewallRule -Name VastSSH -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -Name VastSSH -DisplayName 'Vast SSH' -Direction Inbound -Protocol TCP -LocalPort ([int]$cfg.ssh.port) -Action Allow -Profile Any | Out-Null
    Get-NetFirewallRule -Name VastSSHGuard | Remove-NetFirewallRule
    $null = Run powercfg.exe @('/change','standby-timeout-ac','0')
    $state.ssh=$true; Save
  }
  # Allow networking to settle before starting the larger package downloads.
  for ($i=0; $i -lt 90; $i++) {
    if ((Get-Service sshd).Status -eq 'Running' -and (Get-NetTCPConnection -State Listen -LocalPort ([int]$cfg.ssh.port) -ErrorAction SilentlyContinue) -and (Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue)) { break }
    Start-Sleep 2
  }
  if ($i -eq 90) { throw 'Network/SSH unavailable' }
  if ($Server2025 -and !$state.cpu) {
    # Keep a machine-readable CPU report for Server 2025, whose supported
    # socket count is higher than the Windows 11 preflight gate.
    $computer = Get-CimInstance Win32_ComputerSystem
    $os = Get-CimInstance Win32_OperatingSystem
    $processors = @(Get-CimInstance Win32_Processor | ForEach-Object {
      [ordered]@{
        deviceId = $_.DeviceID
        socket = $_.SocketDesignation
        name = $_.Name
        cores = $_.NumberOfCores
        logicalProcessors = $_.NumberOfLogicalProcessors
      }
    })
    $topology = [ordered]@{
      collectedUtc = [DateTime]::UtcNow.ToString('o')
      caption = $os.Caption
      build = $os.BuildNumber
      sockets = $computer.NumberOfProcessors
      logicalProcessors = $computer.NumberOfLogicalProcessors
      processors = $processors
    }
    $topology | ConvertTo-Json -Depth 5 | Set-Content cpu-topology.json -Encoding UTF8
    Write-Output ("SERVER2025_CPU_TOPOLOGY: {0} socket(s), {1} logical processor(s)" -f `
      $computer.NumberOfProcessors,$computer.NumberOfLogicalProcessors)
    Get-Content cpu-topology.json | Write-Output
    $state.cpu=$true; Save
  }
  # Enable Remote Desktop inside Windows. Vast only maps SSH and Tailscale UDP,
  # so users reach RDP through the SSH local-forward command shown by the Wizard.
  if (!$state.rdp) {
    Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server' -Name fDenyTSConnections -Value 0
    Set-Service -Name TermService -StartupType Automatic
    Start-Service -Name TermService
    $rdpMembers = @(Get-LocalGroupMember -Group 'Remote Desktop Users' -ErrorAction Stop)
    if (@($rdpMembers | Where-Object Name -Match '\\vast$').Count -eq 0) {
      Add-LocalGroupMember -Group 'Remote Desktop Users' -Member 'vast'
    }
    Get-NetFirewallRule -DisplayGroup 'Remote Desktop' -ErrorAction Stop | Enable-NetFirewallRule
    for ($rdpWait = 0; $rdpWait -lt 15; $rdpWait++) {
      if (Get-NetTCPConnection -State Listen -LocalPort 3389 -ErrorAction SilentlyContinue) { break }
      Start-Sleep 2
    }
    if (!(Get-NetTCPConnection -State Listen -LocalPort 3389 -ErrorAction SilentlyContinue)) {
      throw 'Remote Desktop did not start listening on TCP 3389'
    }
    $state.rdp=$true; Save
  }
  if ((Get-PSDrive C).Free -lt 15GB) { throw 'GPU setup needs 15 GiB free' }
  # Install the GeForce display driver and record whether a reboot is needed.
  if (!$state.driver) {
    $driver = Download nvidia.exe
    VendorSignature $driver NVIDIA
    # The signed NVIDIA package includes its own silent installer.
    $code = Run $driver @('-s','-n','Display.Driver') @(0,1,3010)
    $service = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\nvlddmkm'
    if ($service.Type -ne 1 -or $service.ImagePath -notmatch 'nvlddmkm\.sys') { throw 'NVIDIA driver not registered' }
    $state.driver=$true; Save
    if ($code -in 1,3010) { Reboot 'Vast Windows NVIDIA driver installation'; exit }
  }
  # Install the network client and the streaming host. Tailnet authorization
  # and Sunshine pairing are completed separately after installation.
  if (!$state.tailscale) {
    $msi = Download tailscale.msi
    VendorSignature $msi Tailscale
    $null = Run msiexec.exe @('/i',$msi,'/qn','/norestart','TS_UNATTENDEDMODE=always') @(0,3010)
    $state.tailscale=$true; Save
  }
  if (!$state.sunshine) {
    $msi = Download sunshine.msi
    $null = Run msiexec.exe @('/i',$msi,'/qn','/norestart') @(0,3010)
    $state.sunshine=$true; Save
  }
  # Keep a portable Moonlight client on the guest with a Start menu shortcut.
  # To stream from the guest, pair Moonlight on the viewing device with Sunshine.
  if (!$state.moonlight) {
    $zip = Download moonlight.zip
    Expand-Archive -LiteralPath $zip -DestinationPath "$env:ProgramFiles\Moonlight" -Force
    $moonlight = Get-ChildItem "$env:ProgramFiles\Moonlight" -Filter Moonlight.exe -Recurse | Select-Object -First 1
    if (!$moonlight) { throw 'Moonlight executable missing' }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut("$env:ProgramData\Microsoft\Windows\Start Menu\Programs\Moonlight.lnk")
    $shortcut.TargetPath = $moonlight.FullName
    $shortcut.WorkingDirectory = $moonlight.DirectoryName
    $shortcut.Save()
    $state.moonlight=$true; Save
  }
  # Check the driver version and PCI display devices before marking setup complete.
  $smi = "$env:windir\System32\nvidia-smi.exe"
  if (!(Test-Path $smi)) { $smi = "$env:ProgramFiles\NVIDIA Corporation\NVSMI\nvidia-smi.exe" }
  $rows = @(& $smi --query-gpu=uuid,name,driver_version --format=csv,noheader)
  if ($LASTEXITCODE -ne 0 -or !$rows.Count -or @($rows | Where-Object { $_ -notmatch ',\s*621\.47\s*$' }).Count) {
    if (!$state.reboots) { Reboot 'Vast Windows NVIDIA driver validation'; exit }
    throw 'NVIDIA GPU validation failed'
  }
  $devices = @(Get-PnpDevice -PresentOnly -Class Display | Where-Object InstanceId -like 'PCI\VEN_10DE*')
  if ($devices.Count -ne $rows.Count -or @($devices | Where-Object Status -ne OK).Count) { throw 'NVIDIA PnP devices are not all healthy' }
  $state.complete=$true; $state.error=$null; Save
  Write-Output $rows
  Write-Output 'SETUP_COMPLETE: SSH, RDP, secure sign-in, NVIDIA 621.47, Tailscale, Sunshine and Moonlight installed'
} catch {
  $state.failures++; $state.error="$_"; Save
  Write-Error $_ -ErrorAction Continue
  exit 1
} finally { Stop-Transcript | Out-Null }
POWERSHELL
# --- 5. Package versions, integrity data and launch ---
# Columns: local filename, SHA-256 (or '-' for vendor signature), download URL.
cat >"$work/payload/packages.txt" <<'PACKAGES'
nvidia.exe - https://us.download.nvidia.com/Windows/621.47/621.47-desktop-win10-win11-64bit-international-dch-whql.exe
tailscale.msi - https://pkgs.tailscale.com/stable/tailscale-setup-1.106.6-amd64.msi
sunshine.msi 1d7fed8beecd5889dc7ff14cf9f42d6d38f37c3066c13c6c2a5f4e91847e0ccf https://github.com/SunshineStream/Sunshine/releases/download/v2026.914.233613/Sunshine-Windows-AMD64-installer.msi
moonlight.zip 6f91d268b41ed5ca8066d9d7578dc403b8db190991ff48f00b1700465f8f7ebf https://github.com/moonlight-stream/moonlight-qt/releases/download/v6.2.0/MoonlightPortable-x64-6.2.0.zip
PACKAGES
chmod 700 "$work/worker.sh"
# Render mode stops here. Deployment queues the worker and returns to the shell.
$render_only && exit 0
systemd-run --no-block --unit=vast-reinstall \
    --property=StandardOutput=journal+console --property=StandardError=journal+console \
    /bin/bash "$work/worker.sh" "$target"
echo 'Queued. Follow progress: journalctl -fu vast-reinstall'
