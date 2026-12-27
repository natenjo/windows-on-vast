# Run from the streaming desktop. Explorer and elevated apps have separate SMB sessions.
param([switch]$Attach, [switch]$CheckOnly)
$ErrorActionPreference = 'Stop'
try {
    $cfg = Get-Content "$PSScriptRoot\storage.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.MountVhdx -ne $false -and $cfg.Vhdx -notmatch '^H:\\.+\.vhdx$') { throw 'Expected H:\path\disk.vhdx' }

    # Never disconnect an existing drive to make room.
    $mapping = Get-SmbMapping -LocalPath H: -ErrorAction SilentlyContinue
    if ($mapping -and $mapping.RemotePath -ne $cfg.Share) { throw 'H: already points to another share.' }
    if (!$mapping -or !(Test-Path H:\ -ErrorAction SilentlyContinue)) {
        if (!$mapping -and (Get-PSDrive H -ErrorAction SilentlyContinue)) { throw 'H: is already in use.' }
        $secret = ConvertTo-SecureString $cfg.Password -AsPlainText -Force
        $cred = [pscredential]::new($cfg.Username, $secret)
        New-PSDrive H FileSystem $cfg.Share -Credential $cred -Persist -Scope Global | Out-Null
    }
    if ($cfg.MountVhdx -eq $false) { Write-Host "H: connected."; return }
    $file = Get-Item -LiteralPath $cfg.Vhdx
    Write-Host "H: connected. Image size: $($file.Length) bytes."
    if ($CheckOnly) { return }

    # Keep H: available in Explorer. Elevate only the disk operation.
    if (!$Attach) {
        $child = Start-Process powershell.exe -Verb RunAs -Wait -PassThru -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File ""$PSCommandPath"" -Attach"
        if ($child.ExitCode) { throw 'Could not attach the image. See the administrator window.' }
        return
    }

    # Attach by UNC path. Never initialize or format a disk.
    $path = Join-Path $cfg.Share $cfg.Vhdx.Substring(3)
    $image = Get-DiskImage -ImagePath $path
    $mountedHere = $false
    try {
        if (!$image.Attached) {
            if (Get-PSDrive S -ErrorAction SilentlyContinue) { throw 'S: is occupied.' }
            $image = Mount-DiskImage -ImagePath $path -Access ReadWrite -NoDriveLetter -PassThru
            $mountedHere = $true
        }
        $disk = $image | Get-Disk
        if ($disk.IsReadOnly -or $disk.IsOffline) { throw 'Disk is read-only or offline.' }
        $parts = @($disk | Get-Partition | Where-Object { ($_ | Get-Volume -ErrorAction SilentlyContinue).FileSystem -eq 'NTFS' })
        if ($parts.Count -ne 1) { throw 'Expected exactly one NTFS partition.' }
        if ($parts[0].DriveLetter -ne 'S') {
            if ($parts[0].DriveLetter -or (Get-PSDrive S -ErrorAction SilentlyContinue)) { throw 'Drive letter conflict.' }
            $parts[0] | Set-Partition -NewDriveLetter S
        }
        if (!(Test-Path S:\)) { throw 'S: unavailable.' }
        Write-Host 'S: ready.'
    } catch {
        if ($mountedHere) { Dismount-DiskImage -ImagePath $path }
        throw
    }
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    if (!$CheckOnly) { Read-Host 'Press Enter to close' | Out-Null }
    exit 1
}
