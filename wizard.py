"""Local-only Windows gaming wizard. Start with python wizard.py."""
import base64
import configparser
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess as sp
import sys
import threading
import time
from urllib.parse import urlsplit
import webbrowser

from flask import Flask, abort, request, Response
import requests
import gaming as g
import preferences as pref

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 65536
token = secrets.token_urlsafe(32)
lock = threading.Lock()
storage_path = g.PRIVATE / "storage.json"
job_path = g.PRIVATE / "deployment.json"
offer_comments_path = g.PRIVATE / "offer-comments.json"
session_path = g.PRIVATE / "wizard-session.json"
catalog = {}
revision = None
state = {"stage": "idle", "message": "", "since": None, "events": []}
active_instance = None
active_started = None
active_run = 1
root = "http://127.0.0.1:8765"
TAILSCALE_LOGIN_URL = re.compile(r"https://login\.tailscale\.com/a/[A-Za-z0-9_-]+")
WIREGUARD_ALLOWED_KEYS = {
    "interface": {"privatekey", "address", "dns", "mtu"},
    "peer": {"publickey", "presharedkey", "allowedips", "endpoint", "persistentkeepalive"},
}


def ubuntu_network_mode(data=None):
    mode = (data or {}).get("network_mode") or g.cfg.get("ubuntu_network_mode", "tailscale")
    if mode not in ("tailscale", "fritz-wireguard"):
        raise ValueError("Choose Tailscale or FRITZ!Box WireGuard for Ubuntu.")
    return mode


def network_mode_for(os_target, data=None):
    if os_target in ("windows11", "windows-server-2025"):
        return "tailscale"
    if os_target != "ubuntu-26.10":
        raise ValueError("Choose Windows 11, Windows Server 2025, or Ubuntu 26.10 before deployment.")
    mode = ubuntu_network_mode(data)
    if mode == "fritz-wireguard":
        normalized_wireguard_profile()
    return mode


def wireguard_profile_path():
    configured = g.cfg.get("wireguard_profile", "private/fritz-wireguard.conf")
    path = (g.ROOT / configured).resolve()
    private = g.PRIVATE.resolve()
    if not path.is_relative_to(private):
        raise ValueError("The WireGuard profile must be stored inside private/.")
    return path


def normalized_wireguard_profile():
    """Return a validated split-tunnel FRITZ!Box profile and its guest IPv4 address."""
    path = wireguard_profile_path()
    if not path.is_file():
        raise ValueError("WireGuard was selected, but the FRITZ!Box profile is missing from private/.")
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str.lower
    try:
        parser.read_string(path.read_text(encoding="utf-8-sig"))
    except (OSError, configparser.Error) as exc:
        raise ValueError("The saved FRITZ!Box WireGuard profile could not be read.") from exc
    if set(section.lower() for section in parser.sections()) != {"interface", "peer"}:
        raise ValueError("The FRITZ!Box WireGuard profile must contain one Interface and one Peer.")
    interface = {key.lower(): value.strip() for key, value in parser.items("Interface")}
    peer = {key.lower(): value.strip() for key, value in parser.items("Peer")}
    if set(interface) - WIREGUARD_ALLOWED_KEYS["interface"] or set(peer) - WIREGUARD_ALLOWED_KEYS["peer"]:
        raise ValueError("The WireGuard profile has unsupported command hooks or options; review the export before using it.")

    def key_ok(value):
        try:
            return len(base64.b64decode(value, validate=True)) == 32
        except (ValueError, TypeError):
            return False

    private_key = interface.get("privatekey", "")
    public_key = peer.get("publickey", "")
    preshared_key = peer.get("presharedkey", "")
    if not key_ok(private_key) or not key_ok(public_key) or (preshared_key and not key_ok(preshared_key)):
        raise ValueError("The WireGuard profile has a missing or invalid key.")
    addresses = []
    for raw in interface.get("address", "").split(","):
        try:
            candidate = ipaddress.ip_interface(raw.strip())
        except ValueError:
            continue
        if candidate.version == 4 and candidate.ip.is_private:
            addresses.append(candidate)
    if len(addresses) != 1:
        raise ValueError("The WireGuard profile needs exactly one private IPv4 interface address.")
    guest_address = addresses[0].ip

    routes = []
    for raw in peer.get("allowedips", "").split(","):
        try:
            route = ipaddress.ip_network(raw.strip(), strict=False)
        except ValueError:
            continue
        # A FRITZ!Box export often requests a full tunnel. Keep only private IPv4
        # destinations so guest internet and its Vast SSH path remain untouched.
        if route.version == 4 and route.is_private and route.prefixlen > 0:
            routes.append(route)
    if not routes:
        if addresses[0].network.prefixlen == 32:
            raise ValueError("The WireGuard profile has no private LAN route to use for split tunneling.")
        routes = [addresses[0].network]
    endpoint = peer.get("endpoint", "")
    if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]):[1-9][0-9]{0,4}", endpoint):
        raise ValueError("The FRITZ!Box WireGuard endpoint is missing or invalid.")
    endpoint_port = int(endpoint.rsplit(":", 1)[1])
    if endpoint_port > 65535:
        raise ValueError("The FRITZ!Box WireGuard endpoint port is invalid.")
    keepalive = peer.get("persistentkeepalive", "25")
    if not keepalive.isdecimal() or int(keepalive) > 3600:
        raise ValueError("The WireGuard keepalive value is invalid.")

    lines = ["[Interface]", f"PrivateKey = {private_key}", f"Address = {guest_address}/32", "", "[Peer]",
             f"PublicKey = {public_key}"]
    if preshared_key:
        lines.append(f"PresharedKey = {preshared_key}")
    lines.extend((f"AllowedIPs = {','.join(sorted({str(route) for route in routes}))}",
                  f"Endpoint = {endpoint}", f"PersistentKeepalive = {keepalive}", ""))
    return "\n".join(lines), str(guest_address), tuple(sorted({str(route) for route in routes}))

LINUX_TIMEZONES = {
    "Berlin": "Europe/Berlin", "London": "Europe/London", "Paris": "Europe/Paris",
    "Warsaw": "Europe/Warsaw", "Helsinki": "Europe/Helsinki", "UTC": "Etc/UTC",
    "New York": "America/New_York", "Chicago": "America/Chicago",
    "Denver": "America/Denver", "Los Angeles": "America/Los_Angeles",
    "Tokyo": "Asia/Tokyo", "Singapore": "Asia/Singapore", "Sydney": "Australia/Sydney",
}
LINUX_KEYBOARDS = {
    "German (Germany)": "de", "German (Switzerland)": "ch", "English (US)": "us",
    "English (UK)": "gb", "French (France)": "fr", "Spanish (Spain)": "es",
    "Italian": "it", "Polish": "pl", "Swedish": "se",
}


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def write(path, data):
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf8")
    tmp.replace(path)


def init():
    global active_instance, active_started, active_run, state
    os.umask(0o077)
    g.PRIVATE.mkdir(mode=0o700, exist_ok=True)
    g.cfg = read(g.ROOT / "config.example.json") | read(g.CONFIG)
    job = read(job_path)
    instance = job.get("id")
    if instance:
        record = next((entry for entry in pref.records() if entry.get("instance") == instance), None)
        if record and job.get("host_id") is None:
            job["host_id"] = (record.get("hardware") or {}).get("host_id")
        if record and job.get("windows_reboot_requested_at"):
            active_instance = int(instance)
            active_started = record.get("run_started") or record.get("started") or pref.now()
            active_run = int(record.get("run_number", 1))
            state = {"stage": "working", "message": "Resuming Windows reboot checks.", "since": pref.now(),
                     "events": record.get("events", []), "instance": instance}
            threading.Thread(target=monitor_windows_reboot, args=(job,), daemon=True).start()
        elif record and record.get("status") == "booked" and job.get("cpu_review") and not job.get("windows_ssh"):
            active_instance = int(instance)
            active_started = record.get("run_started") or record["started"]
            active_run = int(record.get("run_number", 1))
            state = {"stage": "working", "message": "Resuming CPU review.", "events": record.get("events", []),
                     "instance": instance}
            threading.Thread(target=deploy, args=(job,), daemon=True).start()
        elif record and record.get("status") == "error":
            events = record.get("events", [])
            last = events[-1] if events else {}
            state = {"stage": "error", "message": last.get("message", f"Deployment {instance} failed."),
                     "since": last.get("time"), "events": events, "instance": instance,
                     "windows_reboot": bool(job.get("windows_reboot_available"))}
        elif record and record.get("status") == "ready" and job.get("windows_configured"):
            events = record.get("events", [])
            last = events[-1] if events else {}
            state = {"stage": "done", "message": last.get("message", "Windows is ready."),
                     "since": last.get("time"), "events": events, "instance": instance, "windows_reboot": True}
        elif record and record.get("status") == "booked" and job.get("windows_ssh"):
            active_instance = int(instance)
            active_started = record.get("run_started") or record.get("started") or pref.now()
            active_run = int(record.get("run_number", 1))
            state = {"stage": "working", "message": "Resuming Windows guest checks.", "since": pref.now(),
                     "events": record.get("events", []), "instance": instance}
            threading.Thread(target=finish_windows_install, args=(job,), daemon=True).start()
        elif record and record.get("status") == "destroyed":
            events = record.get("events", [])
            last = events[-1] if events else {}
            state = {"stage": "destroyed", "message": last.get("message", f"Instance {instance} was destroyed."),
                     "since": last.get("time"), "events": events, "instance": instance}
        elif (record and job.get("os_target") == "ubuntu-26.10" and record.get("ubuntu_setup") and
              record.get("status") in ("awaiting_tailscale", "ready")):
            active_instance = int(instance)
            active_started = record.get("run_started") or record["started"]
            active_run = int(record.get("run_number", 1))
            events = record.get("events", [])
            last = events[-1] if events else {}
            state = {"stage": "done", "message": last.get("message", "The Ubuntu desktop is ready."),
                     "since": last.get("time"), "events": events, "instance": instance,
                     "link": last.get("link"),
                     "ubuntu_network_mode": record.get("network_mode", job.get("network_mode", "tailscale")),
                     "ubuntu_tailscale": record.get("network_mode", job.get("network_mode", "tailscale")) == "tailscale",
                     "ubuntu_setup": record.get("ubuntu_setup")}
        elif record and record.get("status") == "booked" and job.get("existing"):
            if job.get("vcpus") is None:
                job["vcpus"] = (record.get("hardware") or {}).get("cpu_cores_effective")
            events = record.get("events", [])
            last = events[-1] if events else {}
            waiting_for_ssh = (last.get("stage") == "working" and
                               str(last.get("message", "")).startswith("Waiting for instance "))
            waiting_for_approval = last.get("stage") == "verify"
            if waiting_for_ssh or waiting_for_approval:
                # Both resume points are safe: the installer has not been staged or rebooted.
                # Re-run the Linux preflight and SSH key capture after a restart.
                active_instance = int(instance)
                active_started = record.get("run_started") or record.get("started")
                active_run = int(record.get("run_number", 1))
                state = {"stage": "working", "message": "Resuming Linux preflight and SSH setup.", "since": pref.now(),
                         "events": events, "instance": int(instance)}
                threading.Thread(target=deploy, args=(job,), daemon=True).start()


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


@app.get("/_wizard/health")
def health():
    return {"ok": True}


def existing_wizard_link():
    """Return the active server's private link, or fail safely if its port is occupied."""
    client = requests.Session()
    client.trust_env = False
    try:
        response = client.get(root + "/_wizard/health", timeout=1)
    except requests.ConnectionError:
        return None
    except requests.RequestException as exc:
        raise RuntimeError("Could not check the existing Wizard on port 8765; close it before starting another.") from exc
    finally:
        client.close()
    if response.status_code != 200:
        raise RuntimeError(
            "Port 8765 is already in use by an older Wizard or another app. "
            "Close that process before starting the Wizard again."
        )
    link = read(session_path).get("url", "")
    if not link.startswith(root + "/#"):
        raise RuntimeError(
            "A Wizard is already listening on port 8765, but its private link is unavailable. "
            "Close that Wizard process and start it again."
        )
    return link


def vast(method, url, **kwargs):
    return vast_request(method, "v0", url, **kwargs)


def vast_request(method, version, url, **kwargs):
    r = requests.request(method, f"https://console.vast.ai/api/{version}/" + url,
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


def list_instances():
    rows = []
    after = None
    while True:
        params = {"after_token": after} if after else {}
        page = vast_request("GET", "v1", "instances/", params=params)
        rows.extend(page.get("instances", []))
        after = page.get("next_token")
        if not after:
            return rows
        if len(rows) > 5000:
            raise ValueError("Vast returned too many instance pages; refresh and try again.")


def direct_ssh_endpoint(item):
    """Return a validated public IP and mapped port for guest TCP 22."""
    try:
        ip = ipaddress.ip_address(item["public_ipaddr"])
    except (KeyError, TypeError, ValueError):
        return None
    if getattr(ip, "scope_id", None):
        return None
    for mapping in (item.get("ports") or {}).get("22/tcp") or []:
        try:
            port = int(mapping["HostPort"])
        except (KeyError, TypeError, ValueError):
            continue
        if 1 <= port <= 65535:
            return str(ip), port
    return None


def instance_summary(item, record=None):
    keys = ("id", "actual_status", "machine_id", "host_id", "gpu_name", "gpu_ram", "cpu_name",
            "cpu_cores", "cpu_cores_effective", "cpu_ram", "disk_space", "dph_base",
            "storage_cost", "storage_total_cost", "inet_down_cost", "inet_up_cost", "dph_total",
            "inet_down", "inet_up", "public_ipaddr", "ports", "label", "image_uuid", "geolocation")
    summary = {key: item.get(key) for key in keys}
    endpoint = direct_ssh_endpoint(item)
    if item.get("actual_status") == "running" and endpoint:
        host, port = endpoint
        record = record or {}
        windows = record.get("windows") and record.get("os_target") != "ubuntu-26.10"
        user = "vast" if windows else "root"
        summary["ssh_command"] = f"ssh -p {port} {user}@{host}"
    return summary


def ssh_tool(name):
    """Use the SSH executable family selected by the shared gaming helper."""
    return g.ssh_tool(name)


def registered_guest_ssh_key():
    """Find a local SSH public key already registered in Vast for the KVM guest."""
    registered = vast("GET", "ssh/")
    if isinstance(registered, dict):
        registered = (registered.get("ssh_keys") or registered.get("keys") or
                      registered.get("results") or [])
    registered_keys = {}
    for row in registered if isinstance(registered, list) else []:
        key = str(row.get("public_key") or "").strip()
        parts = key.split()
        if len(parts) >= 2:
            registered_keys[" ".join(parts[:2])] = key

    candidates = []
    ssh_dir = Path.home() / ".ssh"
    for path in sorted(ssh_dir.glob("*.pub")):
        if not path.with_suffix("").is_file():
            continue
        try:
            candidates.append(path.read_text(encoding="utf-8-sig").strip())
        except OSError:
            continue
    ssh_add = shutil.which("ssh-add")
    if ssh_add:
        try:
            agent = sp.run([ssh_add, "-L"], capture_output=True, text=True,
                           timeout=5, check=False)
            if agent.returncode == 0:
                candidates = [line.strip() for line in agent.stdout.splitlines()] + candidates
        except (OSError, sp.SubprocessError):
            pass

    for candidate in candidates:
        parts = candidate.split()
        normalized = " ".join(parts[:2]) if len(parts) >= 2 else ""
        if normalized in registered_keys:
            return registered_keys[normalized]
    raise ValueError(
        "No local SSH public key matches a key registered in Vast. Add the public key "
        "used by this computer to Vast before renting; no rental request was sent."
    )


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
    event = {"time": timestamp, "stage": stage, "message": message}
    if TAILSCALE_LOGIN_URL.fullmatch(extra.get("link") or ""):
        event["link"] = extra["link"]
    events = [*state.get("events", []), event]
    state = dict(stage=stage, message=message, since=timestamp, events=events,
                 instance=active_instance, **extra)
    if active_instance is not None:
        pref.update(active_instance, events=events)
        append_deployment_log(active_instance, active_started, event, active_run)


def deployment_log_path(instance, run=1):
    suffix = "" if int(run) == 1 else f"-run-{int(run)}"
    return g.PRIVATE / "logs" / f"deployment-{int(instance)}{suffix}.log"


def append_deployment_log(instance, started, event, run=1):
    path = deployment_log_path(instance, run)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    elapsed_seconds = max(0, int((datetime.fromisoformat(event["time"]) -
                                  datetime.fromisoformat(started)).total_seconds()))
    hours, remainder = divmod(elapsed_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    elapsed = f"+{hours:02}:{minutes:02}:{seconds:02}"
    message = str(event["message"]).replace("\r", " ").replace("\n", " | ")
    if TAILSCALE_LOGIN_URL.fullmatch(event.get("link") or ""):
        message += " | Tailscale sign-in: " + event["link"]
    timestamp = ("≈ " if event.get("approximate") else "") + event["time"]
    with path.open("a", encoding="utf-8", newline="\n") as log:
        log.write(f"{timestamp} | {elapsed} | {event['stage'].upper()} | {message}\n")


def start_deployment_log(instance, started, hardware, run=1):
    path = deployment_log_path(instance, run)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as log:
        log.write(f"Gaming OS on Vast deployment {instance} · run {run}\n")
        log.write(f"Started (UTC): {started}\n")
        source = hardware.get("id") or f"existing instance {instance}"
        log.write(f"Offer/source: {source} · Machine: {hardware.get('machine_id')} · Host: {hardware.get('host_id')}\n\n")


def begin_existing_run(instance, hardware, data):
    global active_instance, active_started, active_run, state
    previous = next((entry for entry in pref.records() if entry.get("instance") == instance), {})
    runs = list(previous.get("runs", []))
    if previous.get("events") or previous.get("status") in ("error", "ready", "destroyed"):
        runs.append({"run": previous.get("run_number", 1),
                     "started": previous.get("run_started") or previous.get("started"),
                     "finished": previous.get("finished"), "status": previous.get("status"),
                     "events": previous.get("events", [])})
    active_run = max([int(run.get("run", 0)) for run in runs] + [0]) + 1
    active_instance = instance
    active_started = pref.now()
    pref.update(instance, runs=runs, run_number=active_run, run_started=active_started,
                events=[], finished=None, status="booked", hardware=hardware,
                disk=hardware.get("disk_space"), comment=data.get("comment", "")[:2000],
                timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"],
                os_target=data.get("os_target", g.cfg.get("deployment_os", "windows11")),
                network_mode=network_mode_for(data.get("os_target", g.cfg.get("deployment_os", "windows11")), data))
    state = {"stage": "idle", "message": "", "since": None, "events": [], "instance": instance}
    start_deployment_log(instance, active_started, hardware, active_run)
    progress(f"Starting Windows deployment run {active_run} on existing instance {instance}.")


def offer_comments_for(row):
    data = read(offer_comments_path)
    comments = data.get("comments", [])
    changed = False
    for comment in comments:
        # Older user notes predate explicit source tags. Normalize them so
        # they can be edited safely without matching system-generated notes.
        if not comment.get("source") and comment.get("offer_id") is not None:
            comment["source"] = "user-offer"
            changed = True
        if row.get("id") is not None and str(comment.get("offer_id")) == str(row["id"]):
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
            (row.get("id") is not None and str(comment.get("offer_id")) == str(row["id"])) or
            same(comment, "machine_id") or same(comment, "host_id")]


def rental_comment_scope(item, record):
    return {"id": (record.get("hardware") or {}).get("offer_id") or item.get("offer_id"),
            "machine_id": item.get("machine_id"), "host_id": item.get("host_id")}


def save_offer_comment(row, text):
    data = read(offer_comments_path)
    comments = data.setdefault("comments", [])
    offer_id = str(row["id"])
    matching = [comment for comment in comments
                if str(comment.get("offer_id")) == offer_id and
                comment.get("source") == "user-offer"]
    if not text:
        data["comments"] = [comment for comment in comments if comment not in matching]
        write(offer_comments_path, data)
        return None
    entry = matching[0] if matching else {}
    now = pref.now()
    entry.update(offer_id=row["id"], machine_id=row.get("machine_id"),
                 host_id=row.get("host_id"), source="user-offer", comment=text,
                 updated_at=now)
    if not matching:
        entry["created_at"] = now
        comments.append(entry)
    write(offer_comments_path, data)
    return entry


def save_previous_offer_comment(row, reference, text, *, delete=False):
    """Edit one displayed machine/host comment without replacing its source data."""
    if not isinstance(reference, dict) or not reference.get("source"):
        raise ValueError("The previous comment reference is missing its source.")
    if not isinstance(text, str) or len(text) > 10000:
        raise ValueError("Previous comments must be text with at most 10,000 characters.")
    identity_fields = ("offer_id", "machine_id", "host_id", "instance_id", "run", "observed_at", "updated_at")
    reference_fields = {key: reference[key] for key in identity_fields if reference.get(key) is not None}
    if not reference_fields:
        raise ValueError("The previous comment has no stable offer, machine, host or instance ID.")
    data = read(offer_comments_path)
    comments = data.get("comments", [])
    matching = [comment for comment in comments
                if comment.get("source") == reference["source"] and
                all(str(comment.get(key)) == str(value)
                    for key, value in reference_fields.items())]
    if len(matching) != 1:
        raise ValueError("That previous comment is missing or ambiguous. Search offers again.")
    entry = matching[0]
    belongs_to_offer = (
        (row.get("id") is not None and str(entry.get("offer_id")) == str(row["id"])) or
        (entry.get("machine_id") is not None and
         str(entry["machine_id"]) == str(row.get("machine_id"))) or
        (entry.get("host_id") is not None and
         str(entry["host_id"]) == str(row.get("host_id")))
    )
    if not belongs_to_offer:
        raise ValueError("That comment does not belong to this offer, machine or host.")
    now = pref.now()
    if delete:
        comments.remove(entry)
    elif entry.get("source") == "user-offer":
        if text.strip():
            entry["comment"] = text.strip()
            entry["updated_at"] = now
        else:
            data["comments"] = [comment for comment in comments if comment is not entry]
    elif text.strip():
        entry["manual_comment"] = text.strip()
        entry["updated_at"] = now
    else:
        entry.pop("manual_comment", None)
        entry["updated_at"] = now
    write(offer_comments_path, data)
    return offer_comments_for(row)


def record_host_preflight(host_id, instance_id, run, topology=None, network=None, environment=None):
    """Keep one evolving Linux preflight note per host, instance and deployment run."""
    if host_id is None:
        return
    data = read(offer_comments_path)
    comments = data.setdefault("comments", [])
    entry = next((comment for comment in comments
                  if comment.get("source") == "linux-preflight" and
                  str(comment.get("instance_id")) == str(instance_id) and
                  int(comment.get("run", 1)) == int(run)), None)
    if environment is None and entry:
        environment = entry.get("runtime_preflight")
    sections = []
    if environment:
        sections.append(
            "Linux runtime: "
            f"VM={environment.get('vm', 'unknown')}; "
            f"container={environment.get('container', 'unknown')}; "
            f"PID 1={environment.get('pid1', 'unknown')}; "
            f"systemd={environment.get('systemd_state', 'unknown')}"
            f" ({'compatible' if environment.get('compatible') else 'incompatible'})."
        )
    if topology:
        cpu_count = topology.get("cpu_count", "unknown")
        layout = (f"{topology.get('sockets', '?')} sockets × "
                  f"{topology.get('cores_per_socket', '?')} cores × "
                  f"{topology.get('threads_per_core', '?')} threads")
        advertised = topology.get("vast_advertised_vcpus")
        sections.append(
            f"Linux CPU preflight: {cpu_count} logical CPUs ({layout}); Vast advertised "
            f"{advertised if advertised is not None else 'unknown'} vCPUs."
        )
    if network is None:
        sections.append("Tailscale UDP preflight was not reached.")
    else:
        mapped = (f"mapped to external UDP {network['vast_udp_host_port']}"
                  if network.get("vast_udp_host_port") else "not mapped by Vast")
        sections.append(
            f"Tailscale netcheck UDP outbound={network.get('udp_outbound')}; "
            f"Vast UDP 41641 {mapped}; {network.get('assessment', 'assessment unavailable')}."
        )
    text = " ".join(sections)
    now = pref.now()
    if entry is None:
        entry = {"host_id": host_id, "instance_id": int(instance_id), "run": int(run),
                 "source": "linux-preflight", "observed_at": now}
        comments.append(entry)
    entry.update(host_id=host_id, preflight_comment=text, updated_at=now)
    if environment is not None:
        entry["runtime_preflight"] = environment
    route = entry.get("tailscale_route_result")
    entry["comment"] = text + (f" Final Windows Tailscale path: {route}." if route else "")
    write(offer_comments_path, data)


def record_host_route(host_id, instance_id, run, route_output):
    """Append the observed Windows peer route to the matching host preflight note."""
    if host_id is None:
        return
    output = str(route_output or "")
    lowered = output.lower()
    if "derp" in lowered:
        summary = "relayed via DERP"
    elif " via " in lowered:
        summary = "direct path observed"
    elif output:
        summary = "route output inconclusive"
    else:
        summary = "not checked"
    data = read(offer_comments_path)
    comments = data.setdefault("comments", [])
    entry = next((comment for comment in comments
                  if comment.get("source") == "linux-preflight" and
                  str(comment.get("instance_id")) == str(instance_id) and
                  int(comment.get("run", 1)) == int(run)), None)
    now = pref.now()
    if entry is None:
        entry = {"host_id": host_id, "instance_id": int(instance_id), "run": int(run),
                 "source": "linux-preflight", "observed_at": now, "preflight_comment": ""}
        comments.append(entry)
    entry.update(host_id=host_id, tailscale_route_result=summary, updated_at=now)
    entry["comment"] = (entry.get("preflight_comment", "") +
                        f" Final Windows Tailscale path: {summary}.").strip()
    write(offer_comments_path, data)


def save_host_observation(recorder, *args):
    try:
        recorder(*args)
    except Exception as exc:
        progress(f"Warning: host-level observation could not be saved ({type(exc).__name__}).")


def record_cpu_topology_unsuitable(job, topology):
    """Record an unsuitable one-core-per-socket layout against its offer, machine and host."""
    data = read(offer_comments_path)
    comments = data.setdefault("comments", [])
    machine_id = job.get("machine")
    host_id = job.get("host_id")
    instance_id = int(job["id"])
    entry = next((comment for comment in comments
                  if comment.get("source") == "cpu-topology-unsuitable" and
                  str(comment.get("machine_id")) == str(machine_id) and
                  str(comment.get("host_id")) == str(host_id)), None)
    now = pref.now()
    count = topology.get("cpu_count", "unknown")
    sockets = topology.get("sockets", "unknown")
    cores = topology.get("cores_per_socket", "unknown")
    threads = topology.get("threads_per_core", "unknown")
    advertised = topology.get("vast_advertised_vcpus", "unknown")
    text = (
        f"UNSUITABLE for Windows gaming: Linux exposed {count} logical CPUs as "
        f"{sockets} sockets × {cores} cores/socket × {threads} threads/core; "
        f"Vast advertised {advertised} vCPUs. Machine {machine_id}, Host {host_id}, "
        f"instance {instance_id}. The Wizard automatically destroys guests with "
        "4 or more sockets and 1 core per socket before changing the disk."
    )
    if entry is None:
        entry = {"machine_id": machine_id, "host_id": host_id,
                 "source": "cpu-topology-unsuitable", "created_at": now,
                 "instance_ids": []}
        comments.append(entry)
    instances = list(entry.get("instance_ids") or [])
    if instance_id not in instances:
        instances.append(instance_id)
    entry.update(offer_id=job.get("offer_id") or entry.get("offer_id"),
                 machine_id=machine_id, host_id=host_id,
                 instance_id=instance_id, instance_ids=instances,
                 sockets=sockets, cores_per_socket=cores, threads_per_core=threads,
                 logical_cpus=count, advertised_vcpus=advertised,
                 unsuitable=True, observed_at=now, updated_at=now, comment=text)
    write(offer_comments_path, data)


def host_search_counts(rows):
    """Count matching offers and the user's own current rentals per host."""
    offer_counts = {}
    for row in rows:
        host_id = row.get("host_id")
        if host_id is not None:
            key = str(host_id)
            offer_counts[key] = offer_counts.get(key, 0) + 1
    rental_counts = {}
    rentals_available = True
    try:
        for item in list_instances():
            host_id = item.get("host_id")
            if host_id is not None:
                key = str(host_id)
                rental_counts[key] = rental_counts.get(key, 0) + 1
    except (requests.RequestException, ValueError):
        rentals_available = False
    return offer_counts, rental_counts, rentals_available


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


def find_guest(job, *, previous_boot_key=None, report=None, verify=None):
    item = vast("GET", f"instances/{job['id']}/")["instances"]
    if int(item["machine_id"]) != job["machine"]:
        raise ValueError("Unexpected machine ID.")
    all_ports = item.get("ports") or {}
    ports = all_ports.get("22/tcp")
    if item["actual_status"] != "running" or not ports:
        # A newly rented contract can occasionally be returned stopped despite
        # requesting a running initial state. Start it once, then keep polling.
        if (previous_boot_key is None and not job.get("existing") and
                item.get("intended_status") == "stopped" and
                not job.get("start_requested")):
            result = vast("PUT", f"instances/{job['id']}/", json={"state": "running"})
            if not result.get("success"):
                raise RuntimeError(f"Vast could not start newly rented instance {job['id']}.")
            job["start_requested"] = True
            write(job_path, job)
            progress("Vast returned the new rental stopped; requested its start and am waiting for SSH.")
        if report:
            report(f"Vast state: {item['actual_status']}; "
                   f"SSH port mapping: {'available' if ports else 'unavailable'}.")
        return
    udp = all_ports.get("41641/udp") or []
    udp_host_port = int(udp[0]["HostPort"]) if udp else None
    host = str(ipaddress.IPv4Address(item["public_ipaddr"]))
    port = int(ports[0]["HostPort"])
    phase = str(job.get("ssh_pin_phase") or "linux")
    path = (g.PRIVATE / f"linux-{job['id']}.hosts" if phase == "linux" else
            g.PRIVATE / f"{phase}-{job['id']}.hosts")
    if report:
        report(f"Vast is running with SSH port {port}; waiting for an SSH host key.")
    fingerprint = capture_host_key(host, port, path, previous_boot_key=previous_boot_key,
                                   report=report, verify=verify)
    if not fingerprint:
        return
    return host, port, path, fingerprint, udp_host_port


def auto_destroy_unsuitable_cpu_instance(job, topology, reason=None):
    """Permanently remove a guest with an unusable many-socket CPU presentation."""
    global active_instance, state
    instance = int(job["id"])
    current = next((item for item in list_instances()
                    if int(item.get("id", -1)) == instance), None)
    if not current:
        raise RuntimeError(
            f"Unsafe CPU topology was recorded, but Vast no longer lists instance {instance}; "
            "check its status and billing."
        )
    if int(current.get("machine_id") or -1) != int(job["machine"]):
        raise RuntimeError("The instance machine ID changed; no automatic deletion was sent.")
    if (job.get("host_id") is not None and current.get("host_id") is not None and
            int(current["host_id"]) != int(job["host_id"])):
        raise RuntimeError("The instance host ID changed; no automatic deletion was sent.")

    if reason:
        progress(f"Deleting instance {instance}. {reason}")
    else:
        progress(f"Unsafe CPU layout ({topology['sockets']} sockets × "
                 f"{topology['cores_per_socket']} core per socket); automatically deleting instance {instance}.")
    result = vast("DELETE", f"instances/{instance}/")
    if not result.get("success"):
        raise RuntimeError(
            f"Vast did not confirm automatic deletion of instance {instance}; "
            "check the instance immediately because charges may continue."
        )

    finished = pref.now()
    event = {"time": finished, "stage": "destroyed",
             "message": (f"Instance {instance} was deleted. {reason}" if reason else
                         f"Instance {instance} was automatically deleted because its CPU layout was unsuitable.")}
    record = next((entry for entry in pref.records()
                   if int(entry.get("instance", -1)) == instance), None)
    events = [*((record or {}).get("events", [])), event]
    if record:
        pref.update(instance, status="destroyed", finished=finished, events=events,
                    cpu_topology_unsuitable=reason is None)
        append_deployment_log(instance, record.get("run_started") or record.get("started") or finished,
                              event, record.get("run_number", 1))
    state = {"stage": "destroyed", "message": event["message"], "since": finished,
             "events": events, "instance": instance}
    active_instance = None


def capture_host_key(host, port, path, *, previous_boot_key=None, report=None, verify=None):
    """Trust and pin the first guest SSH key; reject changes to an existing pin."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    temporary.unlink(missing_ok=True)
    previous_fingerprint = None
    if path.exists():
        previous = sp.run([ssh_tool("ssh-keygen"), "-lf", str(path)],
                          capture_output=True, text=True, timeout=10)
        if previous.returncode:
            raise ValueError("The saved Linux SSH host-key file could not be parsed.")
        lines = previous.stdout.splitlines()
        if not lines or len(lines[0].split()) < 2:
            raise ValueError("The saved Linux SSH host-key fingerprint is missing.")
        previous_fingerprint = lines[0].split()[1]
    try:
        scan = sp.run([ssh_tool("ssh-keyscan"), "-T", "6", "-p", str(port), "-t", "ed25519", host],
                      capture_output=True, timeout=8)
        raw = scan.stdout
    except sp.TimeoutExpired:
        # Some Windows builds never return from an incompatible KEX negotiation.
        raw = b""
    if raw.strip():
        temporary.write_bytes(raw)
    else:
        # ssh-keyscan in some Windows OpenSSH builds aborts when the host offers
        # sntrup761x25519. A normal SSH handshake can still negotiate curve25519.
        # Disable all authentication; this only records the host key and cannot log in.
        result = sp.run([
            ssh_tool("ssh"), "-oBatchMode=yes", "-oConnectTimeout=6",
            "-oUserKnownHostsFile=" + temporary.as_posix(),
            "-oGlobalKnownHostsFile=" + os.devnull, "-oHostKeyAlgorithms=ssh-ed25519",
            "-oStrictHostKeyChecking=accept-new", "-oPreferredAuthentications=none",
            "-oPubkeyAuthentication=no", "-oPasswordAuthentication=no",
            "-oKbdInteractiveAuthentication=no", "-oKexAlgorithms=curve25519-sha256",
            "-p", str(port), "root@" + host, "exit"
        ], capture_output=True, text=True, timeout=12)
        diagnostic = (result.stderr or "")
        if "REMOTE HOST IDENTIFICATION HAS CHANGED" in diagnostic:
            raise ValueError("The SSH host key changed unexpectedly; automatic pinning was refused.")
        if not temporary.exists() or not temporary.stat().st_size:
            if "no matching key exchange method" in diagnostic.lower():
                raise ValueError("No compatible SSH key-exchange method was negotiated.")
            if report:
                report(f"SSH port {port}: {ssh_probe_status(diagnostic)}")
            return
    keys = sp.run([ssh_tool("ssh-keygen"), "-lf", str(temporary)], capture_output=True, text=True, timeout=10)
    if keys.returncode:
        raise ValueError("The SSH host key could not be parsed.")
    fingerprints = keys.stdout.splitlines()
    if not fingerprints or len(fingerprints[0].split()) < 2:
        raise ValueError("Could not read the SSH host-key fingerprint.")
    fingerprint = fingerprints[0].split()[1]
    if previous_fingerprint and fingerprint != previous_fingerprint:
        temporary.unlink(missing_ok=True)
        raise ValueError("The Linux SSH host key changed from its saved pin; refusing the connection.")
    if previous_boot_key and fingerprint == previous_boot_key:
        temporary.unlink(missing_ok=True)
        if report:
            report(f"SSH port {port} still offers the previous boot's host key.")
        return
    if verify:
        verified = False
        try:
            verified = verify(host, port, temporary)
        finally:
            if not verified:
                temporary.unlink(missing_ok=True)
        if not verified:
            return
    temporary.replace(path)
    return fingerprint


def linux_command(host, port, known_hosts, script, timeout=60, check=True, shell="bash -s"):
    remote = [ssh_tool("ssh"), "-oBatchMode=yes", "-oConnectTimeout=12",
              "-oStrictHostKeyChecking=yes", "-oUserKnownHostsFile=" + known_hosts.as_posix(),
              "-oGlobalKnownHostsFile=" + os.devnull,
              "-p", str(port), "root@" + host, shell]
    # Sending text through a Windows text-mode pipe translates LF to CRLF.
    # bash then passes the trailing CR as part of the last command argument.
    result = sp.run(remote, input=script.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8"),
                    capture_output=True, timeout=timeout, check=False)
    completed = sp.CompletedProcess(
        result.args, result.returncode,
        result.stdout.decode("utf-8", errors="replace"),
        result.stderr.decode("utf-8", errors="replace"))
    if check and completed.returncode:
        raise sp.CalledProcessError(completed.returncode, remote,
                                    output=completed.stdout, stderr=completed.stderr)
    return completed


def linux_cpu_topology(host, port, known_hosts):
    result = linux_command(host, port, known_hosts, "LC_ALL=C lscpu --json\n", timeout=30)
    report = json.loads(result.stdout)
    fields = {str(item.get("field", "")).rstrip(":").strip().lower(): item.get("data")
              for item in report.get("lscpu", [])}

    def number(field):
        match = re.search(r"\d+", str(fields.get(field, "")))
        return int(match.group()) if match else None

    topology = {
        "cpu_count": number("cpu(s)"),
        "online_cpus": fields.get("on-line cpu(s) list"),
        "threads_per_core": number("thread(s) per core"),
        "cores_per_socket": number("core(s) per socket"),
        "sockets": number("socket(s)"),
        "numa_nodes": number("numa node(s)"),
        "model": fields.get("model name"),
    }
    if topology["cpu_count"] is None:
        raise ValueError("Linux lscpu did not report a logical CPU count.")
    for field in ("threads_per_core", "cores_per_socket", "sockets"):
        if topology[field] is None:
            raise ValueError("Linux lscpu did not report a complete socket/core/thread topology.")
    topology["topology_cpu_count"] = (topology["threads_per_core"] *
                                      topology["cores_per_socket"] * topology["sockets"])
    return topology


def linux_environment_preflight(host, port, known_hosts):
    """Identify a full Vast KVM guest before any packages or disk tooling run."""
    result = linux_command(host, port, known_hosts, g.LINUX_RUNTIME_PROBE,
                           timeout=30, check=False)
    values = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            if key in {"vm", "container", "pid1", "systemd_state"}:
                values[key] = value.strip()
    environment = {
        "vm": values.get("vm", "unknown"),
        "container": values.get("container", "unknown"),
        "pid1": values.get("pid1", "unknown"),
        "systemd_state": values.get("systemd_state", "unknown"),
        "details": (result.stdout + "\n" + result.stderr).strip()[-1600:],
    }
    environment["compatible"] = (
        result.returncode == 0 and
        environment["vm"] in ("kvm", "qemu") and
        environment["container"] == "none" and
        environment["pid1"] == "systemd" and
        environment["systemd_state"] in ("running", "degraded")
    )
    if result.returncode:
        environment["command_error"] = f"SSH probe exited with status {result.returncode}"
    return environment


def tailscale_linux_preflight(host, port, known_hosts, udp_host_port):
    # Tailscale's official installer is used only if the disposable Linux guest lacks its CLI.
    # The guest is not authenticated or added to the tailnet; netcheck only probes UDP/STUN.
    script = r"""set -euo pipefail
if ! command -v tailscale >/dev/null 2>&1; then
  if ! command -v curl >/dev/null 2>&1; then
    echo "TAILSCALE_PREFLIGHT_UNAVAILABLE: curl is missing"
    exit 0
  fi
  curl -fsSL https://tailscale.com/install.sh | sh
fi
systemctl enable --now tailscaled >/dev/null 2>&1 || systemctl start tailscaled
timeout 45s tailscale netcheck
"""
    try:
        result = linux_command(host, port, known_hosts, script, timeout=240, check=False)
        output = (result.stdout + "\n" + result.stderr).strip()
        match = re.search(r"(?im)^\s*\*?\s*UDP:\s*(true|false)\b", output)
        udp_outbound = match.group(1).lower() == "true" if match else None
        if udp_host_port and udp_outbound is True:
            assessment = "favorable preflight; direct is plausible but not proven"
        elif udp_outbound is False:
            assessment = "outbound UDP unavailable; expect a relay"
        elif not udp_host_port:
            assessment = "no Vast UDP 41641 mapping; direct NAT traversal may still work, but relay risk is higher"
        else:
            assessment = "inconclusive; final route check is needed after Tailscale sign-in"
        if result.returncode and udp_outbound is None:
            output = (output or f"netcheck exited with status {result.returncode}")[-1200:]
        return {"udp_outbound": udp_outbound, "vast_udp_mapped": bool(udp_host_port),
                "vast_udp_host_port": udp_host_port, "assessment": assessment,
                "details": output[-1200:]}
    except Exception as exc:
        return {"udp_outbound": None, "vast_udp_mapped": bool(udp_host_port),
                "vast_udp_host_port": udp_host_port,
                "assessment": "inconclusive; final route check is needed after Tailscale sign-in",
                "details": f"{type(exc).__name__}: {str(exc)[:500]}"}


WINDOWS_BOOT_PROBE = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$statePath = 'C:\ProgramData\VastWindows\state.json'
$setup = if (Test-Path $statePath) { Get-Content $statePath -Raw | ConvertFrom-Json }
$policy = Get-ItemPropertyValue 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' `
    -Name DisableCAD -ErrorAction SilentlyContinue
$services = @{}
foreach ($name in 'sshd','Tailscale','SunshineService') {
    $service = Get-Service -Name $name -ErrorAction SilentlyContinue
    $services[$name] = if ($service) { $service.Status.ToString() } else { 'Missing' }
}
$ts = 'C:\Program Files\Tailscale\tailscale.exe'
$tailState = if ($services['Tailscale'] -eq 'Running' -and (Test-Path $ts)) {
    (& $ts status --json 2>$null | ConvertFrom-Json).BackendState
}
$tailIp = if ($tailState -eq 'Running') { (& $ts ip -4 2>$null | Select-Object -First 1) }
$bootTime = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')
$sunshineListening = [bool](Get-NetTCPConnection -LocalPort 47990 -State Listen -ErrorAction SilentlyContinue)
@{bootTime=$bootTime; setup=$setup; services=$services; tailState=$tailState; tailIp=$tailIp;
  sunshineListening=$sunshineListening; disableCad=$policy} | ConvertTo-Json -Compress -Depth 6
"""


class WindowsBootTimeout(TimeoutError):
    pass


def windows_connection(job, item):
    saved = job["windows_ssh"]
    endpoint = direct_ssh_endpoint(item)
    if not endpoint:
        return None
    host, port = endpoint
    known_hosts = (g.ROOT / saved["known_hosts"]).resolve()
    if not known_hosts.is_file():
        raise ValueError("The Windows SSH host key file is missing.")
    # Keep using the staged Windows key even if Vast changes the public address.
    alias = saved["host"] if saved["port"] == 22 else f"[{saved['host']}]:{saved['port']}"
    return [ssh_tool("ssh"), "-o", f"UserKnownHostsFile={known_hosts.as_posix()}",
            "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
            "-o", f"HostKeyAlias={alias}", "-p", str(port), f"vast@{host}"]


def probe_windows_boot(command):
    encoded = base64.b64encode(WINDOWS_BOOT_PROBE.encode("utf-16le")).decode("ascii")
    result = sp.run(command + ["powershell -NoProfile -NonInteractive -OutputFormat Text -EncodedCommand " + encoded],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=25)
    if result.returncode:
        return None, ssh_probe_status(result.stderr) if result.returncode == 255 else "Windows health check failed."
    try:
        health = json.loads(result.stdout)
        datetime.fromisoformat(health["bootTime"])
    except (ValueError, KeyError, TypeError):
        return None, "Windows SSH responded, but returned no valid boot timestamp."
    return health, "Windows SSH authenticated."


def tailscale_route_ready(address, timeout=8):
    """Return whether the local Tailscale client can reach a guest, or None if unavailable."""
    executable = shutil.which("tailscale")
    if not executable or not address:
        return None
    try:
        result = sp.run([executable, "ping", "--c", "1", "--until-direct=false", str(address)],
                        capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, sp.TimeoutExpired):
        return False
    return result.returncode == 0


def wait_for_windows_boot(job, minutes, *, previous_boot=None, requested_at=None, require_tailnet=False):
    """Check the Vast process and the authenticated Windows guest independently."""
    deadline = time.monotonic() + minutes * 60
    last_message = None
    last_reported = 0
    while time.monotonic() < deadline:
        provider, details = "unavailable", "Waiting for the mapped SSH endpoint."
        try:
            item = vast("GET", f"instances/{job['id']}/")["instances"]
        except (requests.RequestException, ValueError, KeyError):
            item = None
        if item:
            raw_status = item.get("actual_status") or "unknown"
            provider = raw_status if re.fullmatch(r"[a-z_-]{1,30}", str(raw_status)) else "unknown"
            if provider in ("running", "created", "rebooting", "loading") and (command := windows_connection(job, item)):
                try:
                    health, details = probe_windows_boot(command)
                except sp.TimeoutExpired:
                    health, details = None, "Windows health check timed out."
                if health:
                    setup = health.get("setup") or {}
                    services = health["services"]
                    boot = datetime.fromisoformat(health["bootTime"])
                    if setup.get("error"):
                        raise RuntimeError("Windows setup reported an error. Check C:\\ProgramData\\VastWindows\\setup.log.")
                    pending = setup.get("rebootFrom") == health["bootTime"]
                    newer_than_observed = previous_boot is None or boot > datetime.fromisoformat(previous_boot)
                    recent_enough = requested_at is None or boot.timestamp() >= requested_at.timestamp() - 15
                    new_boot = newer_than_observed and recent_enough
                    tailscale = health.get("tailState") or services["Tailscale"]
                    sunshine_ready = services["SunshineService"] == "Running" and health["sunshineListening"]
                    tailnet_path = (tailscale_route_ready(health.get("tailIp"))
                                    if require_tailnet and tailscale == "Running" else None)
                    tailnet_ready = (not require_tailnet or
                                     (tailscale == "Running" and tailnet_path is not False))
                    sunshine = "listening" if sunshine_ready else f"service {services['SunshineService']}, Web UI unavailable"
                    details = (f"SSH authenticated. Windows boot {health['bootTime']}. "
                               f"Tailscale: {tailscale}. Sunshine: {sunshine}.")
                    if require_tailnet and tailscale == "Running" and tailnet_path is False:
                        details += " Waiting for the local Tailscale route to answer."
                    if pending:
                        details += " Waiting for the Windows NVIDIA reboot."
                    elif not new_boot:
                        details += " Waiting for a new Windows boot."
                    elif not setup.get("complete"):
                        details += " Windows setup is still running."
                    elif sunshine_ready and services["Tailscale"] == "Running" and tailnet_ready:
                        progress(f"Vast: {provider}. {details}")
                        return health, direct_ssh_endpoint(item)
        message = f"Vast: {provider}. {details}"
        if message != last_message or time.monotonic() - last_reported >= 90:
            progress(message)
            last_message, last_reported = message, time.monotonic()
        time.sleep(10)
    diagnostic = save_windows_console(job["id"])
    raise WindowsBootTimeout(f"Windows did not reach the expected boot and service state. {last_message} {diagnostic}")


def set_login(job):
    # Never place the password in arguments, the public repo or the browser.
    path = g.PRIVATE / f"login-{job['id']}.json"
    login = read(path) or {"user": "vast", "password": secrets.token_urlsafe(20) + "Aa1!"}
    write(path, login)
    cmd = "$ErrorActionPreference='Stop';Set-LocalUser vast -Password (ConvertTo-SecureString ([Console]::ReadLine()) -AsPlainText -Force)"
    encoded = base64.b64encode(cmd.encode("utf-16le")).decode()
    sp.run(g.ssh() + ["powershell -NoProfile -NonInteractive -EncodedCommand " + encoded],
           input=login["password"] + "\n", text=True, check=True, timeout=40)


def use_windows_endpoint(job, endpoint):
    host, port = endpoint
    saved = job["windows_ssh"]
    path = g.ROOT / saved["known_hosts"]
    if (host, port) != (saved["host"], saved["port"]):
        # The alternate address was already authenticated with the staged key.
        key_type, key = path.read_text(encoding="ascii").split()[1:3]
        marker = host if port == 22 else f"[{host}]:{port}"
        path = g.PRIVATE / f"windows-{job['id']}-{host}-{port}.hosts"
        path.write_text(f"{marker} {key_type} {key}\n", encoding="ascii")
    g.cfg.update(server=host, port=port, known_hosts=str(path.relative_to(g.ROOT)))
    g.save()


def configure(job, health=None, endpoint=None):
    if health is None:
        progress("Waiting for the Windows guest and its startup services.")
        health, endpoint = wait_for_windows_boot(job, 60)
    use_windows_endpoint(job, endpoint)
    job["windows_boot_time"] = health["bootTime"]
    write(job_path, job)
    set_login(job)
    if health.get("disableCad") == 1:
        progress("Windows sign-in policy verified: Ctrl+Alt+Delete is not required.")
    else:
        progress("Windows still requires Ctrl+Alt+Delete. Check the effective sign-in policy.")
    progress("Applying the selected Windows time zone and keyboard layout.")
    pref.apply()
    cpu = json.loads(g.guest("Get-CimInstance Win32_ComputerSystem | Select-Object NumberOfProcessors,NumberOfLogicalProcessors,TotalPhysicalMemory | ConvertTo-Json -Compress"))
    pref.update(job["id"], windows=cpu)
    if not review_cpu_count(job, cpu["NumberOfLogicalProcessors"], "Windows"):
        return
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
        progress("Waiting for the local Tailscale route before Moonlight pairing.")
        wait_for(lambda: tailscale_route_ready(g.cfg["tail_ip"]) is True, 60)
    tail_route = None
    tail_cli = shutil.which("tailscale")
    if tail_cli:
        try:
            result = sp.run([tail_cli, "ping", "--c", "3", "--until-direct=false", ip],
                            capture_output=True, text=True, timeout=30)
            tail_route = result.stdout.strip()[-1000:] or result.stderr.strip()[-1000:]
        except sp.TimeoutExpired:
            tail_route = "route probe timed out"
    pref.update(job["id"], tailscale_route=tail_route)
    save_host_observation(record_host_route, job.get("host_id"), job["id"], active_run, tail_route)
    if job["pair"]:
        removed = g.deduplicate_sunshine_certificates()
        if removed:
            progress(f"Removed {removed} exact duplicate Sunshine client certificate(s) before pairing.")
        progress("Pairing the local Moonlight client with Sunshine.")
        pairing_error = None
        try:
            g.pair(auto=True)
        except Exception as exc:
            pairing_error = exc
        removed_after = g.deduplicate_sunshine_certificates()
        if pairing_error:
            raise RuntimeError(f"Moonlight pairing failed ({type(pairing_error).__name__}).") from pairing_error
        progress(f"Sunshine client certificates checked after pairing; removed {removed_after} exact duplicate(s).")
    job["windows_configured"] = True
    write(job_path, job)
    pref.update(job["id"], status="ready", finished=pref.now())
    known_hosts = (g.ROOT / g.cfg["known_hosts"]).resolve().as_posix()
    rdp_command = (f'ssh -o "UserKnownHostsFile={known_hosts}" '
                   f"-o StrictHostKeyChecking=yes -N -L 13389:127.0.0.1:3389 "
                   f"-p {g.cfg['port']} vast@{g.cfg['server']}")
    progress(f"Ready at {ip}. Tailscale route: {tail_route or 'not checked'}. Windows login: private/login-{job['id']}.json. "
             f"RDP tunnel: {rdp_command}; connect to 127.0.0.1:13389. Use option 5 in gaming.py to stream.",
             "done", windows_reboot=True)


def finish_windows_install(job):
    try:
        configure(job)
    except Exception as exc:
        reboot_available = isinstance(exc, WindowsBootTimeout)
        if reboot_available:
            job["windows_reboot_available"] = True
            write(job_path, job)
        pref.update(job["id"], status="error", finished=pref.now())
        detail = error_details(exc)
        for secret in (g.cfg.get("vast_api_key"), read(storage_path).get("Password")):
            if secret:
                detail = detail.replace(secret, "[redacted]")
        detail = detail.replace("\r", " ").replace("\n", " | ")[:3500]
        progress(f"{detail} Check instance {job['id']} in Vast. Charges continue.", "error",
                 windows_reboot=reboot_available)


def monitor_windows_reboot(job, *, request_reboot=False):
    instance = job["id"]
    try:
        if request_reboot:
            current = vast("GET", f"instances/{instance}/")["instances"]
            if not current or current.get("actual_status") != "running":
                raise ValueError("Vast must report this instance as running before its reboot can be requested.")
            if command := windows_connection(job, current):
                try:
                    before, _ = probe_windows_boot(command)
                except sp.TimeoutExpired:
                    before = None
                if before:
                    job["windows_boot_time"] = before["bootTime"]
            job["windows_reboot_requested_at"] = pref.now()
            write(job_path, job)
            try:
                result = vast("PUT", f"instances/reboot/{instance}")
                if not result.get("success"):
                    raise ValueError("Vast declined the reboot request.")
            except requests.RequestException:
                progress("Vast did not confirm the reboot request. Checking for a new Windows boot.")
            else:
                progress("Vast accepted the reboot request. Waiting for authenticated Windows SSH.")
        health, endpoint = wait_for_windows_boot(
            job, 15, previous_boot=job.get("windows_boot_time"),
            requested_at=datetime.fromisoformat(job["windows_reboot_requested_at"]),
            require_tailnet=bool(job.get("windows_configured")),
        )
        if job.get("windows_configured"):
            use_windows_endpoint(job, endpoint)
            job["windows_boot_time"] = health["bootTime"]
            pref.update(instance, status="ready", finished=pref.now())
            message = "Windows restarted. SSH authenticated, Tailscale is connected, and Sunshine is listening. Open Desktop in Moonlight to check the stream."
            if health.get("disableCad") != 1:
                message += " Windows still requires Ctrl+Alt+Delete."
            progress(message, "done", windows_reboot=True)
        else:
            configure(job, health, endpoint)
    except (OSError, ValueError, RuntimeError, sp.SubprocessError, requests.RequestException) as exc:
        pref.update(instance, status="error", finished=pref.now())
        job["windows_reboot_available"] = True
        detail = error_details(exc)
        for secret in (g.cfg.get("vast_api_key"), read(storage_path).get("Password")):
            if secret:
                detail = detail.replace(secret, "[redacted]")
        detail = detail.replace("\r", " ").replace("\n", " | ")[:3500]
        progress(f"Windows reboot check ended: {detail}", "error", windows_reboot=True)
    finally:
        job.pop("windows_reboot_requested_at", None)
        write(job_path, job)


def start_windows_reboot(data):
    global active_instance, active_started, active_run
    instance = int(data["id"])
    job = read(job_path)
    if (instance != state.get("instance") or instance != job.get("id") or not job.get("windows_ssh") or
            not state.get("windows_reboot") or state.get("stage") not in ("done", "error") or
            job.get("windows_reboot_requested_at")):
        raise ValueError("Restart is available for the Windows deployment shown on this page.")
    if data.get("confirmation") != f"REBOOT {instance}":
        raise ValueError("Confirm the Vast reboot for this instance.")
    record = next((entry for entry in pref.records() if entry.get("instance") == instance), {})
    active_instance = instance
    active_started = record.get("run_started") or record.get("started") or pref.now()
    active_run = int(record.get("run_number", 1))
    job["windows_reboot_requested_at"] = pref.now()
    write(job_path, job)
    progress(f"Requesting one Vast reboot for Windows instance {instance}.")
    worker = threading.Thread(target=lambda: monitor_windows_reboot(job, request_reboot=True), daemon=True)
    worker.start()
    return {"ok": True}


def ssh_probe_status(diagnostic):
    """Describe common SSH failures without copying arbitrary server output."""
    diagnostic = diagnostic.lower()
    for phrases, description in (
        (("banner exchange",), "TCP connected, but the guest did not return an SSH banner."),
        (("connection closed", "connection reset"), "the connection was closed during the SSH handshake."),
        (("connection refused",), "the endpoint refused the connection."),
        (("timed out", "timeout"), "the SSH handshake timed out."),
        (("permission denied",), "the guest rejected the configured SSH credentials."),
        (("host key verification failed", "remote host identification has changed"),
         "the SSH host key could not be verified."),
    ):
        if any(phrase in diagnostic for phrase in phrases):
            return description
    return "no usable SSH response."


def vast_console_log(instance):
    """Read the console tail using the result URL issued by Vast."""
    try:
        log_request = vast("PUT", f"instances/request_logs/{int(instance)}/",
                           json={"tail": "1000"})
        url = log_request.get("result_url") if isinstance(log_request, dict) else None
        if not isinstance(url, str) or urlsplit(url).scheme != "https":
            return None
        for attempt in range(3):
            response = requests.get(url, timeout=5, allow_redirects=False)
            if response.status_code == 200 and response.text.strip():
                break
            if attempt < 2:
                time.sleep(2)
        else:
            return None
    except (requests.RequestException, ValueError):
        return None
    return response.text[-250_000:]


def save_windows_console(instance):
    raw_log = vast_console_log(instance)
    if not raw_log:
        return "Vast console log unavailable."
    log = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", raw_log)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = g.PRIVATE / "logs" / f"windows-console-{instance}-{timestamp}.log"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.write_text(log, encoding="utf-8")
        saved = f"Vast console saved to {path.relative_to(g.ROOT).as_posix()}."
    except OSError:
        saved = "The Vast console could not be saved locally."
    markers = {
        "starting Boot": "UEFI started a boot entry",
        "Loading files...": "Windows boot loader reported loading files",
        "SAC started and initialized": "Windows serial console initialized",
        "The computer is shutting down": "Windows reported shutdown",
        "Kernel panic": "Linux kernel panic",
    }
    last = max(markers, key=log.rfind)
    if log.rfind(last) == -1:
        return f"No recognized boot checkpoint in the Vast console tail. {saved}"
    checkpoint = markers[last]
    if last == "starting Boot" and "Windows Boot Manager" in log[log.rfind(last):].splitlines()[0]:
        checkpoint = "UEFI started Windows Boot Manager"
    return f"Last console checkpoint: {checkpoint}. {saved}"


def ubuntu_console_checkpoint(instance):
    """Look up a few recognizable boot messages without storing the raw Vast log."""
    raw_log = vast_console_log(instance)
    if not raw_log:
        return "The Vast console log was unavailable."
    log = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", raw_log)
    # Only inspect the latest Alpine boot when the console includes earlier boots.
    start = log.rfind("Alpine Init")
    current_boot = log[start:] if start != -1 else log
    checkpoints = (
        ("***** HOLD 2 *****", "The Vast console recorded the installer's completion marker."),
        ("Installing packages to root filesystem: ok.",
         "The Vast console shows Alpine installed its initial packages."),
        ("Alpine Init", "The Vast console shows Alpine started."),
        ('"reinstall (ubuntu 26.10)"', "The Vast console shows the Ubuntu reinstall boot entry was selected."),
    )
    if "Kernel panic" in current_boot:
        return "The Vast console shows a kernel panic."
    for marker, description in checkpoints:
        if marker in current_boot:
            return description
    return "The Vast console has no recognized Ubuntu installer checkpoint in its latest output."


def wait_for_ubuntu_guest(job, previous_boot_key, *, name, probe, ready_marker, minutes):
    """Wait for authenticated SSH and confirm the boot phase with a guest command."""
    status = "Waiting for Vast to report the SSH endpoint."
    last_notice = time.monotonic()

    def report(message):
        nonlocal status
        status = message

    def verify(host, port, candidate_key):
        report(f"SSH port {port} offered a host key; waiting for a verified {name} login.")
        result = linux_command(host, port, candidate_key, probe,
                               timeout=18, check=False, shell="sh -s")
        if result.returncode == 0 and ready_marker in result.stdout.splitlines():
            return True
        if "host key verification failed" in result.stderr.lower():
            raise ValueError(f"The SSH key changed during the {name} check.")
        if result.returncode == 255:
            report(f"SSH port {port}: {ssh_probe_status(result.stderr)}")
        else:
            report(f"SSH connected on port {port}, but the guest did not report {name}.")
        return False

    def check_guest():
        nonlocal last_notice
        try:
            endpoint = find_guest(job, previous_boot_key=previous_boot_key, report=report,
                                  verify=verify)
            if endpoint:
                return endpoint
        except sp.TimeoutExpired:
            report(f"{status} The last SSH check timed out.")
        except (requests.ConnectionError, requests.Timeout):
            report("The latest Vast status request timed out or failed to connect.")
        if time.monotonic() - last_notice >= 60:
            progress(f"Waiting for {name} over SSH. {status}")
            last_notice = time.monotonic()
        return None

    progress(f"Waiting for {name} over SSH.")
    try:
        return wait_for(check_guest, minutes)
    except TimeoutError as exc:
        checkpoint = ubuntu_console_checkpoint(job["id"])
        raise TimeoutError(
            f"SSH access to {name} was not ready within {minutes} minutes. "
            f"Last check: {status} {checkpoint}"
        ) from exc


def ubuntu_installer_status(host, port, known_hosts):
    """Distinguish a reachable installer from a temporary loss of its SSH session."""
    try:
        result = linux_command(
            host, port, known_hosts,
            "if grep -Fq '***** HOLD 2 *****' /reinstall.log 2>/dev/null; then echo INSTALL_DONE; "
            "else echo INSTALL_RUNNING; fi\n",
            timeout=20, check=False, shell="sh -s")
    except sp.TimeoutExpired:
        return "SSH_UNAVAILABLE"
    if "host key verification failed" in result.stderr.lower():
        raise ValueError("The Alpine installer's SSH host key could not be verified.")
    if result.returncode:
        return "SSH_UNAVAILABLE"
    return "INSTALL_DONE" if "INSTALL_DONE" in result.stdout.splitlines() else "INSTALL_RUNNING"


def stage_ubuntu_26_10(job, host, port, known_hosts, previous_boot_key):
    """Stage the pinned fresh Ubuntu image, reboot into Alpine and wait for HOLD 2."""
    key = registered_guest_ssh_key()
    key_b64 = base64.b64encode(key.encode("utf-8")).decode("ascii")
    expected_sha = "edd85c6ce1c371cd8a9817b50ecd3ae7a203bd551e4970f4ec95c924cb8ee545"
    installer_base = ("https://raw.githubusercontent.com/bin456789/reinstall/"
                      "6e9dea7d22615e3b5223abc88667cf30d91f7e2c")
    script = f"""set -euo pipefail
install -d -m 0700 /root/ubuntu26-install
cd /root/ubuntu26-install
curl -fsSL --retry 3 --connect-timeout 10 --max-time 60 {shlex.quote(installer_base + '/reinstall.sh')} -o reinstall-upstream.sh
printf '%s  %s\\n' {shlex.quote(expected_sha)} reinstall-upstream.sh | sha256sum -c -
# Keep trans.sh and other files fetched by the installer on the verified revision.
sed -e 's|^confhome=.*|confhome={installer_base}|' -e 's|^confhome_cn=.*|confhome_cn=|' reinstall-upstream.sh > reinstall.sh
grep -Fxq 'confhome={installer_base}' reinstall.sh
printf '%s' {shlex.quote(key_b64)} | base64 -d > /root/ubuntu26-install/guest.pub
chmod 0600 /root/ubuntu26-install/guest.pub
guest_key=$(cat /root/ubuntu26-install/guest.pub)
bash /root/ubuntu26-install/reinstall.sh ubuntu 26.10 --username root --ssh-key \"$guest_key\" --ssh-port 22 --hold 2
"""
    progress("Downloading and staging the Ubuntu 26.10 installer.")
    linux_command(host, port, known_hosts, script, timeout=360)
    job["ssh_pin_phase"] = f"alpine-run-{active_run}"
    write(job_path, job)
    progress("Ubuntu 26.10 installer staged; rebooting the KVM guest into its install environment.")
    linux_command(host, port, known_hosts,
                  "(sleep 2; systemctl reboot --no-wall || reboot -f) >/dev/null 2>&1 &\n",
                  timeout=15)
    host, port, alpine_hosts, alpine_key, _ = wait_for_ubuntu_guest(
        job, previous_boot_key, name="the Alpine installer",
        probe="test -s /etc/alpine-release && echo ALPINE_READY\n",
        ready_marker="ALPINE_READY", minutes=20)
    progress("Ubuntu installer environment is online; waiting for the fresh image and SSH key setup to finish.")
    deadline = time.monotonic() + 45 * 60
    last_notice = time.monotonic()
    status = "INSTALL_RUNNING"
    while time.monotonic() < deadline:
        status = ubuntu_installer_status(host, port, alpine_hosts)
        if status == "INSTALL_DONE":
            progress("Fresh Ubuntu 26.10 image installation completed and is held for final guest setup.")
            linux_command(host, port, alpine_hosts,
                          "sync; (sleep 2; reboot -f) >/dev/null 2>&1 &\n",
                          timeout=15, shell="sh -s")
            job["ssh_pin_phase"] = f"ubuntu-run-{active_run}"
            write(job_path, job)
            return wait_for_ubuntu_guest(
                job, alpine_key, name="fresh Ubuntu 26.10",
                probe='. /etc/os-release\n'
                      'test "$ID" = ubuntu && test "$VERSION_ID" = 26.10 && echo UBUNTU_GUEST_READY\n',
                ready_marker="UBUNTU_GUEST_READY", minutes=25)
        if time.monotonic() - last_notice > 120:
            if status == "SSH_UNAVAILABLE":
                progress("Alpine installer SSH is temporarily unavailable; waiting to confirm image installation.")
            else:
                progress("Alpine installer SSH is responding; waiting for the image installation to complete.")
            last_notice = time.monotonic()
        time.sleep(15)
    checkpoint = ubuntu_console_checkpoint(job["id"])
    ssh_status = "unavailable" if status == "SSH_UNAVAILABLE" else "responding"
    raise TimeoutError(
        f"Ubuntu 26.10 image installation did not report completion within 45 minutes. "
        f"Alpine SSH was {ssh_status} on the last check. {checkpoint}"
    )


def ubuntu_setup_script(job, host, port, known_hosts):
    timezone = LINUX_TIMEZONES.get(job.get("timezone") or g.cfg["timezone"])
    keyboard = LINUX_KEYBOARDS.get(job.get("keyboard") or g.cfg["keyboard"])
    network_mode = ubuntu_network_mode(job)
    if not timezone or not keyboard:
        raise ValueError("The selected Linux time zone or keyboard layout has no Ubuntu mapping.")
    password = secrets.token_urlsafe(24) + "Aa1!"
    login_path = g.PRIVATE / f"linux-login-{job['id']}.json"
    write(login_path, {"user": "vast", "password": password})
    os.chmod(login_path, 0o600)
    script_path = g.ROOT / "ubuntu-setup.sh"
    if not script_path.is_file():
        raise FileNotFoundError("ubuntu-setup.sh is missing from this repository checkout.")
    setup = script_path.read_text(encoding="utf-8")
    remote_script = (f"export VAST_TIMEZONE={shlex.quote(timezone)}\n"
                     f"export VAST_KEYBOARD={shlex.quote(keyboard)}\n"
                     f"export VAST_NETWORK_MODE={shlex.quote(network_mode)}\n"
                     f"export VAST_DESKTOP_PASSWORD={shlex.quote(password)}\n" + setup)
    network_name = "Tailscale" if network_mode == "tailscale" else "FRITZ!Box WireGuard"
    progress(f"Installing the Ubuntu Xfce desktop, current NVIDIA driver, virtual display, {network_name} and Sunshine.")
    result = linux_command(host, port, known_hosts, remote_script, timeout=3600, check=False)
    if result.returncode:
        raise RuntimeError(f"Ubuntu desktop setup failed with exit code {result.returncode}; see /var/log/vast-gaming-setup.log.")
    if job.get("smb"):
        configure_ubuntu_storage(host, port, known_hosts)
    if network_mode == "fritz-wireguard":
        address, routes = configure_ubuntu_wireguard(host, port, known_hosts)
        job["wireguard_guest_ip"] = address
        pref.update(job["id"], wireguard_routes=list(routes), wireguard_guest_ip=address)
    return login_path


def configure_ubuntu_wireguard(host, port, known_hosts):
    profile, address, routes = normalized_wireguard_profile()
    script_path = g.ROOT / "ubuntu-wireguard.sh"
    if not script_path.is_file():
        raise FileNotFoundError("ubuntu-wireguard.sh is missing from this repository checkout.")
    encoded = base64.b64encode(profile.encode("utf-8")).decode("ascii")
    setup = script_path.read_text(encoding="utf-8")
    remote_script = f"export VAST_WG_CONFIG_B64={shlex.quote(encoded)}\n" + setup
    progress("Installing the saved FRITZ!Box profile as a split tunnel; Vast SSH and internet keep their existing route.")
    result = linux_command(host, port, known_hosts, remote_script, timeout=600, check=False)
    if result.returncode or "VAST_WIREGUARD_SETUP=complete" not in result.stdout.splitlines():
        raise RuntimeError("FRITZ!Box WireGuard setup failed; see /var/log/vast-gaming-wireguard-setup.log.")
    return address, routes


def deduplicate_ubuntu_sunshine_clients(host, port, known_hosts):
    """Remove only repeated records for byte-equivalent client certificates."""
    script_path = g.ROOT / "ubuntu_sunshine_state.py"
    if not script_path.is_file():
        raise FileNotFoundError("ubuntu_sunshine_state.py is missing from this repository checkout.")
    script = script_path.read_text(encoding="utf-8")
    remote = ("set -eu\ninstall -d -m 0700 /run/vast-wizard\n"
              "cat > /run/vast-wizard/sunshine-state.py <<'VAST_SUNSHINE_STATE_PY'\n" + script +
              "\nVAST_SUNSHINE_STATE_PY\nchmod 0700 /run/vast-wizard/sunshine-state.py\n"
              "if python3 /run/vast-wizard/sunshine-state.py; then rc=0; else rc=$?; fi\n"
              "rm -f /run/vast-wizard/sunshine-state.py\nexit $rc\n")
    result = linux_command(host, port, known_hosts, remote, timeout=90, check=False)
    if result.returncode:
        raise RuntimeError("Sunshine client certificates could not be checked safely; pairing was not started.")
    match = re.search(r"^SUNSHINE_CLIENT_CERTIFICATES before=(\d+) after=(\d+) removed=(\d+)$",
                      result.stdout, re.M)
    if not match:
        raise RuntimeError("Sunshine did not confirm its client-certificate state check.")
    return tuple(int(value) for value in match.groups())


def configure_ubuntu_storage(host, port, known_hosts):
    storage = read(storage_path)
    share = str(storage.get("Share") or "").strip().replace("\\", "/")
    username = str(storage.get("Username") or "").strip()
    password = str(storage.get("Password") or "")
    vhdx_path = str(storage.get("Vhdx") or "") if storage.get("MountVhdx", True) else ""
    if not re.fullmatch(r"//[^/]+/[^/]+", share) or not username or not password:
        raise ValueError("The saved SMB share configuration is incomplete or invalid.")
    if vhdx_path and not re.fullmatch(r"(?i)H:\\.+\.vhdx", vhdx_path):
        raise ValueError("Expected the VHDX path on H:, such as H:\\NTFS.vhdx.")
    script_path = g.ROOT / "ubuntu-storage.sh"
    if not script_path.is_file():
        raise FileNotFoundError("ubuntu-storage.sh is missing from this repository checkout.")
    setup = script_path.read_text(encoding="utf-8")
    remote_script = (f"export VAST_SMB_SHARE={shlex.quote(share)}\n"
                     f"export VAST_SMB_USERNAME={shlex.quote(username)}\n"
                     f"export VAST_SMB_PASSWORD={shlex.quote(password)}\n"
                     f"export VAST_VHDX_PATH={shlex.quote(vhdx_path)}\n" + setup)
    progress("Configuring the optional Hetzner SMB share and writable NTFS VHDX.")
    result = linux_command(host, port, known_hosts, remote_script, timeout=1800, check=False)
    if result.returncode:
        detail = " ".join((result.stdout + "\n" + result.stderr).split())
        for secret in (password,):
            if secret:
                detail = detail.replace(secret, "[redacted]")
        detail = detail[-1200:] or "The storage script returned no diagnostic output."
        raise RuntimeError(
            f"Ubuntu SMB/VHDX setup failed (exit code {result.returncode}); "
            f"see /var/log/vast-gaming-storage-setup.log. Last output: {detail}"
        )


def configure_ubuntu_sunshine(instance, host, port, known_hosts):
    """Provision a separate Sunshine password without returning it in SSH output."""
    login_path = g.PRIVATE / f"sunshine-login-{instance}.json"
    password = read(login_path).get("password")
    if not password:
        password = secrets.token_urlsafe(24)
        write(login_path, {"user": "vast", "password": password})
        os.chmod(login_path, 0o600)
    script = (g.ROOT / "ubuntu-sunshine-web.sh").read_text(encoding="utf-8")
    remote = f"export VAST_SUNSHINE_PASSWORD={shlex.quote(password)}\n" + script
    result = linux_command(host, port, known_hosts, remote, timeout=90, check=False)
    if result.returncode:
        raise RuntimeError(f"Sunshine Web UI configuration failed with exit code {result.returncode}.")
    return password


def ubuntu_sunshine_login_works(host, port, known_hosts, password):
    """Check that the configured login can read Sunshine's loopback API."""
    script = f"export VAST_SUNSHINE_PASSWORD={shlex.quote(password)}\n" + r"""python3 - <<'PY'
import base64
import os
import ssl
import urllib.request

credentials = "vast:" + os.environ["VAST_SUNSHINE_PASSWORD"]
header = "Basic " + base64.b64encode(credentials.encode()).decode()
request = urllib.request.Request("https://127.0.0.1:47990/api/config",
                                 headers={"Authorization": header})
try:
    with urllib.request.urlopen(request, context=ssl._create_unverified_context(), timeout=6) as reply:
        if reply.status == 200 and "json" in reply.headers.get("Content-Type", ""):
            print("SUNSHINE_AUTH_OK")
except OSError:
    pass
PY
"""
    result = linux_command(host, port, known_hosts, script, timeout=20, check=False)
    return result.returncode == 0 and "SUNSHINE_AUTH_OK" in result.stdout.splitlines()


def verify_ubuntu_setup(host, port, known_hosts):
    """Return concise desktop, transport and Sunshine checks without credentials."""
    result = linux_command(host, port, known_hosts, r"""set -eu
. /etc/os-release
echo "UBUNTU=$PRETTY_NAME"
echo "KERNEL=$(uname -r)"
echo "NVIDIA=$(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader | head -n 1)"
echo "TAILSCALED=$(systemctl is-active tailscaled || true)"
echo "TAILSCALE_IPV4=$(tailscale ip -4 2>/dev/null | head -1 || true)"
echo "WIREGUARD=$(systemctl is-active wg-quick@fritz-home.service 2>/dev/null || true)"
echo "WIREGUARD_IPV4=$(ip -o -4 addr show dev fritz-home 2>/dev/null | awk '{split($4,a,"/"); print a[1]; exit}')"
echo "DISPLAY_MANAGER=$(systemctl is-active lightdm || true)"
session_id=$(loginctl list-sessions --no-legend | awk '$3 == "vast" && $6 == "user" {print $1; exit}')
echo "SESSION_TYPE=$(loginctl show-session "$session_id" -p Type --value 2>/dev/null || true)"
if runuser -u vast -- test -w /home/vast/.config; then
  echo "XDG_CONFIG_WRITABLE=active"
else
  echo "XDG_CONFIG_WRITABLE=inactive"
fi
if pgrep -u vast -x xfconfd >/dev/null; then
  echo "XFCONF_DAEMON=active"
else
  echo "XFCONF_DAEMON=inactive"
fi
xfce_session=active
for process in xfce4-session xfconfd xfwm4 xfce4-panel xfdesktop; do
  if ! pgrep -u vast -x "$process" >/dev/null; then
    xfce_session=inactive
  fi
done
echo "XFCE_SESSION=$xfce_session"
if DISPLAY=:0 XAUTHORITY=/var/run/lightdm/root/:0 xrandr --query 2>/dev/null | awk '/^HDMI-0 connected/ {connected=1} connected && /^[[:space:]]+1920x1080[[:space:]]+60[.]00/ {ok=1} END {exit !ok}'; then
  echo "VIRTUAL_DISPLAY=1920x1080@60"
else
  echo "VIRTUAL_DISPLAY=missing"
fi
echo "SUNSHINE_PROCESS=$(pgrep -u vast -x sunshine >/dev/null && echo active || echo not-running)"
echo "SUNSHINE_H264_NVENC=$(grep -q 'Found H.264 encoder: h264_nvenc' /home/vast/.config/sunshine/sunshine.log && echo active || echo missing)"
echo "SUNSHINE_HEVC_NVENC=$(grep -q 'Found HEVC encoder: hevc_nvenc' /home/vast/.config/sunshine/sunshine.log && echo active || echo missing)"
vast_uid=$(id -u vast)
if runuser -u vast -- env XDG_RUNTIME_DIR="/run/user/$vast_uid" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$vast_uid/bus" pactl list short sources 2>/dev/null | awk '$2 ~ /[.]monitor$/ {found=1} END {exit !found}'; then
  echo "AUDIO_MONITOR=available"
else
  echo "AUDIO_MONITOR=missing"
fi
echo "SUNSHINE_UI=$(curl -k -s -o /dev/null -w '%{http_code}' https://127.0.0.1:47990 || true)"
""", timeout=60, check=False)
    return result


def ubuntu_tailscale_login(host, port, known_hosts):
    """Request a browser sign-in link using the guest's verified SSH connection."""
    status_result = linux_command(host, port, known_hosts, "tailscale status --json\n",
                                  timeout=15, check=False)
    if status_result.returncode == 255:
        raise RuntimeError("The Wizard could not connect to the Ubuntu guest over verified SSH.")
    try:
        status = json.loads(status_result.stdout)
    except ValueError:
        status = {}
    if status.get("BackendState") == "Running":
        return "Tailscale is connected. You can now pair Moonlight with Sunshine.", "ready", None
    if status.get("BackendState") == "NeedsMachineAuth":
        return ("Approve this device in your Tailscale admin console to finish joining the network.",
                "awaiting_tailscale", None)
    link = status.get("AuthURL") or ""
    if not TAILSCALE_LOGIN_URL.fullmatch(link):
        # A nonzero exit is normal here if the browser sign-in is still pending.
        result = linux_command(host, port, known_hosts, "tailscale up --timeout=12s\n",
                               timeout=25, check=False)
        if result.returncode == 0:
            return "Tailscale is connected. You can now pair Moonlight with Sunshine.", "ready", None
        match = TAILSCALE_LOGIN_URL.search(result.stdout + "\n" + result.stderr)
        link = match.group() if match else None
    if link:
        return ("Approve this VM in Tailscale, then pair Moonlight with Sunshine.",
                "awaiting_tailscale", link)
    return ("Tailscale did not return a sign-in link. Try again in the Wizard or run "
            "`sudo tailscale up` over SSH.", "awaiting_tailscale", None)


def refresh_ubuntu_tailscale(instance):
    """Update the Tailscale step for the current completed Ubuntu deployment."""
    job = read(job_path)
    if (active_instance != instance or job.get("id") != instance or
            state.get("stage") != "done" or not state.get("ubuntu_tailscale")):
        raise ValueError("Tailscale sign-in is available for the current completed Ubuntu deployment.")
    item = vast("GET", f"instances/{instance}/")["instances"]
    endpoint = direct_ssh_endpoint(item)
    if item.get("machine_id") != job.get("machine") or item.get("actual_status") != "running" or not endpoint:
        raise ValueError("The Ubuntu rental must be running on the deployment's original machine with direct SSH.")
    path = g.PRIVATE / f"ubuntu-run-{active_run}-{instance}.hosts"
    if not path.is_file():
        raise ValueError("The saved Ubuntu SSH host key was not found.")
    try:
        message, status, link = ubuntu_tailscale_login(*endpoint, path)
    except (RuntimeError, sp.SubprocessError) as exc:
        raise ValueError("The Wizard could not reach Tailscale over the saved Ubuntu SSH connection.") from exc
    pref.update(instance, status=status)
    if not state.get("message", "").endswith(message) or link != state.get("link"):
        record = next((entry for entry in pref.records() if entry.get("instance") == instance), {})
        progress(message, "done", link=link, ubuntu_tailscale=True,
                 ubuntu_network_mode="tailscale", ubuntu_setup=record.get("ubuntu_setup"))
    elif status == "ready":
        state.update(ubuntu_tailscale=True, ubuntu_network_mode="tailscale")
    return {"ok": True}


def ubuntu_transport_address(job, endpoint, known_hosts):
    host, port = endpoint[:2]
    mode = ubuntu_network_mode(job)
    if mode == "fritz-wireguard":
        result = linux_command(host, port, known_hosts,
                               "systemctl is-active --quiet wg-quick@fritz-home.service && "
                               "ip -o -4 addr show dev fritz-home | awk '{split($4,a,\"/\"); print a[1]; exit}'\n",
                               timeout=20, check=False)
        if result.returncode:
            raise RuntimeError("The FRITZ!Box WireGuard interface is not active on the Ubuntu guest.")
        try:
            address = str(ipaddress.IPv4Address(result.stdout.strip().splitlines()[-1]))
        except (IndexError, ValueError) as exc:
            raise RuntimeError("The WireGuard interface has no usable IPv4 address.") from exc
        if job.get("wireguard_guest_ip") and address != job["wireguard_guest_ip"]:
            raise RuntimeError("The active WireGuard address does not match the saved profile.")
        return address
    result = linux_command(host, port, known_hosts, "tailscale status --json\n", timeout=20, check=False)
    try:
        status = json.loads(result.stdout)
    except ValueError:
        status = {}
    if result.returncode or status.get("BackendState") != "Running":
        raise RuntimeError("Sign in to Tailscale before pairing Moonlight.")
    result = linux_command(host, port, known_hosts, "tailscale ip -4\n", timeout=20, check=False)
    try:
        return str(ipaddress.IPv4Address(result.stdout.strip().splitlines()[0]))
    except (IndexError, ValueError) as exc:
        raise RuntimeError("Tailscale did not return a usable VM address.") from exc


def pair_ubuntu_moonlight(instance, *, require_done=True, progress_event=True):
    """Idempotently pair this local Moonlight client with the current Ubuntu guest."""
    job = read(job_path)
    if job.get("id") != instance or job.get("os_target") != "ubuntu-26.10":
        raise ValueError("Moonlight pairing is available for the current Ubuntu deployment only.")
    if require_done and (active_instance != instance or state.get("stage") != "done"):
        raise ValueError("Wait for the current Ubuntu deployment to finish before pairing Moonlight.")
    item = vast("GET", f"instances/{instance}/")["instances"]
    endpoint = direct_ssh_endpoint(item)
    if item.get("machine_id") != job.get("machine") or item.get("actual_status") != "running" or not endpoint:
        raise ValueError("The Ubuntu rental must be running on the deployment's original machine with direct SSH.")
    path = g.PRIVATE / f"ubuntu-run-{active_run}-{instance}.hosts"
    if not path.is_file():
        raise ValueError("The saved Ubuntu SSH host key was not found.")
    if not shutil.which(g.cfg["moonlight"]):
        raise ValueError("Set the Moonlight executable path in private/config.json.")
    address = ubuntu_transport_address(job, endpoint, path)
    event_stage = state.get("stage", "done")
    if progress_event:
        progress("Checking Sunshine's saved Moonlight client certificates before pairing.", event_stage)
    before, after, removed = deduplicate_ubuntu_sunshine_clients(*endpoint, path)
    if progress_event:
        progress(f"Sunshine client-certificate check: {before} entries, {after} unique; removed {removed} exact duplicates.", event_stage)
    login_path = g.PRIVATE / f"sunshine-login-{instance}.json"
    credentials = read(login_path)
    if not credentials.get("user") or not credentials.get("password"):
        raise ValueError("The local Sunshine login record is missing; pairing was not started.")
    host, port = endpoint[:2]
    ssh_program = g.ssh_tool("ssh")
    if not ssh_program:
        raise ValueError("OpenSSH is required for the verified Sunshine pairing tunnel.")
    ssh_command = [ssh_program, "-o", "UserKnownHostsFile=" + path.resolve().as_posix(),
                   "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=12",
                   "-p", str(port), "root@" + host]
    pairing_error = None
    try:
        g.pair(auto=True, target_ip=address, ssh_command=ssh_command,
               sunshine_user=credentials["user"], sunshine_password=credentials["password"])
    except Exception as exc:
        pairing_error = exc
    # Sunshine may append a new named-device record when the same Moonlight
    # certificate pairs again. Reconcile exact certificate duplicates after
    # the PIN exchange too, while preserving distinct existing clients.
    try:
        _, after_count, after_removed = deduplicate_ubuntu_sunshine_clients(*endpoint, path)
    except Exception as exc:
        raise RuntimeError("Moonlight pairing finished, but Sunshine's client-certificate cleanup failed.") from exc
    removed += after_removed
    if pairing_error:
        raise RuntimeError(f"Moonlight pairing did not complete ({type(pairing_error).__name__}).") from pairing_error
    pref.update(instance, moonlight_pairing={"time": pref.now(), "transport": ubuntu_network_mode(job),
                                             "address": address, "duplicates_removed": removed})
    if progress_event:
        progress(f"Moonlight pairing is ready over {('FRITZ!Box WireGuard' if ubuntu_network_mode(job) == 'fritz-wireguard' else 'Tailscale')} at {address}; Sunshine client certificates are deduplicated ({after_count} unique, {removed} removed).",
                 event_stage, ubuntu_tailscale=(ubuntu_network_mode(job) == "tailscale"),
                 ubuntu_network_mode=ubuntu_network_mode(job), ubuntu_setup=state.get("ubuntu_setup"))
    return {"address": address, "duplicates_removed": removed}


def error_details(error):
    def as_text(value):
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(value or "")

    if isinstance(error, sp.CalledProcessError):
        parts = [f"exit code {error.returncode}"]
        stdout = as_text(error.stdout or error.output).strip()
        stderr = as_text(error.stderr).strip()
        if stderr:
            parts.append("stderr: " + stderr[-1800:])
        if stdout:
            parts.append("stdout: " + stdout[-1200:])
        return " | ".join(parts)
    if isinstance(error, sp.TimeoutExpired):
        parts = [f"timed out after {error.timeout} seconds"]
        stderr = as_text(error.stderr).strip()
        stdout = as_text(error.stdout or error.output).strip()
        if stderr:
            parts.append("stderr: " + stderr[-1200:])
        if stdout:
            parts.append("stdout: " + stdout[-800:])
        return " | ".join(parts)
    return str(error)


def review_cpu_count(job, count, guest_os):
    advertised = job.get("vcpus")
    if advertised is None or count == round(float(advertised)):
        return True
    previous = job.get("cpu_review", {})
    if previous.get("count") == count and previous.get("advertised") == advertised:
        if previous.get("decision") == "continue":
            return True
    else:
        warning = (f"CPU difference: Vast advertised {float(advertised):g} effective vCPUs; "
                   f"the {guest_os} guest sees {count}.")
        job["cpu_review"] = dict(deadline=time.time() + 1800, warning=warning,
                                 count=count, advertised=advertised)
        write(job_path, job)
    return resolve_cpu_mismatch(job)


def resolve_cpu_mismatch(job):
    pending = job["cpu_review"]
    deadline = pending["deadline"]
    warning = pending["warning"]
    progress(warning + " Choose whether to continue or delete the rental.", "cpu-review",
             cpu_deadline=datetime.fromtimestamp(deadline, timezone.utc).isoformat())
    while True:
        with lock:
            pending = read(job_path)["cpu_review"]
            decision = pending.get("decision")
            if decision or time.time() >= deadline:
                if decision == "continue":
                    job["cpu_review"] = pending
                    progress("CPU difference accepted. Continuing deployment.")
                    return True
                reason = "Deletion requested." if decision == "delete" else "No decision within 30 minutes."
                data = read(offer_comments_path)
                entries = data.setdefault("comments", [])
                instance = int(job["id"])
                if not any(item.get("source") == "cpu-mismatch" and
                           item.get("instance_id") == instance for item in entries):
                    entries.append(dict(source="cpu-mismatch", instance_id=instance,
                                        machine_id=job.get("machine"), host_id=job.get("host_id"),
                                        offer_id=job.get("offer_id"), updated_at=pref.now(),
                                        comment=f"{warning} Instance {instance}. {reason}"))
                    write(offer_comments_path, data)
                break
        time.sleep(1)
    auto_destroy_unsuitable_cpu_instance(job, None, reason)
    return False


def deploy(job):
    try:
        target_os = job.get("os_target") or g.cfg.get("deployment_os", "windows11")
        if target_os not in ("windows11", "windows-server-2025", "ubuntu-26.10"):
            raise ValueError("Unsupported deployment operating system.")
        if job.get("cpu_review") and job["cpu_review"].get("decision") != "continue":
            if not resolve_cpu_mismatch(job):
                return
        network_mode = ubuntu_network_mode(job) if target_os == "ubuntu-26.10" else "tailscale"
        progress(f"Waiting for instance {job['id']} and SSH.")
        host, port, path, fingerprint, udp_host_port = wait_for(lambda: find_guest(job), 20)
        pref.update(job["id"], udp_requested=True, udp_host_port=udp_host_port)
        progress("Checking that the Linux SSH endpoint is a full KVM guest with working systemd.")
        environment = linux_environment_preflight(host, port, path)
        pref.update(job["id"], linux_environment_preflight=environment)
        save_host_observation(record_host_preflight, job.get("host_id"), job["id"], active_run,
                              None, None, environment)
        summary = (f"VM={environment['vm']}; container={environment['container']}; "
                   f"PID 1={environment['pid1']}; systemd={environment['systemd_state']}")
        progress(f"Linux runtime preflight: {summary}.")
        if not environment["compatible"]:
            raise RuntimeError(
                "SSH reached the KVM image's outer Docker container instead of its Ubuntu guest. "
                "This indicates that image startup or port forwarding did not expose the guest; "
                "it does not by itself prove that the host lacks KVM support. "
                "No Tailscale packages were installed and the disk was not changed. "
                f"Detected: {summary}."
            )
        if target_os == "windows11":
            progress("Checking the Linux guest's CPU socket/core/thread layout before changing its disk.")
        else:
            progress("Recording the Linux CPU topology for diagnostics; this OS selection does not reject the layout.")
        topology = linux_cpu_topology(host, port, path)
        topology["vast_advertised_vcpus"] = job.get("vcpus")
        pref.update(job["id"], linux_preflight=topology)
        save_host_observation(record_host_preflight, job.get("host_id"), job["id"], active_run, topology)
        count = topology["cpu_count"]
        sockets = topology["sockets"]
        cores = topology["cores_per_socket"]
        threads = topology["threads_per_core"]
        progress(f"Linux CPU preflight: {count} logical CPUs; {sockets} sockets × {cores} cores × {threads} threads.")
        if target_os == "windows11":
            if sockets >= 4 and cores == 1:
                record_cpu_topology_unsuitable(job, topology)
                pref.update(job["id"], cpu_topology_unsuitable=True)
                auto_destroy_unsuitable_cpu_instance(job, topology)
                return
        elif target_os == "windows-server-2025":
            pref.update(job["id"], server2025_cpu_topology_accepted=True)
        else:
            pref.update(job["id"], ubuntu_cpu_topology_accepted=True)

        if not review_cpu_count(job, count, "Linux"):
            return

        if network_mode == "tailscale":
            progress("Checking outbound UDP and Vast's UDP 41641 mapping from Linux.")
            network = tailscale_linux_preflight(host, port, path, udp_host_port)
        else:
            network = {"udp_outbound": None, "vast_udp_mapped": bool(udp_host_port),
                       "vast_udp_host_port": udp_host_port,
                       "assessment": "Tailscale preflight skipped; the selected FRITZ!Box WireGuard profile is checked before rental and installed after Ubuntu."}
        pref.update(job["id"], tailscale_preflight=network)
        save_host_observation(record_host_preflight, job.get("host_id"), job["id"], active_run, topology, network)
        if network_mode == "tailscale":
            progress(f"Tailscale preflight: {network['assessment']}. UDP outbound: {network['udp_outbound']}; "
                     f"Vast UDP mapping: {udp_host_port or 'none'}.")
        else:
            progress("FRITZ!Box WireGuard selected. Its split-tunnel profile will be applied after the fresh Ubuntu install.")
        if target_os == "ubuntu-26.10":
            progress("Linux CPU topology is recorded for diagnostics; the Windows-only socket rejection is skipped for Ubuntu.")
            host, port, path, fingerprint, udp_host_port = stage_ubuntu_26_10(
                job, host, port, path, fingerprint)
            login_path = ubuntu_setup_script(job, host, port, path)
            progress("Configuring the Sunshine Web UI and its login.")
            sunshine_password = configure_ubuntu_sunshine(job["id"], host, port, path)
            transport_name = "Tailscale" if network_mode == "tailscale" else "FRITZ!Box WireGuard"
            progress(f"Ubuntu desktop, NVIDIA, {transport_name} and Sunshine are configured; rebooting to load the NVIDIA driver and start the virtual display.")
            linux_command(host, port, path,
                          "(sleep 2; systemctl reboot --no-wall || reboot -f) >/dev/null 2>&1 &\n",
                          timeout=15, check=False)
            job["ssh_pin_phase"] = f"ubuntu-run-{active_run}"
            write(job_path, job)

            xfce_wait_started = None

            def wait_ubuntu_services():
                nonlocal xfce_wait_started
                endpoint = find_guest(job)
                if not endpoint:
                    return None
                test_host, test_port, test_path, _, _ = endpoint
                check_result = verify_ubuntu_setup(test_host, test_port, test_path)
                if check_result.returncode == 0:
                    values = dict(line.split("=", 1) for line in check_result.stdout.splitlines()
                                  if "=" in line)
                    if values.get("XDG_CONFIG_WRITABLE") != "active":
                        raise RuntimeError(
                            "The Ubuntu desktop account cannot write /home/vast/.config. "
                            "Xfce and Sunshine will not start correctly; inspect ownership and setup logs."
                        )
                    desktop_login_ready = (values.get("DISPLAY_MANAGER") == "active" and
                                           values.get("SESSION_TYPE") == "x11" and
                                           values.get("SUNSHINE_PROCESS") == "active")
                    if desktop_login_ready and values.get("XFCE_SESSION") != "active":
                        if xfce_wait_started is None:
                            xfce_wait_started = time.monotonic()
                        elif time.monotonic() - xfce_wait_started > 90:
                            raise RuntimeError(
                                "LightDM and Sunshine are running, but the Xfce desktop session "
                                "did not finish starting. Check xfconfd and /home/vast/.config ownership."
                            )
                    else:
                        xfce_wait_started = None
                    transport_ready = (values.get("TAILSCALED") == "active" if network_mode == "tailscale"
                                       else values.get("WIREGUARD") == "active" and
                                       values.get("WIREGUARD_IPV4") == job.get("wireguard_guest_ip"))
                    if (values.get("NVIDIA") and transport_ready and
                            values.get("DISPLAY_MANAGER") == "active" and
                            values.get("SESSION_TYPE") == "x11" and
                            values.get("XFCONF_DAEMON") == "active" and
                            values.get("XFCE_SESSION") == "active" and
                            values.get("VIRTUAL_DISPLAY") == "1920x1080@60" and
                            values.get("SUNSHINE_PROCESS") == "active" and
                            values.get("SUNSHINE_H264_NVENC") == "active" and
                            values.get("SUNSHINE_HEVC_NVENC") == "active" and
                            values.get("AUDIO_MONITOR") == "available" and
                            values.get("SUNSHINE_UI") in ("200", "401") and
                            ubuntu_sunshine_login_works(test_host, test_port, test_path, sunshine_password)):
                        return endpoint, values
                return None

            endpoint, values = wait_for(wait_ubuntu_services, 15)
            host, port, path, fingerprint, udp_host_port = endpoint
            pref.update(job["id"], ubuntu_setup=values, linux_login_file=str(login_path.relative_to(g.ROOT)))
            progress(f"Sunshine Web UI login · Username: vast · Password: {sunshine_password}")
            if network_mode == "tailscale":
                progress("Requesting a Tailscale sign-in link from the Ubuntu guest.")
                try:
                    network_message, status, link = ubuntu_tailscale_login(host, port, path)
                except (OSError, RuntimeError, sp.SubprocessError):
                    network_message = "Tailscale sign-in is pending. Use Check Tailscale sign-in to try again."
                    status, link = "awaiting_tailscale", None
                address = values.get("TAILSCALE_IPV4", "")
            else:
                network_message = (f"FRITZ!Box WireGuard is active at {job['wireguard_guest_ip']}; "
                                   "this profile routes the home LAN and leaves Vast internet/SSH unchanged.")
                status, link = "ready", None
                address = job["wireguard_guest_ip"]
            pair_message = ""
            if network_mode == "fritz-wireguard" and job.get("pair"):
                try:
                    pair_ubuntu_moonlight(job["id"], require_done=False, progress_event=True)
                    pair_message = " Moonlight was paired from this computer."
                except (OSError, RuntimeError, TimeoutError, ValueError, sp.SubprocessError) as exc:
                    pair_message = (f" Automatic Moonlight pairing did not finish ({type(exc).__name__}); "
                                    "use Pair Moonlight in the Wizard to retry.")
            message = ("Ubuntu 26.10 desktop is ready. "
                       f"Desktop login: vast (password saved in {login_path.relative_to(g.ROOT)}). "
                       "The X11 virtual display is verified at 1920×1080; Sunshine and NVIDIA NVENC are active. "
                       "The PipeWire audio monitor is available. "
                       f"Sunshine's Web UI is available on port 47990 at {address}. "
                       f"{network_message}{pair_message}")
            pref.update(job["id"], status=status, finished=pref.now(), network_mode=network_mode,
                        ubuntu_setup=values, login_file=str(login_path.relative_to(g.ROOT)))
            progress(message, "done", link=link, ubuntu_tailscale=(network_mode == "tailscale"),
                     ubuntu_network_mode=network_mode, ubuntu_setup=values)
            return
        progress(f"Linux SSH key was captured and pinned automatically ({fingerprint}). Preparing Windows.")
        answers = iter([host, str(port), f"ERASE {host}:{port}", "y"])
        g.install(lambda _: next(answers), path, target=target_os)
        job["windows_ssh"] = {"host": host, "port": port, "known_hosts": g.cfg["known_hosts"]}
        write(job_path, job)
        finish_windows_install(job)
    except Exception as exc:
        pref.update(job["id"], status="error", finished=pref.now())
        # Process arguments and guest output may contain private information.
        detail = error_details(exc)
        for secret in (g.cfg.get("vast_api_key", ""), read(storage_path).get("Password", "")):
            if secret:
                detail = detail.replace(secret, "[redacted]")
        detail = detail.replace("\r", " ").replace("\n", " | ")[:3500]
        progress(f"{state['message']} — {type(exc).__name__}: {detail}. Check instance {job['id']} "
                 "in Vast. Charges continue. Do not book again.", "error")


def rent(data):
    global active_instance, active_started, active_run, state
    if state.get("stage") in ("working", "verify", "cpu-review"):
        raise ValueError("A deployment is already running. Wait for it to finish first.")
    if data.get("revision") != revision:
        raise ValueError("Search again before booking.")
    os_target = data.get("os_target", g.cfg.get("deployment_os", "windows11"))
    if os_target not in ("windows11", "windows-server-2025", "ubuntu-26.10"):
        raise ValueError("Choose Windows 11, Windows Server 2025, or Ubuntu 26.10 before renting.")
    network_mode = network_mode_for(os_target, data)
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
    if not all(ssh_tool(tool) for tool in ("ssh", "ssh-keyscan", "ssh-keygen", "scp")):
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
    active_started = None
    state = {"stage": "idle", "message": "", "since": None, "events": []}
    # The KVM image boots its Ubuntu guest from its own ENTRYPOINT
    # (/root/kaalia-vm-supervisor). Vast's ssh_direct runtype replaces that
    # ENTRYPOINT with generic container SSH startup, so SSH lands in Docker.
    # Preserve the image ENTRYPOINT and explicitly forward SSH and Tailscale UDP
    # through the KVM supervisor to the guest. In args mode, pass the matching
    # account SSH key explicitly so the supervisor can add it to the guest.
    # The offer search already requires vms_enabled; do not use Vast's separate
    # vm=true create flag for this image.
    guest_ssh_key = registered_guest_ssh_key()
    payload = dict(client_id="me", image="docker.io/vastai/kvm:ubuntu_terminal",
                   runtype="args", args_str="", disk=g.cfg["disk"],
                   label={"ubuntu-26.10": "Ubuntu Gaming",
                          "windows-server-2025": "Windows Server 2025 Gaming"}.get(os_target, "Windows Gaming"),
                   target_state="running",
                   env={"-p 22:22": "1", "-p 41641:41641/udp": "1",
                        "SSH_PUBLIC_KEY": guest_ssh_key})
    progress("Submitting the rental request. Do not retry until Vast confirms the result.")
    result = vast("PUT", f"asks/{selected['id']}/", json=payload)
    if not result.get("success") or not result.get("new_contract"):
        detail = result.get("msg") or result.get("error") or result.get("message") or "Vast did not confirm the reservation."
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("error") or "Vast did not confirm the reservation."
        detail = str(detail).replace(g.cfg["vast_api_key"], "[redacted]")[:300]
        raise ValueError(f"Vast declined offer {selected['id']}: {detail}")
    job = dict(id=int(result["new_contract"]), machine=int(selected["machine_id"]),
               host_id=selected.get("host_id"), offer_id=int(selected["id"]),
               vcpus=selected.get("cpu_cores_effective"),
               smb=data["smb"], pair=data["pair"], kvm_guest_required=True,
               os_target=os_target, network_mode=network_mode,
               timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"])
    if g.CONFIG.exists():
        write(g.PRIVATE / f"before-{job['id']}.json", read(g.CONFIG))
    write(job_path, job)
    started = pref.now()
    pref.update(job["id"], started=started, hardware=selected, disk=g.cfg["disk"],
                status="booked", comment=data.get("comment", "")[:2000],
                kvm_guest_required=True,
                create_config={"image": "docker.io/vastai/kvm:ubuntu_terminal",
                               "runtype": "args", "args_str": "",
                               "target_state": "running",
                               "ports": ["22/tcp", "41641/udp"],
                               "guest_ssh_key_injected": True,
                               "template_hash_id": None},
                timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"], os_target=os_target,
                network_mode=network_mode)
    active_instance = job["id"]
    active_started = started
    active_run = 1
    state = {"stage": "idle", "message": "", "since": None, "events": []}
    pref.update(job["id"], run_number=1, run_started=started, runs=[])
    start_deployment_log(job["id"], started, selected)
    progress(f"Booked instance {job['id']} with the KVM entrypoint preserved, registered SSH key passed to the guest, and guest SSH/Tailscale UDP forwarded.")
    threading.Thread(target=deploy, args=(job,), daemon=True).start()
    return state


def prepare_storage(data):
    if not data.get("smb"):
        return
    if not (shutil.which("powershell") or shutil.which("pwsh")):
        raise ValueError("Install PowerShell for SMB setup.")
    old = read(storage_path)
    share = data.get("share", "").strip()
    user = data.get("user", "").strip()
    password = data.get("password", "")
    if not password and (share, user) == (old.get("Share"), old.get("Username")):
        password = old.get("Password")
    if not re.fullmatch(r"\\\\[^\\]+\\.+", share) or not user or not password:
        raise ValueError("Enter a UNC share, username and password. Changed shares require a password.")
    if data.get("vhdx") and not re.fullmatch(r"H:\\.+\.vhdx", data.get("path", ""), re.I):
        raise ValueError("Expected H:\\path\\disk.vhdx")
    write(storage_path, dict(Share=share, Username=user, Password=password,
                             Vhdx=data.get("path", ""), MountVhdx=bool(data.get("vhdx"))))


def reuse_instance(data):
    global active_instance, active_started, state
    instance = int(data.get("id", 0))
    if state.get("stage") in ("working", "verify", "cpu-review"):
        raise ValueError("A deployment is already running. Wait for it to finish first.")
    if data.get("confirmation") != f"DEPLOY {instance}":
        raise ValueError(f"Type DEPLOY {instance} to confirm this existing rental.")
    os_target = data.get("os_target", g.cfg.get("deployment_os", "windows11"))
    if os_target not in ("windows11", "windows-server-2025", "ubuntu-26.10"):
        raise ValueError("Choose Windows 11, Windows Server 2025, or Ubuntu 26.10 before deploying.")
    network_mode = network_mode_for(os_target, data)
    current = next((item for item in list_instances() if int(item.get("id", -1)) == instance), None)
    if not current:
        raise ValueError(f"Instance {instance} is no longer present in your Vast account.")
    if current.get("actual_status") != "running":
        raise ValueError("This instance is not running. Start it in Vast first; compute charges resume when it starts.")
    image = str(current.get("image_uuid") or current.get("image_name") or "").lower()
    if not ("vastai/kvm" in image or re.search(r"(?:^|/)kvm(?:[:/@]|$)", image)):
        raise ValueError("The API does not identify this instance as a Vast KVM image. Deployment is blocked to protect its disk.")
    ports = current.get("ports") or {}
    ssh_ports = ports.get("22/tcp") or []
    if not ssh_ports or not current.get("public_ipaddr"):
        raise ValueError("This KVM instance has no directly mapped SSH port. Add a TCP 22 mapping in Vast first.")
    if not all(ssh_tool(tool) for tool in ("ssh", "ssh-keyscan", "ssh-keygen", "scp")):
        raise ValueError("Install OpenSSH first.")
    if data.get("pair") and not shutil.which(g.cfg["moonlight"]):
        raise ValueError("Set the Moonlight executable path in private/config.json.")
    prepare_storage(data)
    hardware = instance_summary(current) | {"offer_id": None}
    if not any(record.get("instance") == instance for record in pref.records()):
        pref.update(instance, started=pref.now(), hardware=hardware, disk=current.get("disk_space"),
                    status="rented", comment="", timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"])
    job = {"id": instance, "machine": int(current["machine_id"]), "host_id": current.get("host_id"),
           "vcpus": current.get("cpu_cores_effective"), "smb": bool(data.get("smb")),
           "pair": bool(data.get("pair")), "existing": True, "os_target": os_target,
           "network_mode": network_mode,
           "timezone": g.cfg["timezone"], "keyboard": g.cfg["keyboard"]}
    write(job_path, job)
    begin_existing_run(instance, hardware, data)
    threading.Thread(target=deploy, args=(job,), daemon=True).start()
    return state


def destroy_instance(action, data):
    global state
    instance = int(data.get("id") or state.get("instance") or 0)
    if not instance:
        raise ValueError("No instance ID was provided.")
    if action == "delete-instance":
        if state.get("stage") != "error" or state.get("instance") != instance:
            raise ValueError("Only the failed deployment instance can be deleted here.")
        phrase = f"DELETE {instance}"
    else:
        phrase = f"DESTROY {instance}"
    if data.get("confirmation") != phrase:
        raise ValueError(f"Type {phrase} to permanently destroy this instance.")
    if active_instance == instance and state.get("stage") in ("working", "verify", "cpu-review"):
        raise ValueError("Wait for this deployment to finish before destroying its instance.")
    current = next((item for item in list_instances() if int(item.get("id", -1)) == instance), None)
    if not current:
        raise ValueError("Vast no longer lists this instance; no delete request was sent.")
    result = vast("DELETE", f"instances/{instance}/")
    if not result.get("success"):
        raise ValueError("Vast did not confirm instance deletion. Check the Vast instance list.")
    finished = pref.now()
    event = {"time": finished, "stage": "destroyed",
             "message": f"Instance {instance} was permanently deleted through the Wizard."}
    record = next((entry for entry in pref.records() if entry.get("instance") == instance), None)
    if record:
        events = [*record.get("events", []), event]
        pref.update(instance, status="destroyed", finished=finished, events=events)
        append_deployment_log(instance, record.get("run_started") or record.get("started") or finished,
                              event, record.get("run_number", 1))
    if state.get("instance") == instance:
        state = {"stage": "destroyed", "message": event["message"], "since": finished,
                 "events": [*(record or {}).get("events", []), event], "instance": instance}
    return {"ok": True, "instance": instance}


@app.post("/api/<action>")
def api(action):
    global revision, state
    data = request.get_json()
    if action == "status":
        return state
    with lock:
        try:
            if action == "cpu-decision":
                job = read(job_path)
                pending = job.get("cpu_review", {})
                if (state.get("stage") != "cpu-review" or int(data["id"]) != active_instance or
                        job.get("id") != active_instance or pending.get("decision") or
                        time.time() >= pending.get("deadline", 0)):
                    raise ValueError("This CPU review has already ended.")
                if data.get("decision") not in ("continue", "delete"):
                    raise ValueError("Choose continue or delete.")
                pending["decision"] = data["decision"]
                write(job_path, job)
                return {"ok": True}
            if action == "instances":
                history = {str(record["instance"]): record for record in pref.records()}
                rows = []
                for item in list_instances():
                    record = history.get(str(item.get("id")), {})
                    rows.append(instance_summary(item, record) | {
                        "comment": record.get("comment", ""),
                        "private_comments": offer_comments_for(rental_comment_scope(item, record)),
                    })
                rows.sort(key=lambda item: int(item.get("id") or 0), reverse=True)
                return {"instances": rows}
            if action in ("rental-comment", "edit-rental-related-comment"):
                instance = int(data["id"])
                item = next((row for row in list_instances() if str(row.get("id")) == str(instance)), None)
                if item is None:
                    raise ValueError("This rental is no longer available. Refresh current rentals.")
                record = next((row for row in pref.records() if row["instance"] == instance), {})
                comment = data.get("comment", "")
                if not isinstance(comment, str) or len(comment) > 10000:
                    raise ValueError("Comments must be text with at most 10,000 characters.")
                if action == "rental-comment":
                    if record:
                        pref.update(instance, comment=comment)
                    elif comment.strip():
                        scope = rental_comment_scope(item, record)
                        hardware = instance_summary(item)
                        hardware["offer_id"] = scope["id"]
                        pref.update(instance, started=pref.now(), status="rented",
                                    hardware=hardware, comment=comment)
                    return {"history": pref.records()}
                scope = rental_comment_scope(item, record)
                return {"private_comments": save_previous_offer_comment(
                    scope, data.get("reference"), comment, delete=data.get("delete") is True)}
            if action == "ubuntu-tailscale":
                return refresh_ubuntu_tailscale(int(data["id"]))
            if action == "ubuntu-pair":
                result = pair_ubuntu_moonlight(int(data["id"]))
                history = next((entry for entry in pref.records() if entry.get("instance") == int(data["id"])), {})
                state.update(stage="done", ubuntu_setup=history.get("ubuntu_setup"),
                             ubuntu_network_mode=history.get("network_mode", "tailscale"),
                             ubuntu_tailscale=history.get("network_mode", "tailscale") == "tailscale")
                return {"ok": True, **result}
            if action == "reuse-instance":
                return reuse_instance(data)
            if action == "windows-reboot":
                return start_windows_reboot(data)
            if action in ("delete-instance", "destroy-instance"):
                return destroy_instance(action, data)
            if action == "init":
                st = read(storage_path)
                try:
                    normalized_wireguard_profile()
                    wireguard_available = True
                except (OSError, ValueError):
                    wireguard_available = False
                network_mode = g.cfg.get("ubuntu_network_mode", "tailscale")
                if network_mode == "fritz-wireguard" and not wireguard_available:
                    network_mode = "tailscale"
                return dict(stage=state.get("stage"), history=pref.records(), zones=list(pref.ZONES), layouts=list(pref.KEYS),
                            timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"], key=bool(g.cfg["vast_api_key"]), key_preview=(g.cfg["vast_api_key"][:2] + "*" * max(4, len(g.cfg["vast_api_key"])-4) + g.cfg["vast_api_key"][-2:] if len(g.cfg["vast_api_key"]) >= 4 else "****"), fields={k:g.cfg[k] for k in g.FIELDS},
                            os_target=g.cfg.get("deployment_os", "windows11"),
                            network_mode=network_mode, wireguard_available=wireguard_available,
                            europe_only=bool(g.cfg.get("europe_only", False)),
                            share=st.get("Share", ""), user=st.get("Username", ""),
                            path=st.get("Vhdx", ""), saved=bool(st.get("Password")),
                            vhdx=st.get("MountVhdx", True))
            if action == "offer-comment":
                if data.get("revision") != revision:
                    raise ValueError("Search again before saving this offer comment.")
                offer_id = int(data["id"])
                row = catalog.get(offer_id)
                if not row:
                    raise ValueError("This offer is no longer in the current search.")
                comment = data.get("comment", "")
                if not isinstance(comment, str) or len(comment) > 10000:
                    raise ValueError("Offer comments must be text with at most 10,000 characters.")
                save_offer_comment(row, comment.strip())
                row["private_comments"] = offer_comments_for(row)
                return {"ok": True, "private_comments": row["private_comments"]}
            if action == "edit-previous-comment":
                if data.get("revision") != revision:
                    raise ValueError("Search again before editing this comment.")
                offer_id = int(data["id"])
                row = catalog.get(offer_id)
                if not row:
                    raise ValueError("This offer is no longer in the current search.")
                row["private_comments"] = save_previous_offer_comment(
                    row, data.get("reference"), data.get("comment", ""), delete=data.get("delete") is True)
                return {"ok": True, "private_comments": row["private_comments"]}
            if state["stage"] in ("verify", "working", "cpu-review"):
                return state
            if action == "comment":
                comment = data.get("comment", "")
                if not isinstance(comment, str) or len(comment) > 10000:
                    raise ValueError("Comments must be text with at most 10,000 characters.")
                pref.update(int(data["instance"]), comment=comment)
                return {"history":pref.records()}
            if action == "preferences":
                if data["timezone"] not in pref.ZONES or data["keyboard"] not in pref.KEYS:
                    raise ValueError("Invalid regional settings.")
                os_target = data.get("os_target", g.cfg.get("deployment_os", "windows11"))
                if os_target not in ("windows11", "windows-server-2025", "ubuntu-26.10"):
                    raise ValueError("Invalid operating system selection.")
                network_mode = network_mode_for(os_target, data)
                g.cfg.update(timezone=data["timezone"], keyboard=data["keyboard"],
                             deployment_os=os_target, ubuntu_network_mode=network_mode)
                g.save()
                return {"ok":True}
            if action == "search":
                catalog.clear()
                if data.get("key"):
                    g.cfg["vast_api_key"] = data["key"].strip()
                for key in g.FIELDS:
                    value = int(data[key])
                    if not (100 if key == "disk" else 0) <= value <= 1000000:
                        raise ValueError("Invalid filter.")
                    g.cfg[key] = value
                europe_only = data.get("europe_only", g.cfg.get("europe_only", False))
                if not isinstance(europe_only, bool):
                    raise ValueError("Europe-only must be a true/false setting.")
                g.cfg["europe_only"] = europe_only
                rows = g.offers(g.cfg)
                g.save()
                eligible = [r for r in rows if check_offer(r)]
                offer_counts, rental_counts, rentals_available = host_search_counts(eligible)
                catalog.update({r["id"]:quote(r) | {
                                    "private_comments": offer_comments_for(r),
                                    "host_offer_count": offer_counts.get(str(r.get("host_id")), 0),
                                    "host_account_rental_count": (rental_counts.get(str(r.get("host_id")), 0)
                                                                   if rentals_available else None)}
                                for r in eligible})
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
        except (ValueError, KeyError, OSError, RuntimeError, TimeoutError, sp.SubprocessError) as exc:
            if action == "rent" and state["stage"] == "working" and active_instance is None:
                progress(f"Rental was not confirmed: {exc}", "error")
            if action == "delete-instance":
                return {"error": str(exc)}, 400
            return {"error":str(exc)}, 400


if __name__ == "__main__":
    from werkzeug.serving import make_server
    g.PRIVATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        current_link = existing_wizard_link()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        raise SystemExit(1)
    if current_link:
        print("Wizard is already running. Opening its existing private link:", current_link, flush=True)
        webbrowser.open(current_link)
        raise SystemExit(0)
    init()
    server = make_server("127.0.0.1", 8765, app, threaded=True)
    url = root + "/#" + token
    write(session_path, {"url": url, "pid": os.getpid()})
    print("Private local link:", url, flush=True)
    try:
        webbrowser.open(url)
        server.serve_forever()
    finally:
        current = read(session_path)
        if current.get("pid") == os.getpid():
            session_path.unlink(missing_ok=True)
