<!-- SPDX-License-Identifier: ISC -->
# Windows gaming on Vast.ai

Convert a fresh x86-64 Vast.ai KVM rental to Windows 11 Enterprise LTSC 2024 Evaluation using the pinned upstream reinstall workflow. Windows runs as the guest and uses the GPU passed through by Vast. This fork targets the GeForce RTX 5080 rental.

## Provision a fresh VM

1. Rent a KVM instance with at least 100 GiB, for example with the Vast Ubuntu VM terminal image. Add your SSH public key in Vast and confirm SSH access as root. The script checks for at least 100 billion bytes on the boot disk.
2. Transfer `install.sh` to the guest and run the command below. **The subsequent Windows installation erases the entire Linux boot disk.**
3. Monitor `journalctl -fu vast-reinstall`. When the worker says it is ready, save the Windows SSH host key printed to the journal. Only then run `systemctl reboot`. The WinPE installer and Windows use different SSH identities.
4. After Windows setup, connect as `vast` with your SSH public key using the original mapped direct SSH port. Verify the pinned Windows SSH key. Check `C:\ProgramData\VastWindows\state.json` and `setup.log`. SSH may become ready before the apps and driver.
5. If you need a Windows desktop password, set it from your key-authenticated Windows SSH session with `net user vast *`. Enter it interactively. The installer generates an initial random password. Windows SSH accepts public keys and RDP is disabled.

```sh
sudo bash install.sh --erase-linux
```

This script is intended to be run inside the VM over SSH. It exceeds the Vast template inline script limit. Use `bash install.sh --render-only /tmp/vast-windows-review` to inspect the generated setup files without initiating the conversion.

## Gaming setup

- NVIDIA GeForce Game Ready 621.47 WHQL, pinned to a desktop Windows 11 driver. The setup checks NVIDIA signatures and validates the installed version and PCI display device. CUDA Toolkit is omitted because it is not needed for streaming.
- Tailscale in unattended mode. From Windows SSH, run `& "$env:ProgramFiles\Tailscale\tailscale.exe" up --unattended` and approve the login link for your tailnet.
- Sunshine host and Moonlight 6.2.0 portable client. The setup adds a Moonlight Start menu shortcut on the guest. For streaming **from** the VM, use Moonlight on your local PC.
- Windows Update is manual via Settings → Windows Update. The setup also excludes Windows Update driver delivery through policy.

On your PC forward the Sunshine configuration port through SSH:

```sh
ssh -N -L 47990:127.0.0.1:47990 -p PUBLIC_SSH_PORT vast@PUBLIC_IP
```

Open [the Sunshine web interface](https://localhost:47990), set the Sunshine credentials, then add the VM's Tailscale IP in your local Moonlight client. Enter Moonlight's PIN in Sunshine. Successful streaming requires a Windows display that Sunshine can capture.

Windows activation and a purchased license are outside the installer. See [LICENSE](LICENSE). Upstream and downloaded software retain their licenses.

## Personal storage and optional Tailscale enrollment

After Windows setup, run the following on your own PC in PowerShell from this checkout.
Create the private file once and edit it as UTF-8 JSON. Escape backslashes as in the example.

```powershell
New-Item -ItemType Directory private -Force
Copy-Item storage.example.json private/storage.json
notepad private/storage.json
.\Configure-Gaming.ps1 -Server PUBLIC_IP -Port PUBLIC_SSH_PORT -KnownHosts PATH_TO_PINNED_HOSTS
```

The ignored private directory stays local. The script uploads the plaintext storage settings over SSH
to the VM, where vast, Administrators and SYSTEM can read them. Protect both copies.
Run the command again to update settings. Disconnect old mappings first if changing servers.

For unattended Tailscale enrollment, optionally save a fresh single-use auth key as plain text
in private/tailscale.key and append -JoinTailscale to the command. The guest removes the key file
after the enrollment attempt. Delete the local copy after use. Otherwise use the browser flow above.

On the Windows desktop, double-click **Hetzner H + S** and accept the administrator prompt.
H: is a persistent SMB mapping. S: attaches the configured VHDX read/write for this boot.
Only open it on one machine at a time. Close games and eject the virtual disk in Disk Management
before disconnecting H: or moving to a different VM. The script never formats the disk.
