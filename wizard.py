"""Local-only Windows gaming wizard. Start with python wizard.py."""
import base64
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess as sp
import threading
import time
import webbrowser

from flask import Flask, abort, request, Response
import requests
import gaming as g
import preferences as pref

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 32768
token = secrets.token_urlsafe(32)
lock = threading.Lock()
storage_path = g.PRIVATE / "storage.json"
job_path = g.PRIVATE / "deployment.json"
offer_comments_path = g.PRIVATE / "offer-comments.json"
catalog = {}
revision = None
state = {"stage": "idle", "message": "", "since": None, "events": []}
active_instance = None
root = "http://127.0.0.1:8765"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def write(path, data):
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf8")
    tmp.replace(path)


def init():
    os.umask(0o077)
    g.PRIVATE.mkdir(mode=0o700, exist_ok=True)
    g.cfg = read(g.ROOT / "config.example.json") | read(g.CONFIG)


@app.before_request
def protect():
    if request.host != root.split("//")[1]:
        abort(403)
    if request.method == "POST" and (
        request.headers.get("Origin") != root or not request.is_json or
        not secrets.compare_digest(request.headers.get("X-Wizard", ""), token)
    ):
        abort(403)


@app.after_request
def headers(response):
    response.headers.update({"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                             "Referrer-Policy": "no-referrer",
                             "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'"})
    return response


@app.get("/")
def index():
    return Response((g.ROOT / "wizard.html").read_text(encoding="utf-8"),
                    content_type="text/html; charset=utf-8")


@app.get("/wizard.js")
def script():
    return Response((g.ROOT / "wizard.js").read_text(encoding="utf-8"),
                    content_type="text/javascript; charset=utf-8")


def vast(method, url, **kwargs):
    r = requests.request(method, "https://console.vast.ai/api/v0/" + url,
                         headers={"Authorization": "Bearer " + g.cfg["vast_api_key"]},
                         allow_redirects=False, timeout=30, **kwargs)
    try:
        result = r.json()
    except ValueError:
        result = None
    if not r.ok:
        detail = None
        if isinstance(result, dict):
            detail = result.get("msg") or result.get("error") or result.get("message") or result.get("detail")
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("error")
        detail = str(detail or r.reason or "request rejected")
        if g.cfg["vast_api_key"]:
            detail = detail.replace(g.cfg["vast_api_key"], "[redacted]")
        detail = detail[:300]
        raise ValueError(f"Vast API returned HTTP {r.status_code}: {detail}")
    if result is None:
        raise ValueError("Vast API returned a response that was not valid JSON.")
    return result


def quote(row):
    return {key: row.get(key) for key in (
        "id", "machine_id", "host_id", "disk_name", "num_gpus", "gpu_name", "gpu_ram", "cpu_name", "cpu_cores", "cpu_cores_effective",
        "cpu_ram", "disk_space", "geolocation", "inet_down", "inet_up", "reliability",
        "dph_base", "storage_total_cost", "inet_down_cost", "inet_up_cost", "dph_total")}


def check_offer(row):
    c = g.cfg
    return (row.get("vms_enabled") and row["num_gpus"] == 1 and row.get("direct_port_count", 0) >= 2 and
            row["gpu_ram"] >= 1000*c["vram"] and row["cpu_ram"] >= 1000*c["ram"] and
            row["inet_down"] >= c["download"] and row["inet_up"] >= c["upload"] and
            row["cpu_cores_effective"] >= c["cores"] and row["disk_space"] >= c["disk"])


def progress(message, stage="working", **extra):
    global state
    timestamp = pref.now()
    events = [*state.get("events", []), {"time": timestamp, "stage": stage, "message": message}]
    state = dict(stage=stage, message=message, since=timestamp, events=events, **extra)
    if active_instance is not None:
        pref.update(active_instance, events=events)


def offer_comments_for(row):
    data = read(offer_comments_path)
    comments = data.get("comments", [])
    changed = False
    for comment in comments:
        if str(comment.get("offer_id")) == str(row.get("id")):
            for key in ("machine_id", "host_id"):
                if comment.get(key) is None and row.get(key) is not None:
                    comment[key] = row[key]
                    changed = True
    if changed:
        write(offer_comments_path, data)

    def same(comment, key):
        return (comment.get(key) is not None and row.get(key) is not None and
                str(comment[key]) == str(row[key]))

    return [comment for comment in comments if
            str(comment.get("offer_id")) == str(row.get("id")) or
            same(comment, "machine_id") or same(comment, "host_id")]


def wait_for(probe, minutes):
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        try:
            result = probe()
            if result:
                return result
        except (sp.SubprocessError, requests.ConnectionError, requests.Timeout):
            pass
        time.sleep(10)
    raise TimeoutError("Timed out. Check the rental and its logs before retrying.")


def find_guest(job):
    item = vast("GET", f"instances/{job['id']}/")["instances"]
    if int(item["machine_id"]) != job["machine"]:
        raise ValueError("Unexpected machine ID.")
    all_ports = item.get("ports") or {}
    ports = all_ports.get("22/tcp")
    if item["actual_status"] != "running" or not ports:
        return
    udp = all_ports.get("41641/udp") or []
    udp_host_port = int(udp[0]["HostPort"]) if udp else None
    host = str(ipaddress.IPv4Address(item["public_ipaddr"]))
    port = int(ports[0]["HostPort"])
    raw = sp.check_output(["ssh-keyscan", "-T", "6", "-p", str(port), "-t", "ed25519", host],
                          timeout=15, stderr=sp.DEVNULL)
    if not raw.strip():
        return
    path = g.PRIVATE / f"linux-{job['id']}.hosts"
    path.write_bytes(raw)
    fingerprint = sp.check_output(["ssh-keygen", "-lf", str(path)], text=True).split()[1]
    return host, port, path, fingerprint, udp_host_port


def windows_ready():
    raw = g.guest(r"Get-Content 'C:\ProgramData\VastWindows\state.json' -Raw")
    status = json.loads(raw)
    if status.get("error"):
        raise ValueError("Windows setup reported an error. Check setup.log.")
    return status["complete"]


def set_login(job):
    # Never place the password in arguments, the public repo or the browser.
    path = g.PRIVATE / f"login-{job['id']}.json"
    login = read(path) or {"user": "vast", "password": secrets.token_urlsafe(20) + "Aa1!"}
    write(path, login)
    cmd = "$ErrorActionPreference='Stop';Set-LocalUser vast -Password (ConvertTo-SecureString ([Console]::ReadLine()) -AsPlainText -Force)"
    encoded = base64.b64encode(cmd.encode("utf-16le")).decode()
    sp.run(g.ssh() + ["powershell -NoProfile -NonInteractive -EncodedCommand " + encoded],
           input=login["password"] + "\n", text=True, check=True, timeout=40)


def configure(job):
    progress("Waiting for Windows, NVIDIA and Sunshine. This may take 30 minutes.")
    wait_for(windows_ready, 60)
    set_login(job)
    cpu = json.loads(g.guest("Get-CimInstance Win32_ComputerSystem | Select-Object NumberOfProcessors,NumberOfLogicalProcessors,TotalPhysicalMemory | ConvertTo-Json -Compress"))
    pref.update(job["id"], windows=cpu)
    pref.apply()
    progress("Checking the virtual monitor and audio output.")
    g.display()
    g.display(True)
    if job["smb"]:
        progress("Installing the storage shortcut.")
        g.storage()
    ts = r"& 'C:\Program Files\Tailscale\tailscale.exe' "
    status = g.guest("(" + ts + "status --json | ConvertFrom-Json).BackendState")
    if status != "Running":
        output = g.guest("$ErrorActionPreference='Continue';" + ts +
                         'up --unattended --timeout=8s 2>&1 | % { "$_" }')
        link = re.search(r"https://login\.tailscale\.com/a/[A-Za-z0-9_-]+", output)
        if not link:
            raise ValueError("No login link returned. Use console option 2.")
        progress("Approve the VM in your browser.", link=link.group())
    ip = wait_for(lambda: g.guest(ts + "ip -4"), 15)
    g.cfg["tail_ip"] = str(ipaddress.IPv4Address(ip))
    g.save()
    if job["pair"]:
        progress("Pairing the local Moonlight client with Sunshine.")
        g.pair(auto=True)
    tail_route = None
    tail_cli = shutil.which("tailscale")
    if tail_cli:
        result = sp.run([tail_cli, "ping", "--c", "3", "--until-direct=false", ip],
                        capture_output=True, text=True, timeout=30)
        tail_route = result.stdout.strip()[-1000:] or result.stderr.strip()[-1000:]
    pref.update(job["id"], status="ready", finished=pref.now(), tailscale_route=tail_route)
    progress(f"Ready at {ip}. Tailscale route: {tail_route or 'not checked'}. Windows login: private/login-{job['id']}.json. "
             "Use option 5 in gaming.py to stream.", "done")


def deploy(job):
    try:
        progress(f"Waiting for instance {job['id']} and SSH.")
        host, port, path, fingerprint, udp_host_port = wait_for(lambda: find_guest(job), 20)
        pref.update(job["id"], udp_requested=True, udp_host_port=udp_host_port)
        approval.clear()
        progress(f"Verify the Linux SSH key for {host}:{port} before erasing this fresh VM: {fingerprint}",
                 "verify", fingerprint=fingerprint)
        if not approval.wait(1800):
            raise TimeoutError("SSH key confirmation timed out.")
        network_note = (f"Vast mapped UDP 41641 to public port {udp_host_port}." if udp_host_port
                        else "Vast did not report the requested UDP mapping; Tailscale may use DERP.")
        progress(f"{network_note} Preparing Windows and pinning the Windows SSH key.")
        answers = iter([host, str(port), f"ERASE {host}:{port}", "y"])
        g.install(lambda _: next(answers), path)
        configure(job)
    except Exception as exc:
        pref.update(job["id"], status="error", finished=pref.now())
        # Process arguments and guest output may contain private information.
        progress(f"{state['message']} — {type(exc).__name__}. Check instance {job['id']} "
                 "in Vast. Charges continue. Do not book again.", "error")


approval = threading.Event()


def rent(data):
    global active_instance, state
    if data.get("revision") != revision:
        raise ValueError("Search again before booking.")
    selected = catalog.get(int(data["id"]))
    if not selected or data.get("confirmation") != f"RENT {selected['id']}":
        raise ValueError("Confirm the selected rental.")
    current = next((r for r in g.offers(g.cfg) if r["id"] == selected["id"]), None)
    # Live throughput and free capacity fluctuate. Recheck minima and exact charges.
    fixed = ("machine_id", "host_id", "gpu_name", "cpu_name", "geolocation", "dph_base",
             "storage_total_cost", "inet_down_cost", "inet_up_cost", "dph_total")
    if not current:
        raise ValueError(f"Offer {selected['id']} is no longer listed as rentable. Search again.")
    if not check_offer(current):
        raise ValueError(f"Offer {selected['id']} no longer meets the selected requirements. Search again.")
    changed = [key for key in fixed if current.get(key) != selected.get(key)]
    if changed:
        raise ValueError(f"Offer {selected['id']} changed since search ({', '.join(changed)}). Search again.")
    if not all(shutil.which(tool) for tool in ("ssh", "ssh-keyscan", "ssh-keygen", "scp")):
        raise ValueError("Install OpenSSH first.")
    if data["pair"] and not shutil.which(g.cfg["moonlight"]):
        raise ValueError("Set the Moonlight executable path in private/config.json.")
    if data["smb"]:
        if not (shutil.which("powershell") or shutil.which("pwsh")):
            raise ValueError("Install PowerShell for SMB setup.")
        old = read(storage_path)
        share = data["share"].strip()
        user = data["user"].strip()
        password = data["password"]
        if not password and (share, user) == (old.get("Share"), old.get("Username")):
            password = old.get("Password")
        if not re.fullmatch(r"\\\\[^\\]+\\.+", share) or not user or not password:
            raise ValueError("Enter a UNC share, username and password. Changed shares require a password.")
        if data["vhdx"] and not re.fullmatch(r"H:\\.+\.vhdx", data["path"], re.I):
            raise ValueError("Expected H:\\path\\disk.vhdx")
        write(storage_path, dict(Share=share, Username=user, Password=password,
                                 Vhdx=data["path"], MountVhdx=data["vhdx"]))
    # Consume the selection before the network call. Never retry a paid PUT.
    catalog.clear()
    active_instance = None
    state = {"stage": "idle", "message": "", "since": None, "events": []}
    payload = dict(client_id="me", image="vastai/kvm:ubuntu_terminal",
                   runtype="ssh_direct", disk=g.cfg["disk"], label="Windows Gaming",
                   template_hash_id="bd5df81513efccd9b0751c72326acb9b",
                   env={"-p 41641:41641/udp": "1"})
    progress("Submitting the rental request. Do not retry until Vast confirms the result.")
    result = vast("PUT", f"asks/{selected['id']}/", json=payload)
    if not result.get("success") or not result.get("new_contract"):
        detail = result.get("msg") or result.get("error") or result.get("message") or "Vast did not confirm the reservation."
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("error") or "Vast did not confirm the reservation."
        detail = str(detail).replace(g.cfg["vast_api_key"], "[redacted]")[:300]
        raise ValueError(f"Vast declined offer {selected['id']}: {detail}")
    job = dict(id=int(result["new_contract"]), machine=int(selected["machine_id"]),
               smb=data["smb"], pair=data["pair"])
    if g.CONFIG.exists():
        write(g.PRIVATE / f"before-{job['id']}.json", read(g.CONFIG))
    write(job_path, job)
    pref.update(job["id"], started=pref.now(), hardware=selected, disk=g.cfg["disk"],
                status="booked", comment=data.get("comment", "")[:2000],
                timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"])
    active_instance = job["id"]
    progress(f"Booked instance {job['id']}.")
    threading.Thread(target=deploy, args=(job,), daemon=True).start()
    return state


@app.post("/api/<action>")
def api(action):
    global revision
    data = request.get_json()
    if action == "status":
        return state
    with lock:
        try:
            if action == "approve" and state["stage"] == "verify" and data.get("key") == state["fingerprint"]:
                approval.set()
                return {"ok": True}
            if state["stage"] in ("verify", "working"):
                return state
            if action == "comment":
                pref.update(int(data["instance"]), comment=data["comment"][:2000])
                return {"history":pref.records()}
            if action == "preferences":
                if data["timezone"] not in pref.ZONES or data["keyboard"] not in pref.KEYS:
                    raise ValueError("Invalid regional settings.")
                g.cfg.update(timezone=data["timezone"], keyboard=data["keyboard"])
                g.save()
                return {"ok":True}
            if action == "init":
                st = read(storage_path)
                return dict(history=pref.records(), zones=list(pref.ZONES), layouts=list(pref.KEYS),
                            timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"], key=bool(g.cfg["vast_api_key"]), key_preview=(g.cfg["vast_api_key"][:2] + "*" * max(4, len(g.cfg["vast_api_key"])-4) + g.cfg["vast_api_key"][-2:] if len(g.cfg["vast_api_key"]) >= 4 else "****"), fields={k:g.cfg[k] for k in g.FIELDS},
                            share=st.get("Share", ""), user=st.get("Username", ""),
                            path=st.get("Vhdx", ""), saved=bool(st.get("Password")),
                            vhdx=st.get("MountVhdx", True), last=read(job_path).get("id"))
            if action == "search":
                catalog.clear()
                if data.get("key"):
                    g.cfg["vast_api_key"] = data["key"].strip()
                for key in g.FIELDS:
                    value = int(data[key])
                    if not (100 if key == "disk" else 0) <= value <= 1000000:
                        raise ValueError("Invalid filter.")
                    g.cfg[key] = value
                rows = g.offers(g.cfg)
                g.save()
                catalog.update({r["id"]:quote(r) | {"private_comments":offer_comments_for(r)}
                                for r in rows if check_offer(r)})
                revision = secrets.token_hex(12)
                history = pref.records()
                return {"key_preview":(g.cfg["vast_api_key"][:2] + "*" * max(4, len(g.cfg["vast_api_key"])-4) + g.cfg["vast_api_key"][-2:] if len(g.cfg["vast_api_key"]) >= 4 else "****"),
                        "rows":[row | {"matches":pref.matches(row, history)} for row in catalog.values()],
                        "history":history, "revision":revision}
            if action == "rent":
                return rent(data)
            abort(404)
        except requests.RequestException:
            if action == "rent" and state["stage"] == "working" and active_instance is None:
                message = "Vast did not return a rental confirmation. Check the instance list before retrying."
                progress(message, "error")
                return {"error":message}, 504
            return {"error":"Vast API request failed. Check access and try again."}, 400
        except (ValueError, KeyError, OSError) as exc:
            if action == "rent" and state["stage"] == "working" and active_instance is None:
                progress(f"Rental was not confirmed: {exc}", "error")
            return {"error":str(exc)}, 400


if __name__ == "__main__":
    from werkzeug.serving import make_server
    init()
    server = make_server("127.0.0.1", 8765, app, threaded=True)
    url = root + "/#" + token
    print("Private local link:", url, flush=True)
    webbrowser.open(url)
    server.serve_forever()
