# Run locally after Windows setup. Only send credentials over verified SSH.
param(
    [Parameter(Mandatory)][string]$Server,
    [Parameter(Mandatory)][int]$Port,
    [Parameter(Mandatory)][string]$KnownHosts,
    [switch]$JoinTailscale
)
$ErrorActionPreference = 'Stop'
$options = @('-o',"UserKnownHostsFile=$KnownHosts",'-o','StrictHostKeyChecking=yes','-o','BatchMode=yes')
$target = "vast@$Server"
function Invoke-Guest([string]$Code) {
    $code64 = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes('$ErrorActionPreference="Stop";$ProgressPreference="SilentlyContinue";'+$Code))
    ssh @options -p $Port $target "powershell.exe -NoProfile -OutputFormat Text -EncodedCommand $code64"
    if ($LASTEXITCODE) { throw 'Remote setup failed.' }
}

# Stage files in the installer directory, accessible only to admins and SYSTEM.
$files = @("$PSScriptRoot\Connect-Storage.ps1","$PSScriptRoot\private\storage.json")
if ($JoinTailscale) { $files += "$PSScriptRoot\private\tailscale.key" }
scp @options -P $Port @files "${target}:C:/ProgramData/VastWindows/"
if ($LASTEXITCODE) { throw 'Upload failed.' }

# Give only the gaming account read access alongside admins and SYSTEM.
Invoke-Guest {
    $source = 'C:\ProgramData\VastWindows'
    $folder = 'C:\Program Files\VastStorage'
    New-Item $folder -ItemType Directory -Force | Out-Null
    icacls $folder /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' "$($env:COMPUTERNAME)\vast:(OI)(CI)RX"
    if ($LASTEXITCODE) { throw 'Failed to protect storage folder.' }
    foreach ($name in 'Connect-Storage.ps1','storage.json') {
        Copy-Item "$source\$name" $folder -Force
        Remove-Item -LiteralPath "$source\$name"
    }
    $desktop = [Environment]::GetFolderPath('DesktopDirectory')
    New-Item $desktop -ItemType Directory -Force | Out-Null
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut("$desktop\Hetzner H + S.lnk")
    $link.TargetPath = "$PSHOME\powershell.exe"
    $link.Arguments = "-NoProfile -ExecutionPolicy Bypass -File ""$folder\Connect-Storage.ps1"""
    $link.Save()
}

# Optional one-time enrollment. Never put the key itself on the command line.
if ($JoinTailscale) {
    Invoke-Guest {
        $key = 'C:\ProgramData\VastWindows\tailscale.key'
        try {
            & 'C:\Program Files\Tailscale\tailscale.exe' up --unattended "--auth-key=file:$key" --timeout=45s
            if ($LASTEXITCODE) { throw 'Tailscale enrollment failed.' }
        } finally { Remove-Item -LiteralPath $key -Force }
    }
}
