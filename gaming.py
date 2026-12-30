"""Interactive Vast KVM search and Windows gaming setup. Python 3.10+."""
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess as sp
import sys
import time

import requests
import urllib3

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / "private"
CONFIG = PRIVATE / "config.json"
FIELDS = dict(disk="SSD GB", ram="RAM GB", vram="VRAM GB", cores="vCPU",
              download="Download Mbit/s", upload="Upload Mbit/s")
EUROPE_COUNTRY_CODES = (
    "AD", "AL", "AM", "AT", "AX", "AZ", "BA", "BE", "BG", "BY", "CH", "CY", "CZ",
    "DE", "DK", "EE", "ES", "FI", "FO", "FR", "GB", "GE", "GG", "GI", "GR", "HR",
    "HU", "IE", "IM", "IS", "IT", "JE", "LI", "LT", "LU", "LV", "MC", "MD", "ME",
    "MK", "MT", "NL", "NO", "PL", "PT", "RO", "RS", "RU", "SE", "SI", "SK", "SM",
    "TR", "UA", "VA", "XK",
)


def ssh_tool(name):
    """Resolve a matching OpenSSH executable, skipping SSH.cmd and stale Windows copies."""
    if os.name == "nt":
        windows = os.environ.get("WINDIR")
        if windows:
            candidate = Path(windows) / "System32" / "OpenSSH" / (name + ".exe")
            if candidate.is_file():
                return str(candidate)
    for candidate in (shutil.which(name + ".exe"), shutil.which(name)):
        if candidate and (os.name != "nt" or Path(candidate).suffix.lower() == ".exe"):
            return candidate
    return None


def console_write(text):
    """Write remote output even when Windows' active console codec is limited."""
    stream = sys.stdout
    text = str(text)
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        safe = text.encode(encoding, errors="backslashreplace").decode(encoding, errors="replace")
        stream.write(safe)
    stream.flush()


# Vast's API distinguishes a full virtual machine from a Docker container with
# the `vm` create flag. Keep this probe shared by the console installer and the
# browser wizard so neither can stage the destructive installer in a container.
LINUX_RUNTIME_PROBE = r'''set +e
vm=$(systemd-detect-virt --vm 2>/dev/null)
container=$(systemd-detect-virt --container 2>/dev/null)
pid1=$(ps -p 1 -o comm= 2>/dev/null | tr -d '[:space:]')
systemd_state=not-systemd
if [ "$pid1" = systemd ] && command -v systemctl >/dev/null 2>&1; then
  systemd_state=$(systemctl is-system-running 2>&1)
fi
printf 'vm=%s\ncontainer=%s\npid1=%s\nsystemd_state=%s\n' \
  "${vm:-unknown}" "${container:-unknown}" "${pid1:-unknown}" "${systemd_state:-unknown}"
hostname
lscpu | grep -E '^(CPU|Socket|Core|Thread|Model name)' || true
lsblk -o NAME,SIZE,TYPE,MOUNTPOINTS 2>&1
'''


def save():
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf8")
    tmp.replace(CONFIG)


def ask(key, label):
    value = input(f"{label} [{cfg[key]}]: ").strip()
    if value:
        cfg[key] = int(value) if isinstance(cfg[key], int) else value
    return cfg[key]


def search():
    if not cfg["vast_api_key"]:
        cfg["vast_api_key"] = getpass.getpass("Vast API key: ").strip()
    for key, label in FIELDS.items():
        if ask(key, label) < (100 if key == "disk" else 0):
            raise ValueError("Use at least 100 GB SSD and non-negative thresholds.")
    save()
    rows = offers(cfg)
    show(rows)


def offers(cfg):
    # Vast returns storage_total_cost for allocated_storage, already in USD/hour.
    query = {"type": "on-demand", "limit": 500, "allocated_storage": cfg["disk"],
             "order": [["dph_total", "asc"]], "rented": {"eq": False},
             "rentable": {"eq": True}, "vms_enabled": {"eq": True},
             "disk_space": {"gte": cfg["disk"]}, "num_gpus": {"eq": 1},
             "cpu_cores_effective": {"gte": cfg["cores"]},
             "gpu_ram": {"gte": cfg["vram"] * 1000}, "cpu_ram": {"gte": cfg["ram"] * 1000},
             "inet_down": {"gte": cfg["download"]}, "inet_up": {"gte": cfg["upload"]}}
    if cfg.get("europe_only", False):
        query["geolocation"] = {"in": list(EUROPE_COUNTRY_CODES)}
    res = requests.post("https://console.vast.ai/api/v0/bundles/", json=query,
                        headers={"Authorization": "Bearer " + cfg["vast_api_key"]},
                        timeout=25, allow_redirects=False)
    res.raise_for_status()
    rows = [r for r in res.json()["offers"] if r.get("vms_enabled") is True and
            r["cpu_cores_effective"] >= cfg["cores"] and r["disk_space"] >= cfg["disk"]]
    return sorted(rows, key=lambda x: x["dph_total"])


def show(rows):
    print(f"{len(rows)} KVM offers (max. 500), {cfg['disk']} GB SSD. USD/h, Traffic USD/GB.")
    print("Offer     CC   GPU                VRAM   RAM vCPU    DL/UL       VM     SSD   Total   In/Out")
    for i, r in enumerate(sorted(rows, key=lambda x: x["dph_total"])):
        if i and i % 20 == 0 and input("Next 20? [Y/n] ").lower() == "n":
            break
        country = (r.get("geolocation") or "?").split(",")[-1].strip()
        print(f"{r['id']:9} {country:4} {r['gpu_name']:17} {r['gpu_ram']/1000:4.1f} "
              f"{r['cpu_ram']/1000:5.1f} {r['cpu_cores_effective']:4.1f} "
              f"{r['inet_down']:5.0f}/{r['inet_up']:<5.0f} {r['dph_base']:.4f} "
              f"{r['storage_total_cost']:.4f} {r['dph_total']:.4f} "
              f"{r['inet_down_cost']:.5f}/{r['inet_up_cost']:.5f}")


def ssh():
    host = str(ipaddress.ip_address(cfg["server"]))
    known = (ROOT / cfg["known_hosts"]).resolve()
    if not known.is_file():
        raise ValueError("Save the verified Windows host key first.")
    return [ssh_tool("ssh"), "-o", f"UserKnownHostsFile={known.as_posix()}",
            "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=12",
            "-p", str(int(cfg["port"])), "vast@" + host]


def guest(script, timeout=60):
    import base64
    code = "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';" + script
    encoded = base64.b64encode(code.encode("utf-16le")).decode()
    return sp.check_output(ssh() + ["powershell -NoProfile -OutputFormat Text -EncodedCommand " + encoded],
                           text=True, timeout=timeout).strip()


def deduplicate_sunshine_certificates():
    """Remove only repeated Sunshine entries that contain the same client certificate."""
    script = r"""
$ErrorActionPreference='Stop'
$path='C:\Program Files\Sunshine\config\sunshine_state.json'
$state=Get-Content $path -Raw | ConvertFrom-Json
$sha=[Security.Cryptography.SHA256]::Create()
foreach($device in $state.root.named_devices){
    if($device.uuid -and $device.cert){
        $cert=([string]$device.cert -replace '\s','')
        $bytes=[Text.Encoding]::UTF8.GetBytes($cert)
        $hash=([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-','')
        Write-Output ('VAST_CLIENT_CERT='+$device.uuid+'|'+$hash)
    }
}
"""
    records = []
    for line in guest(script, timeout=45).splitlines():
        match = re.fullmatch(r"VAST_CLIENT_CERT=([0-9A-Fa-f-]{36})\|([0-9A-Fa-f]{64})", line.strip())
        if match:
            records.append((match.group(1), match.group(2).lower()))
    duplicates = sunshine_duplicate_uuids(records)
    if not duplicates:
        return 0
    if not cfg.get("sunshine_password"):
        # A first-time automatic pairing creates and saves this password.
        # The post-pairing pass can then safely remove exact duplicates.
        return 0

    username, password = cfg["sunshine_user"], cfg["sunshine_password"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = ssh()
    tunnel = sp.Popen(command[:-1] + ["-N", "-o", "ExitOnForwardFailure=yes",
                                     "-L", f"127.0.0.1:{port}:127.0.0.1:47990", command[-1]])
    try:
        for _ in range(60):
            if tunnel.poll() is not None:
                raise RuntimeError("SSH tunnel failed while checking Sunshine certificates")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(.25)
        else:
            raise TimeoutError("Sunshine SSH tunnel did not become ready")

        session = requests.Session()
        session.trust_env = False
        session.verify = False
        session.auth = (username, password)
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        base = f"https://127.0.0.1:{port}/api"
        token = session.get(base + "/csrf-token", timeout=15).json()["csrf_token"]
        for uuid in duplicates:
            response = session.post(base + "/clients/unpair", json={"uuid": uuid},
                                    headers={"X-CSRF-Token": token}, timeout=15)
            response.raise_for_status()
            if not response.json().get("status"):
                raise RuntimeError("Sunshine did not remove a duplicate client certificate")
    finally:
        tunnel.terminate()
        tunnel.wait(timeout=10)
    return len(duplicates)


def sunshine_duplicate_uuids(records):
    """Return every UUID in a repeated certificate group, preserving unique clients.

    Sunshine 2026.914 can retain a stale identity when a client re-pairs. Leaving
    the first record behind is not enough: Sunshine may still reject that client
    after it accepts the PIN. Clear the complete conflicting identity group before
    pairing, while preserving all unrelated client certificates.
    """
    by_certificate = {}
    for uuid, fingerprint in records:
        by_certificate.setdefault(fingerprint, []).append(uuid)
    return [uuid for uuids in by_certificate.values() if len(uuids) > 1 for uuid in uuids]


def display(audio=False):
    """Check the monitor or playback endpoint and install only when missing."""
    command = ssh()
    command[0] = ssh_tool("scp")
    command[command.index("-p")] = "-P"
    target = command.pop()
    path = "C:/ProgramData/VastWindows/Install-Display.ps1"
    sp.run(command + [str(ROOT / "Install-Display.ps1"), target + ":" + path], check=True)
    sp.run(ssh() + ["powershell -NoProfile -ExecutionPolicy Bypass -File " + path + (" -Audio" if audio else "")],
           check=True, timeout=240)


def setup():
    ask("server", "Public IP")
    ask("port", "SSH port")
    ask("known_hosts", "Verified known_hosts file")
    save()
    ts = r"& 'C:\Program Files\Tailscale\tailscale.exe' "
    status = guest("(" + ts + "status --json | ConvertFrom-Json).BackendState")
    if status != "Running":
        print(guest("$ErrorActionPreference='Continue';" + ts +
                    'up --unattended --timeout=8s 2>&1 | % { "$_" }'))
        input("Sign in in your browser, then press Enter.")
    cfg["tail_ip"] = str(ipaddress.IPv4Address(guest(ts + "ip -4")))
    save()
    if input("Apply saved time zone and keyboard? [Y/n] ").lower() != "n":
        import preferences
        preferences.apply(sys.modules[__name__])
    if input("Check display and install a virtual monitor if missing? [Y/n] ").lower() != "n":
        display()
    if input("Check audio and install VB-CABLE if missing? [Y/n] ").lower() != "n":
        display(True)
    if input("Install the SMB shortcut from private/storage.json? [y/N] ").lower() == "y":
        storage()
    if input("Pair Moonlight? [Y/n] ").lower() != "n":
        pair()


def storage():
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        raise ValueError("Install PowerShell 7 locally for SMB setup.")
    sp.run([shell, "-NoProfile", "-File", str(ROOT / "Configure-Gaming.ps1"),
            "-Server", cfg["server"], "-Port", str(cfg["port"]),
            "-KnownHosts", str(ROOT / cfg["known_hosts"])], check=True)


def moon(action, *args):
    return [cfg["moonlight"], action, str(ipaddress.IPv4Address(cfg["tail_ip"])), *args]


def pair(auto=False, *, target_ip=None, ssh_command=None,
         sunshine_user=None, sunshine_password=None):
    target_ip = str(ipaddress.IPv4Address(target_ip or cfg["tail_ip"]))

    def moon_command(action, *args):
        return [cfg["moonlight"], action, target_ip, *args]

    if not auto and target_ip == cfg.get("tail_ip"):
        ask("moonlight", "Moonlight executable")
    if ssh_command is None:
        save()
    if sp.run(moon_command("list"), stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=25).returncode == 0:
        print("Already paired.")
        return
    if not auto and input("App list unavailable. Start a NEW pairing? [y/N] ").lower() != "y":
        return
    # Forward Sunshine only through the verified SSH connection.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = ssh_command or ssh()
    tunnel = sp.Popen(command[:-1] + ["-N", "-o", "ExitOnForwardFailure=yes",
                                     "-L", f"127.0.0.1:{port}:127.0.0.1:47990", command[-1]])
    try:
        for _ in range(60):
            if tunnel.poll() is not None:
                raise RuntimeError("SSH tunnel failed")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(.25)
        else:
            raise TimeoutError("SSH tunnel")
        enroll(port, auto, target_ip=target_ip,
               sunshine_user=sunshine_user, sunshine_password=sunshine_password)
    finally:
        tunnel.terminate()
        tunnel.wait()


def enroll(port, auto, *, target_ip=None, sunshine_user=None, sunshine_password=None):
    # Sunshine uses a self-signed certificate. The SSH host key authenticates the VM.
    session = requests.Session()
    session.trust_env = False
    session.verify = False
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def api(path, body=None, headers=None):
        response = session.request("GET" if body is None else "POST",
                                   f"https://127.0.0.1:{port}/api/{path}", json=body,
                                   headers=headers, allow_redirects=False, timeout=15)
        response.raise_for_status()
        return response.json()

    username = sunshine_user or cfg["sunshine_user"]
    password = sunshine_password if sunshine_password is not None else cfg["sunshine_password"]
    if not password:
        password = "" if auto else getpass.getpass("Sunshine password (blank for a new installation): ")
        if not password:
            password = secrets.token_urlsafe(27)
            if sunshine_password is None:
                cfg["sunshine_password"] = password
                save()
            if not api("password", dict(newUsername=username, newPassword=password,
                                        confirmNewPassword=password))["status"]:
                raise RuntimeError("Check Sunshine credentials")
        if sunshine_password is None:
            save()
    session.auth = (username, password)
    clients = api("clients/list")["named_certs"]
    if clients:
        # A previous Moonlight pairing can leave a named certificate behind even
        # when this client cannot list the host any more. Keep those existing
        # clients and let the fresh, PIN-authenticated request decide the pair.
        # Ubuntu's Wizard path removes duplicate certificate records afterward.
        print("Sunshine has saved clients; existing pairings will be preserved.")
        if not auto and input("Only continue for a different client. Continue? [y/N] ").lower() != "y":
            return
    token = api("csrf-token")["csrf_token"]
    # Only approve a fresh request from this machine's Tailscale address.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((target_ip or cfg["tail_ip"], 47989))
        local = sock.getsockname()[0]
    old = {x["id"] for x in api("pin")["pairings"]}
    pin = str(secrets.randbelow(9000) + 1000)
    pair_command = [cfg["moonlight"], "pair", str(ipaddress.IPv4Address(target_ip or cfg["tail_ip"])),
                    "--pin", pin]
    client = sp.Popen(pair_command, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    try:
        for _ in range(20):
            time.sleep(.6)
            new = [x for x in api("pin")["pairings"] if x["address"] == local and x["id"] not in old]
            if len(new) == 1:
                result = api("pin", dict(pairing_id=new[0]["id"], pin=pin, name=socket.gethostname()),
                             {"X-CSRF-Token": token})
                if result["status"]:
                    break
                raise RuntimeError("PIN rejected")
        else:
            raise TimeoutError("No unique new Moonlight request")
        try:
            client.wait(timeout=12)
        except sp.TimeoutExpired:
            pass
    finally:
        if client.poll() is None:
            client.terminate()
            client.wait()
    sp.run([cfg["moonlight"], "list", str(ipaddress.IPv4Address(target_ip or cfg["tail_ip"]))],
           check=True, timeout=25)


def install(prompt=input, trust=None, target="windows11"):
    """Stage a clean Windows install only on an explicitly selected fresh KVM guest."""
    targets = {
        "windows11": "Windows 11 Enterprise LTSC 2024 Evaluation",
        "windows-server-2025": "Windows Server 2025 Datacenter Evaluation (Desktop Experience)",
    }
    if target not in targets:
        raise ValueError("Choose Windows 11 or Windows Server 2025 for this installer.")
    print(f"Target OS: {targets[target]}")
    host = str(ipaddress.IPv4Address(prompt("Fresh Linux guest IP: ").strip()))
    port = int(prompt("Direct SSH port: "))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    remote = [ssh_tool("ssh"), "-p", str(port), "-o", "StrictHostKeyChecking=yes", "root@" + host]
    if trust:
        remote[1:1] = ["-o", "UserKnownHostsFile=" + trust.as_posix(), "-o", "BatchMode=yes"]
    probe = sp.run(remote + ["bash -s"], input=LINUX_RUNTIME_PROBE.encode("utf-8"),
                   capture_output=True, timeout=30, check=False)
    stdout = probe.stdout.decode("utf-8", errors="replace")
    stderr = probe.stderr.decode("utf-8", errors="replace")
    console_write(stdout)
    if stderr:
        console_write(stderr)
    if probe.returncode:
        raise sp.CalledProcessError(probe.returncode, remote, output=stdout, stderr=stderr)
    values = dict(line.split("=", 1) for line in stdout.splitlines() if "=" in line)
    systemd_state = values.get("systemd_state", "unknown").strip()
    if (values.get("vm", "").strip() not in ("kvm", "qemu") or
            values.get("container", "").strip() != "none" or
            values.get("pid1", "").strip() != "systemd" or
            systemd_state not in ("running", "degraded")):
        raise RuntimeError(
            "This SSH endpoint is not a ready full KVM guest "
            f"(vm={values.get('vm', 'unknown')}, container={values.get('container', 'unknown')}, "
            f"PID 1={values.get('pid1', 'unknown')}, systemd={systemd_state}). "
            "The installer was not staged and the disk was not changed."
        )
    warning = f"ERASE {host}:{port}"
    if prompt(f"All data on this boot disk will be lost. Type {warning}: ") != warning:
        return
    staged = sp.run(remote + [f"bash -s -- --erase-linux {target}"], input=(ROOT / "install.sh").read_bytes(),
                    capture_output=True, timeout=3600, check=False)
    if staged.stdout:
        console_write(staged.stdout.decode("utf-8", errors="replace"))
    if staged.stderr:
        console_write(staged.stderr.decode("utf-8", errors="replace"))
    if staged.returncode:
        raise sp.CalledProcessError(staged.returncode, remote,
                                    output=staged.stdout, stderr=staged.stderr)
    work = "/var/lib/vast-reinstall"
    print("Waiting for boot files. To diagnose, check journalctl -u vast-reinstall.")
    key = sp.check_output(remote + [
        f"cd {work} && while ! test -f armed; do systemctl is-active --quiet vast-reinstall || exit 1; sleep 3; done; "
        f"test -f {work}/armed && cat {work}/payload/ssh_host_ed25519_key.pub"
    ], timeout=1200, text=True).split()
    if not key or key[0] != "ssh-ed25519":
        raise ValueError("Missing Windows host key")
    name = host if port == 22 else f"[{host}]:{port}"
    path = PRIVATE / f"windows-{host}-{port}.hosts"
    path.write_text(f"{name} {key[0]} {key[1]}\n", encoding="ascii")
    cfg.update(server=host, port=port, known_hosts=str(path.relative_to(ROOT)),
               tail_ip="", sunshine_password="")
    save()
    print("Windows host key saved. The next boot will erase Linux.")
    if prompt(f"Reboot into {targets[target]} Setup now? [y/N] ").lower() == "y":
        sp.run(remote + ["systemctl reboot"], check=True)
        if target == "windows-server-2025":
            print("The same Windows gaming bootstrap will install NVIDIA, Tailscale, Sunshine, Moonlight and RDP.")
            print("After setup completes, run Configure Windows (menu 2) for regional settings, storage, sign-in and pairing.")
        else:
            print("Run Configure Windows after installation completes.")


if __name__ == "__main__":
    os.umask(0o077)
    PRIVATE.mkdir(exist_ok=True, mode=0o700)
    cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8-sig"))
    if CONFIG.exists():
        cfg.update(json.loads(CONFIG.read_text(encoding="utf-8-sig")))
    actions = {"9": lambda: install(target="windows-server-2025"),
               "8": lambda: display(True), "7": display, "6": install, "1": search, "2": setup, "3": pair, "4": lambda: sp.run(ssh()),
               "5": lambda: sp.run(moon("stream", "Desktop"))}
    while True:
        choice = "4" if sys.argv[1:] == ["ssh"] else input(
            "\n1 Search KVM  2 Configure Windows  3 Pair  4 SSH  5 Desktop  6 Install Windows  7 Check display  8 Check audio  9 Install Windows Server 2025  0 Exit > ")
        if choice == "0":
            break
        try:
            actions[choice]()
        except (ValueError, KeyError, OSError, RuntimeError, sp.SubprocessError) as error:
            print("Error:", error)
        if sys.argv[1:] == ["ssh"]:
            break
