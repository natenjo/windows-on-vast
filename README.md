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
