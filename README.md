<!-- SPDX-License-Identifier: ISC -->
# Windows gaming on Vast.ai

Start **wizard.py on your own computer** to search and rent a Vast.ai KVM guest, install Windows and pair your local Moonlight client. The browser connects only to a local Python server. The server calls Vast, SSH and the guest helpers.

**Already running Windows?** Use the console below for your existing machine. Renting creates a new paid instance. The fresh installation replaces Linux and erases its boot disk.

## Start locally

Install Python 3.10+, OpenSSH (ssh, scp, ssh-keyscan and ssh-keygen), Tailscale and Moonlight Qt with CLI support. Sign in to Tailscale locally. Optional SMB provisioning also requires local PowerShell (pwsh on macOS/Linux). Run these commands from a terminal:

```sh
git clone https://github.com/natenjo/windows-on-vast.git
cd windows-on-vast
python -m pip install -r requirements.txt
python wizard.py
```

On Windows you can also double-click **Wizard.cmd** after installing dependencies. Keep the terminal open. The browser uses a private link on 127.0.0.1:8765. Do not share that link. If the Wizard is already running, opening **Wizard.cmd** again reopens its existing private link instead of starting a second server. Only run one deployment at a time.

## Rent and deploy in the browser

1. Add your SSH public key to the Vast account first. Your SSH agent or default key must work without password prompts. Have a Vast API key with offer search, instance creation and instance read permissions ready. The wizard saves it to **private/config.json** after a successful search. See [config.example.json](config.example.json) for the defaults. If Moonlight is outside PATH, set moonlight to the full executable path there before renting.
2. Enter the disk size and minimum RAM, VRAM, effective vCPU and bandwidth. Search is free. The search only includes hosts whose Vast API `vms_enabled` field is true. Use **Only show hosts in Europe** to limit the API search to European country codes; this setting is saved in **private/config.json** and reused for later searches. Filter results by location or hardware. Choose a compatible NVIDIA GeForce machine. The offer API supplies the host CPU model, host vCPU count and effective vCPUs allocated to the offer. It does not disclose the guest socket/core/thread layout. See Vast's [offer fields](https://docs.vast.ai/cli/reference/search-offers). Check both hourly cost and traffic rates.
3. Optionally select SMB and a writable NTFS VHDX. Saved values are suggested. Leave the password blank only to reuse it for the same share and username. Optionally enable local Moonlight pairing.
4. Type **RENT followed by the offer ID** and click **Rent and set up Windows**. Before sending the paid request, the wizard checks that a local public SSH key is registered with Vast. It uses the `docker.io/vastai/kvm:ubuntu_terminal` image in `args` mode, which preserves the image's `/root/kaalia-vm-supervisor` entrypoint, and passes that matching public key into the guest. It explicitly requests a running initial state and maps guest SSH (`22/tcp`) and Tailscale (`41641/udp`). Do not change this to Vast's `ssh_direct` runtype: Vast's API replaces the image entrypoint for SSH runtypes, so SSH can land in the outer Docker container instead of the Ubuntu guest. The wizard submits a paid [Vast rental request](https://docs.vast.ai/api-reference/creating-instances-with-api) and will not automatically retry it. If the result is uncertain, check the Vast console before booking again.
5. After SSH becomes available, the wizard checks that the endpoint is a full KVM guest, not a Docker container, and that systemd is running. This check happens before Tailscale installation or any disk-changing command. If the runtime is incompatible, the wizard displays the detected VM/container/PID 1 values and stops with the disk unchanged. Only then does it read the Linux guest's socket/core/thread topology and compare its logical CPU count with Vast's advertised vCPU allocation. A shortfall stops deployment before disk changes. It also checks outbound UDP from Linux with Tailscale `netcheck` and reads Vast's UDP 41641 mapping. The first SSH host key is captured and pinned automatically; there is no separate fingerprint button. The deployment page shows when its latest status response arrived from the local Wizard server; this confirms the page and Wizard are communicating, while SSH/Vast steps provide the guest's actual readiness. After the preflight, the wizard prepares Windows, reboots the guest, waits for setup, sets a unique login password and checks display and audio.
6. Approve Tailscale in the browser. The wizard can then exchange a pairing PIN with the local Moonlight client and record whether a test ping used a direct path or a DERP relay. Start Desktop in Moonlight or use console option 5. Open the storage shortcut inside Windows to map drives.

Offers are shown as paged cards. The wizard reduces the number of cards on shorter or narrower screens and does not put the results in a nested scrolling table.

The wizard also lists existing Vast rentals, including their status, hardware, network, location and current total hourly rate. A running instance whose image looks like a Vast KVM image and has mapped SSH can be selected for Windows deployment without renting a second instance, but the image name alone does not prove that the instance was created as a VM. The same runtime preflight checks the actual SSH environment before any disk-changing command. Confirm `DEPLOY INSTANCE_ID`; then the runtime and CPU checks run and the first SSH host key is pinned automatically. This is trust on first use: a saved key change is rejected, but the first key received from Vast's mapped SSH endpoint is accepted without a separate user comparison. Tailscale's Linux preflight is an early signal, not proof of a direct peer path: direct versus DERP depends on both devices, and the final route is checked after Windows joins the tailnet. Stopped instances must be started in Vast first, which resumes compute billing. Each instance card also has a separately confirmed destroy action. In a failed deployment, the error panel offers the same permanent deletion with a typed `DELETE INSTANCE_ID` confirmation. One CPU layout is an exception: 4 or more sockets with exactly 1 core per socket is logged as unsuitable for that machine and host, then the instance is automatically destroyed before any disk changes. Destroy removes the instance and its disk; it is not a stop/pause action.

The selected KVM image's supervisor accepts a vCPU count and TCP/UDP forwarding inputs. Inspection of the current `ubuntu_terminal` image found no socket/core/thread topology option in its exposed configuration. Its generated libvirt XML has a vCPU count and host-passthrough CPU, without an explicit guest topology. The offer API provides a host CPU count and the vCPU allocation but no guest topology, so the wizard does not show a speculative guest-layout offer field. It checks the actual Linux layout before disk changes and records observed host findings in the private comments. The vCPU quantity can be set, but the current image/template does not provide a supported way to set sockets versus cores.

The KVM image is a Docker image whose entrypoint starts a separate Ubuntu guest under QEMU. The SSH runtime must preserve that entrypoint. A previous Wizard request used `ssh_direct`, which let Vast replace it with generic container SSH startup; the Linux preflight then correctly detected the outer Docker container. The corrected request uses `args` mode and maps TCP port 22 to the guest. The `vms_enabled` offer filter remains in place. The Vast `vm=true` field is not used for this image-based KVM flow.

For Tailscale, the wizard requests Vast mapping of UDP 41641. Vast assigns an external UDP port and the KVM supervisor forwards the internal port to the Windows guest. This gives Tailscale a predictable guest port, but a direct path still depends on NAT and firewall behavior at both ends. The wizard records the allocated host port and tests the resulting Tailscale route. Vast documents TCP/UDP port mappings as `-p` keys in the instance `env` object. See [Vast API port mappings](https://docs.vast.ai/api-reference/creating-instances-with-api#environment-variables-and-ports) and [Tailscale's default UDP port](https://tailscale.com/docs/reference/connection-types). The existing instance cannot gain this creation-time mapping through the wizard; it applies to future rentals.

Closing the wizard does **not** stop billing. Stop or destroy the instance from Vast when done. If interrupted, check private/deployment.json and the Vast instance list before continuing. The wizard does not resume a partially completed installation automatically. A new rental backs up the previous connection config to private/before-INSTANCE_ID.json.

If the SSH wait fails, the deployment panel includes a permanent-delete control for that failed instance. It first asks you to type `DELETE INSTANCE_ID`, then checks that Vast still returns that exact instance before sending the documented DELETE request. Deletion permanently removes the instance and its disk. The only automatic deletion rule is the unsuitable CPU layout described above; other failed preflights leave the instance available for review. On Windows, SSH and its companion programs resolve from the OpenSSH installation instead of a same-named project `.cmd` helper or stale `System32` copy. Host-key discovery tries `ssh-keyscan` and `ssh-keygen`, then falls back to a normal SSH handshake with authentication disabled and curve25519 key exchange. Linux preflight records runtime type, CPU topology and Tailscale UDP readiness before Windows staging. A restart during the safe pre-install wait resumes that preflight. The wizard installs Tailscale on the disposable Linux guest only when needed for `netcheck`; it does not authenticate that Linux guest to the tailnet.

## Windows login

- **Username:** `vast`. Choose password sign-in on the Windows lock screen.
- **Web deployments:** Open **private/login-INSTANCE_ID.json** on the computer that ran the wizard. Replace INSTANCE_ID with the numeric Vast instance ID. This file is created when Windows provisioning completes. Keep it private.
- **Older or console-only installations:** The installer initially generates a random password. Use the SSH shortcut and run `net user vast *` to set a new password interactively if you do not know it.
- SSH uses public keys. Sunshine has its own credentials. Neither the API key nor the Tailscale login is the Windows password.

## Existing VM and console tools

Run `python gaming.py` from the repository. The console uses the same private configuration. The following options are independent of the browser.

| Option | What it does |
|---|---|
| 1 Search KVM | Set SSD capacity and minimum RAM, VRAM, effective vCPU, download and upload speeds. Enter accepts each displayed default. |
| 6 Install Windows | Stage the installer on a fresh Linux KVM guest, pin its future Windows SSH key and offer to reboot. |
| 2 Configure Windows | Connect over SSH, sign in to Tailscale, check for a monitor, optionally install the storage shortcut and pair Moonlight. |
| 7 Check display | Check an existing Windows guest and add a virtual display only if no working monitor is present. |
| 8 Check audio | Check the playback endpoint and install VB-CABLE only if missing. |
| 3 Pair | Check the Moonlight app list or pair an additional client. |
| 4 SSH | Open a Windows shell as vast. Also available via python gaming.py ssh or SSH.cmd on Windows. |
| 5 Desktop | Launch the Desktop stream over Tailscale. |
| 0 Exit | Close the wizard. The rental keeps running. |

## Choose a machine

Search returns up to 500 rentable single-GPU on-demand VM offers with at least two direct ports, sorted by VM plus disk price. This reserves availability for SSH and the Tailscale UDP mapping. CC is the country code. DL/UL are host download/upload in Mbit/s. VM, SSD and Total are USD per hour for the selected capacity. In/Out are additional USD per GB transferred. Streaming mostly uses outbound traffic. A low hourly rate can be offset by high outbound charges.

For a console-only installation, rent the selected offer manually in Vast with an x86-64 Ubuntu **KVM** image, at least 100 GB of disk, a compatible GeForce GPU and your SSH public key. Verify the direct Linux host key before connecting with ssh -p PORT root@IP. Option 6 requires that trusted entry in your normal known_hosts file. The SSH agent or default key must work without password prompts.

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

## Sound on headless Windows

The browser deployment and console option 2 check Windows audio. Option 8 repairs an existing VM. If no working playback endpoint exists, the helper downloads [VB-CABLE](https://vb-audio.com/Cable/) from its publisher, checks the pinned SHA-256 and Microsoft-signed catalog, creates the audio device and restarts Sunshine. Reconnect Moonlight after installation. Select Speakers (VB-Audio Virtual Cable) if you have multiple outputs. The driver is subject to its publisher's licensing terms.

## Optional SMB storage

For console setup, copy [storage.example.json](storage.example.json) to private/storage.json and edit the UTF-8 JSON. Keep the API key out of this file. Option 2 uploads only the storage configuration and helper over verified SSH. On the Windows desktop open **Hetzner H + S** and accept elevation. H: maps the share and, unless MountVhdx is false, S: attaches the configured NTFS VHDX read/write. Use only one writer. Eject the virtual disk before disconnecting storage. The helper never formats a disk.

The ignored private/ directory contains plaintext credentials. Restrict its permissions to your account. The guest storage settings are readable by vast, administrators and SYSTEM. The optional standalone Configure-Gaming.ps1 -JoinTailscale workflow also supports a single-use private/tailscale.key file. The Python wizard uses interactive browser sign-in.

Based on [windows-on-vast](https://github.com/reindertpelsma/windows-on-vast). See [LICENSE](LICENSE). Downloaded software retains its own licenses.

## Regional settings and rental history

Select a time zone and keyboard after choosing an offer. **Save regional defaults** stores both in private/config.json without renting. The wizard also saves the choices on confirmation. Option 2 can apply them to an existing VM. Windows keeps its display language. Sign out and back in if existing apps keep the old layout.

Each rental or Windows deployment run is recorded in a UTF-8 JSON file in private/history/ named after the instance ID. A readable log is written to private/logs/deployment-INSTANCE_ID.log for the first run and deployment-INSTANCE_ID-run-N.log for later runs on the same rental. Each log has UTC timestamps, elapsed time from that run's start, stages and messages. The JSON record keeps each run's events and status, offer or instance hardware, prices, disk allocation, host ID, machine ID and an optional editable comment. If Windows setup reaches the hardware check, the record also contains Windows-visible processor counts and memory. Advertised shared vCPUs can differ from guest-visible processors.

Open **Deployment history** to review rentals, see timestamped steps and edit notes. Search results always show comments from matching machine and host records, including a different machine on a previously used host. Every displayed previous comment can be edited directly on its offer card; editing deployment-history notes also updates the matching history entry. Comments support up to 10,000 characters. Each offer card also has an **Add private offer comment** editor so you can annotate an offer before renting it. Notes are kept on this computer in the ignored **private/offer-comments.json** and associated with offer, machine and host IDs. Linux runtime, CPU and Tailscale UDP preflight observations, plus the final direct/DERP result when the Windows peer check runs, are also saved by host ID, so later offers from that host can show the earlier topology and network signals. Each offer card shows matching offers returned for that host in the current API search and how many of your own current Vast instances are on that host. Vast's public API lists your instances, not all renters' instances, so a host-wide rental total is unavailable. New means no local match. The API key field shows a masked preview of the saved key and says that it is configured; leave it blank unless replacing it. The wizard does not download the full account history. Notes and history stay on this computer.
