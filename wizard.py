"""Local-only Windows gaming wizard. Start with python wizard.py."""
import base64
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess as sp
import sys
import threading
import time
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
        if record and record.get("status") == "error":
            events = record.get("events", [])
            last = events[-1] if events else {}
            state = {"stage": "error", "message": last.get("message", f"Deployment {instance} failed."),
                     "since": last.get("time"), "events": events, "instance": instance}
        elif record and record.get("status") == "destroyed":
            events = record.get("events", [])
            last = events[-1] if events else {}
            state = {"stage": "destroyed", "message": last.get("message", f"Instance {instance} was destroyed."),
                     "since": last.get("time"), "events": events, "instance": instance}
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


def instance_summary(item):
    keys = ("id", "actual_status", "machine_id", "host_id", "gpu_name", "gpu_ram", "cpu_name",
            "cpu_cores", "cpu_cores_effective", "cpu_ram", "disk_space", "dph_base",
            "storage_cost", "storage_total_cost", "inet_down_cost", "inet_up_cost", "dph_total",
            "inet_down", "inet_up", "public_ipaddr", "ports", "label", "image_uuid", "geolocation")
    return {key: item.get(key) for key in keys}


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
    timestamp = ("≈ " if event.get("approximate") else "") + event["time"]
    with path.open("a", encoding="utf-8", newline="\n") as log:
        log.write(f"{timestamp} | {elapsed} | {event['stage'].upper()} | {message}\n")


def start_deployment_log(instance, started, hardware, run=1):
    path = deployment_log_path(instance, run)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as log:
        log.write(f"Windows on Vast deployment {instance} · run {run}\n")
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
                timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"])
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


def save_previous_offer_comment(row, reference, text):
    """Edit one displayed machine/host comment without replacing its source data."""
    if not isinstance(reference, dict) or not reference.get("source"):
        raise ValueError("The previous comment reference is missing its source.")
    if not isinstance(text, str) or len(text) > 10000:
        raise ValueError("Previous comments must be text with at most 10,000 characters.")
    identity_fields = ("offer_id", "machine_id", "host_id", "instance_id", "run")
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
        str(entry.get("offer_id")) == str(row.get("id")) or
        (entry.get("machine_id") is not None and
         str(entry["machine_id"]) == str(row.get("machine_id"))) or
        (entry.get("host_id") is not None and
         str(entry["host_id"]) == str(row.get("host_id")))
    )
    if not belongs_to_offer:
        raise ValueError("That comment does not belong to this offer, machine or host.")
    now = pref.now()
    if entry.get("source") == "user-offer":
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


def find_guest(job):
    item = vast("GET", f"instances/{job['id']}/")["instances"]
    if int(item["machine_id"]) != job["machine"]:
        raise ValueError("Unexpected machine ID.")
    all_ports = item.get("ports") or {}
    ports = all_ports.get("22/tcp")
    if item["actual_status"] != "running" or not ports:
        # A newly rented contract can occasionally be returned stopped despite
        # requesting a running initial state. Start it once, then keep polling.
        if (not job.get("existing") and item.get("intended_status") == "stopped" and
                not job.get("start_requested")):
            result = vast("PUT", f"instances/{job['id']}/", json={"state": "running"})
            if not result.get("success"):
                raise RuntimeError(f"Vast could not start newly rented instance {job['id']}.")
            job["start_requested"] = True
            write(job_path, job)
            progress("Vast returned the new rental stopped; requested its start and am waiting for SSH.")
        return
    udp = all_ports.get("41641/udp") or []
    udp_host_port = int(udp[0]["HostPort"]) if udp else None
    host = str(ipaddress.IPv4Address(item["public_ipaddr"]))
    port = int(ports[0]["HostPort"])
    path = g.PRIVATE / f"linux-{job['id']}.hosts"
    fingerprint = capture_host_key(host, port, path)
    if not fingerprint:
        return
    return host, port, path, fingerprint, udp_host_port


def auto_destroy_unsuitable_cpu_instance(job, topology):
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

    sockets = int(topology["sockets"])
    cores = int(topology["cores_per_socket"])
    message = (
        f"Unsafe CPU layout ({sockets} sockets × {cores} core per socket); "
        f"automatically deleting instance {instance} as configured."
    )
    progress(message)
    result = vast("DELETE", f"instances/{instance}/")
    if not result.get("success"):
        raise RuntimeError(
            f"Vast did not confirm automatic deletion of instance {instance}; "
            "check the instance immediately because charges may continue."
        )

    finished = pref.now()
    event = {"time": finished, "stage": "destroyed",
             "message": f"Instance {instance} was automatically deleted because its CPU layout was unsuitable."}
    record = next((entry for entry in pref.records()
                   if int(entry.get("instance", -1)) == instance), None)
    events = [*((record or {}).get("events", [])), event]
    if record:
        pref.update(instance, status="destroyed", finished=finished, events=events,
                    cpu_topology_unsuitable=True)
        append_deployment_log(instance, record.get("run_started") or record.get("started") or finished,
                              event, record.get("run_number", 1))
    state = {"stage": "destroyed", "message": event["message"], "since": finished,
             "events": events, "instance": instance}
    active_instance = None


def capture_host_key(host, port, path):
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
            "-oUserKnownHostsFile=" + temporary.as_posix(), "-oGlobalKnownHostsFile=NUL",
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
    temporary.replace(path)
    return fingerprint


def linux_command(host, port, known_hosts, script, timeout=60, check=True):
    remote = [ssh_tool("ssh"), "-oBatchMode=yes", "-oConnectTimeout=12",
              "-oStrictHostKeyChecking=yes", "-oUserKnownHostsFile=" + known_hosts.as_posix(),
              "-p", str(port), "root@" + host, "bash -s"]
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
        progress("Pairing the local Moonlight client with Sunshine.")
        g.pair(auto=True)
    pref.update(job["id"], status="ready", finished=pref.now())
    progress(f"Ready at {ip}. Tailscale route: {tail_route or 'not checked'}. Windows login: private/login-{job['id']}.json. "
             "Use option 5 in gaming.py to stream.", "done")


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


def deploy(job):
    try:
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
        progress("Checking the Linux guest's CPU socket/core/thread layout before changing its disk.")
        topology = linux_cpu_topology(host, port, path)
        topology["vast_advertised_vcpus"] = job.get("vcpus")
        pref.update(job["id"], linux_preflight=topology)
        save_host_observation(record_host_preflight, job.get("host_id"), job["id"], active_run, topology)
        count = topology["cpu_count"]
        sockets = topology["sockets"]
        cores = topology["cores_per_socket"]
        threads = topology["threads_per_core"]
        progress(f"Linux CPU preflight: {count} logical CPUs; {sockets} sockets × {cores} cores × {threads} threads.")
        if sockets >= 4 and cores == 1:
            record_cpu_topology_unsuitable(job, topology)
            pref.update(job["id"], cpu_topology_unsuitable=True)
            auto_destroy_unsuitable_cpu_instance(job, topology)
            return
        advertised = job.get("vcpus")
        if advertised is not None and count < int(round(float(advertised))):
            raise ValueError(f"Linux exposes {count} vCPUs, but Vast advertises {advertised:g}; Windows installation stopped before disk changes.")

        progress("Checking outbound UDP and Vast's UDP 41641 mapping from Linux.")
        network = tailscale_linux_preflight(host, port, path, udp_host_port)
        pref.update(job["id"], tailscale_preflight=network)
        save_host_observation(record_host_preflight, job.get("host_id"), job["id"], active_run, topology, network)
        progress(f"Tailscale preflight: {network['assessment']}. UDP outbound: {network['udp_outbound']}; "
                 f"Vast UDP mapping: {udp_host_port or 'none'}.")
        progress(f"Linux SSH key was captured and pinned automatically ({fingerprint}). Preparing Windows.")
        answers = iter([host, str(port), f"ERASE {host}:{port}", "y"])
        g.install(lambda _: next(answers), path)
        configure(job)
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
                   label="Windows Gaming", target_state="running",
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
               smb=data["smb"], pair=data["pair"], kvm_guest_required=True)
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
                timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"])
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
    if state.get("stage") in ("working", "verify"):
        raise ValueError("A deployment is already running. Wait for it to finish first.")
    if data.get("confirmation") != f"DEPLOY {instance}":
        raise ValueError(f"Type DEPLOY {instance} to confirm this existing rental.")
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
           "pair": bool(data.get("pair")), "existing": True}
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
    if active_instance == instance and state.get("stage") in ("working", "verify"):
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
            if action == "instances":
                rows = [instance_summary(item) for item in list_instances()]
                rows.sort(key=lambda item: int(item.get("id") or 0), reverse=True)
                return {"instances": rows}
            if action == "reuse-instance":
                return reuse_instance(data)
            if action in ("delete-instance", "destroy-instance"):
                return destroy_instance(action, data)
            if action == "init":
                st = read(storage_path)
                return dict(stage=state.get("stage"), history=pref.records(), zones=list(pref.ZONES), layouts=list(pref.KEYS),
                            timezone=g.cfg["timezone"], keyboard=g.cfg["keyboard"], key=bool(g.cfg["vast_api_key"]), key_preview=(g.cfg["vast_api_key"][:2] + "*" * max(4, len(g.cfg["vast_api_key"])-4) + g.cfg["vast_api_key"][-2:] if len(g.cfg["vast_api_key"]) >= 4 else "****"), fields={k:g.cfg[k] for k in g.FIELDS},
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
                    row, data.get("reference"), data.get("comment", ""))
                return {"ok": True, "private_comments": row["private_comments"]}
            if state["stage"] in ("verify", "working"):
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
                g.cfg.update(timezone=data["timezone"], keyboard=data["keyboard"])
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
        except (ValueError, KeyError, OSError) as exc:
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
