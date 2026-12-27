# Windows x64 only. Run over authenticated administrator SSH on a headless guest.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
function HasMonitor {
    return [bool](Get-PnpDevice -PresentOnly | Where-Object { $_.Class -eq 'Monitor' -and $_.Status -eq 'OK' })
}
if (HasMonitor) { Write-Output 'Monitor already present. No changes.'; exit 0 }
if (Get-PnpDevice -PresentOnly | Where-Object { $_.HardwareID -contains 'Root\MttVDD' }) {
    throw 'Virtual display already registered but no monitor detected. Check Device Manager.'
}

# Verify the release before extraction and let Windows validate the driver package.
$dir = 'C:\ProgramData\VastWindows\Display'
New-Item $dir -ItemType Directory -Force | Out-Null
$url = 'https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/26.12.3/VirtualDisplayDriver-x64.Driver.Only.zip'
Invoke-WebRequest -UseBasicParsing $url -OutFile "$dir\driver.zip" -TimeoutSec 90
if ((Get-FileHash "$dir\driver.zip").Hash -ne '9238068c6288e05445381e7bfb111d71e1a554d44f5f9293d5156d181c83c066') { throw 'Unexpected display driver hash' }
Expand-Archive "$dir\driver.zip" $dir -Force
$sig = Get-AuthenticodeSignature "$dir\MttVDD.cat"
if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Thumbprint -ne '3CF8CF26D8BA266C3A483AB7D26D4A818E317D76') { throw 'Invalid driver catalog' }
# SSH cannot display the publisher dialog. Trust only the verified leaf
# during staging, preserving any existing administrator trust decision.
$store = [Security.Cryptography.X509Certificates.X509Store]::new('TrustedPublisher','LocalMachine')
$store.Open('ReadWrite')
$added = $false
try {
    if (!$store.Certificates.Contains($sig.SignerCertificate)) {
        $store.Add($sig.SignerCertificate)
        $added = $true
    }
    pnputil /add-driver "$dir\MttVDD.inf"
    if ($LASTEXITCODE) { throw 'Driver staging failed' }
} finally {
    if ($added) { $store.Remove($sig.SignerCertificate) }
    $store.Close()
}
$settings = 'C:\VirtualDisplayDriver'
New-Item $settings -ItemType Directory -Force | Out-Null
if (!(Test-Path "$settings\vdd_settings.xml")) { Copy-Item "$dir\vdd_settings.xml" $settings }

# Staging an INF alone does not create a device. Register one root display
# through Windows SetupAPI, then ask Plug and Play to bind the staged driver.
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.ComponentModel;
public static class VirtualMonitor {
    [StructLayout(LayoutKind.Sequential)]
    struct Device { public int size; public Guid cls; public int id; public IntPtr reserved; }
    [DllImport("setupapi.dll", SetLastError=true)]
    static extern IntPtr SetupDiCreateDeviceInfoList(ref Guid cls, IntPtr parent);
    [DllImport("setupapi.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool SetupDiCreateDeviceInfo(IntPtr list, string name, ref Guid cls, string desc, IntPtr parent, int flags, ref Device dev);
    [DllImport("setupapi.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool SetupDiSetDeviceRegistryProperty(IntPtr list, ref Device dev, int prop, byte[] data, int length);
    [DllImport("setupapi.dll", SetLastError=true)]
    static extern bool SetupDiCallClassInstaller(int action, IntPtr list, ref Device dev);
    [DllImport("setupapi.dll")]
    static extern bool SetupDiDestroyDeviceInfoList(IntPtr list);
    public static void Register() {
        Guid cls = new Guid("4d36e968-e325-11ce-bfc1-08002be10318");
        Device dev = new Device { size = Marshal.SizeOf(typeof(Device)) };
        byte[] ids = System.Text.Encoding.Unicode.GetBytes("Root\\MttVDD\0\0");
        IntPtr list = SetupDiCreateDeviceInfoList(ref cls, IntPtr.Zero);
        if (list == new IntPtr(-1)) throw new Win32Exception();
        try {
            // Generate a unique device ID, set SPDRP_HARDWAREID, then DIF_REGISTERDEVICE.
            if (!SetupDiCreateDeviceInfo(list,"Display",ref cls,null,IntPtr.Zero,1,ref dev)
                || !SetupDiSetDeviceRegistryProperty(list,ref dev,1,ids,ids.Length)
                || !SetupDiCallClassInstaller(0x19,list,ref dev)) throw new Win32Exception();
        } finally { SetupDiDestroyDeviceInfoList(list); }
    }
}
"@
[VirtualMonitor]::Register()
pnputil /add-driver "$dir\MttVDD.inf" /install
for ($i=0; $i -lt 15; $i++) {
    Start-Sleep 2
    if (HasMonitor) {
        Restart-Service SunshineService
        Write-Output 'Monitor detected. Sunshine restarted.'
        exit 0
    }
}
throw 'No monitor detected after registration. Check the Windows device status.'

