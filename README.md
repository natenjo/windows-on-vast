<!-- SPDX-License-Identifier: ISC -->
# Windows gaming on Vast.ai

Run **gaming.py on your own computer** to find a Vast.ai KVM rental, prepare Windows, connect Tailscale, configure optional storage and pair your local Moonlight client with Sunshine. The Linux and Windows scripts are guest helpers called by the local wizard.

**Already running Windows from this project? Start with option 2. Option 6 destroys the Linux boot disk.** Renting and stopping instances remain manual actions in the Vast console. Searching never creates a charge.

## Start locally

Install Python 3.10+, OpenSSH (ssh and scp), Tailscale and Moonlight Qt with CLI support. Sign in to Tailscale locally. Optional SMB provisioning also requires local PowerShell (pwsh on macOS/Linux). Run these commands from a terminal:

```sh
git clone https://github.com/natenjo/windows-on-vast.git
cd windows-on-vast
python -m pip install -r requirements.txt
python gaming.py
```

Use python3 if required. The wizard loads [config.example.json](config.example.json) as defaults and saves overrides in **private/config.json**. Enter the Vast API key when searching or set vast_api_key in that private file. Use a key scoped to offer search. The key stays on your computer. The wizard tracks one VM at a time. Back up your private settings before switching guests.

| Option | What it does |
|---|---|
| 1 Search KVM | Set SSD capacity and minimum RAM, VRAM, effective vCPU, download and upload speeds. Enter accepts each displayed default. |
| 6 Install Windows | Stage the installer on a fresh Linux KVM guest, pin its future Windows SSH key and offer to reboot. |
| 2 Configure Windows | Connect over SSH, sign in to Tailscale, check for a monitor, optionally install the storage shortcut and pair Moonlight. |
| 7 Check display | Check an existing Windows guest and add a virtual display only if no working monitor is present. |
| 3 Pair | Check the Moonlight app list or pair an additional client. |
| 4 SSH | Open a Windows shell as vast. Also available via python gaming.py ssh or SSH.cmd on Windows. |
| 5 Desktop | Launch the Desktop stream over Tailscale. |
| 0 Exit | Close the wizard. The rental keeps running. |

## Choose a machine

Search returns up to 500 rentable single-GPU on-demand VM offers sorted by VM plus disk price. CC is the country code. DL/UL are host download/upload in Mbit/s. VM, SSD and Total are USD per hour for the selected capacity. In/Out are additional USD per GB transferred. Streaming mostly uses outbound traffic. A low hourly rate can be offset by high outbound charges.

Rent the selected offer in Vast with an x86-64 Ubuntu **KVM** image, at least 100 GB of disk, a compatible GeForce GPU and your SSH public key. Verify the direct Linux host key before connecting with ssh -p PORT root@IP. Option 6 requires that trusted entry in your normal known_hosts file. The SSH agent or default key must work without password prompts.

## Install on a fresh guest

Option 6 displays the target disks. Confirm the exact address only if the entire boot disk can be erased. The wizard streams install.sh to Linux over SSH, waits for the worker and saves the Windows public host key under private/. Reboot only after the key is saved. Once staged, even a later reboot can erase Linux. If interrupted before reboot, inspect journalctl -u vast-reinstall on Linux.

The guest installs Windows 11 Enterprise LTSC 2024 Evaluation, key-only OpenSSH, NVIDIA Game Ready 621.47, Tailscale, Sunshine and Moonlight. Windows Update is manual. Supply your own applicable Windows license. The pinned driver targets the RTX 5080. Check compatibility before choosing a different GPU.

SSH can become available before setup finishes. Use option 4 and check:

```cmd
type C:\ProgramData\VastWindows\state.json
type C:\ProgramData\VastWindows\setup.log
```

Wait for complete=true before option 2. To set a Windows desktop password interactively, run net user vast * in that shell.

## Connect and stream

For an existing guest supply its public IP, mapped SSH port and verified Windows known_hosts file. The wizard opens an SSH tunnel to Sunshine on the guest. Keep the web UI private. For a new Sunshine installation leave the password prompt blank to generate a random password stored locally. For an existing installation supply its credentials.

Approve the Tailscale login link in your browser when requested. Select the local Moonlight executable if it is outside PATH. The wizard submits the PIN for a fresh request from your Tailscale IP. If already paired, it skips registration. If app listing fails, check connectivity and existing clients before pairing again.

A successful app list verifies pairing only. If Moonlight reports **503** during capture initialization, run option 7. Option 2 offers the same check by default. The helper uses administrator SSH to install [Virtual Display Driver 26.12.3](https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/tag/26.12.3) on headless x64 guests. It verifies the archive SHA-256 and signed catalog, temporarily adds the pinned SignPath leaf certificate to Trusted Publishers during driver staging if needed, removes that temporary entry in a finally block, preserves existing display settings and restarts Sunshine after the new monitor appears. This can interrupt a stream. If a monitor is present already, it skips installation. Check the Sunshine log and NVIDIA driver if capture still fails. Stop the VM in Vast after gaming to avoid continued compute charges. Disk charges can continue.

## Optional SMB storage

Copy [storage.example.json](storage.example.json) to private/storage.json and edit the UTF-8 JSON. Keep the API key out of this file. Option 2 uploads only the storage configuration and helper over verified SSH. On the Windows desktop open **Hetzner H + S** and accept elevation. H: maps the share and S: attaches the configured NTFS VHDX read/write. Use only one writer. Eject the virtual disk before disconnecting storage. The helper never formats a disk.

The ignored private/ directory contains plaintext credentials. Restrict its permissions to your account. The guest storage settings are readable by vast, administrators and SYSTEM. The optional standalone Configure-Gaming.ps1 -JoinTailscale workflow also supports a single-use private/tailscale.key file. The Python wizard uses interactive browser sign-in.

Based on [windows-on-vast](https://github.com/reindertpelsma/windows-on-vast). See [LICENSE](LICENSE). Downloaded software retains its own licenses.
