"""Run with python -m unittest. No network calls, rentals or guest changes."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import wizard as w


class BookingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        cfg = w.read(w.g.ROOT / "config.example.json")
        self.enterContext(patch.multiple(w.g, PRIVATE=home, CONFIG=home/"config.json",
                                         cfg=cfg, create=True))
        self.enterContext(patch.multiple(w, storage_path=home/"storage.json",
                                         offer_comments_path=home/"offer-comments.json",
                                         job_path=home/"job.json", catalog={}, active_instance=None,
                                         state={"stage":"idle","message":"","events":[]}))
        self.enterContext(patch.object(w.shutil, "which", return_value="test"))
        self.enterContext(patch.object(w, "registered_guest_ssh_key", return_value="ssh-ed25519 test"))
        self.book = self.enterContext(patch.object(w, "vast", return_value={"success":True,"new_contract":45}))
        self.enterContext(patch.object(w.threading, "Thread"))
        self.row = dict(id=42, machine_id=123, num_gpus=1, vms_enabled=True, gpu_name="RTX 5080",
                        gpu_ram=16384, cpu_ram=64000, cpu_cores_effective=12, disk_space=300, direct_port_count=500,
                        inet_down=700, inet_up=300, dph_base=.2, storage_total_cost=.03,
                        dph_total=.23, inet_down_cost=0, inet_up_cost=.01, cpu_name="test", geolocation="SE")
        self.enterContext(patch.object(w.g, "offers", return_value=[self.row]))
        self.client = w.app.test_client()
        self.headers = {"Origin":w.root, "X-Wizard":w.token}
        rev = self.post("search", {k:cfg[k] for k in w.g.FIELDS}).json["revision"]
        self.data = dict(id=42, revision=rev, confirmation="RENT 42", pair=False, smb=False)

    def post(self, action, data):
        return self.client.post("/api/"+action, base_url=w.root, headers=self.headers, json=data)

    def test_paid_request_once(self):
        self.assertEqual(self.post("rent", self.data).status_code, 200)
        self.post("rent", self.data)
        self.book.assert_called_once()
        self.assertEqual(self.book.call_args.kwargs["json"]["disk"], 100)
        self.assertEqual(self.book.call_args.kwargs["json"]["env"], {
            "-p 22:22": "1", "-p 41641:41641/udp": "1", "SSH_PUBLIC_KEY": "ssh-ed25519 test"
        })
        self.assertEqual(w.read(w.job_path)["id"], 45)
        self.assertTrue(w.read(w.g.PRIVATE/"history"/"45.json")["events"])

    def test_offer_comment_is_bound_to_machine_and_host(self):
        w.write(w.offer_comments_path, {"comments":[{
            "offer_id":67903871,"machine_id":None,"host_id":None,
            "created":"2026-12-27T13:40:00+00:00","comment":"Repeated rental rejection; likely offer/host availability issue, not confirmed."
        }]})
        row = {"id":67903871,"machine_id":456,"host_id":789}
        self.assertEqual(w.offer_comments_for(row)[0]["comment"].startswith("Repeated rental"), True)
        saved = w.read(w.offer_comments_path)["comments"][0]
        self.assertEqual((saved["machine_id"],saved["host_id"]),(456,789))
        self.assertEqual(w.offer_comments_for({"id":999,"machine_id":123,"host_id":789})[0]["offer_id"],67903871)

    def test_price_and_confirmation(self):
        self.assertEqual(self.post("rent", self.data | {"confirmation":""}).status_code, 400)
        self.row["inet_up_cost"] = .5
        self.assertEqual(self.post("rent", self.data).status_code, 400)
        self.book.assert_not_called()

    def test_foreign_origin(self):
        self.headers["Origin"] = "https://example.org"
        self.assertEqual(self.post("rent", self.data).status_code, 403)
        self.book.assert_not_called()

    def test_storage(self):
        data = self.data | dict(smb=True, share=r"\\server\share", user="joe", password="dummy",
                                vhdx=False, path="")
        self.assertEqual(self.post("rent", data).status_code, 200)
        self.assertFalse(w.read(w.storage_path)["MountVhdx"])
        self.assertNotIn("dummy", str(self.book.call_args))

    def test_history_and_matching(self):
        import preferences as pref
        pref.update(45, started=pref.now(), hardware={"machine_id":123,"host_id":9})
        reply = self.post("comment", {"instance":45,"comment":"Low FPS"})
        previous = reply.json["history"]
        self.assertEqual(previous[0]["comment"], "Low FPS")
        self.assertEqual(pref.matches({"machine_id":123,"host_id":17}, previous), [45])
        self.assertEqual(pref.matches({"machine_id":456,"host_id":9}, previous), [45])
        self.assertEqual(pref.matches({"machine_id":456,"host_id":18}, previous), [])
        self.assertEqual(pref.matches({}, previous), [])

    def test_regional_settings(self):
        self.assertEqual(self.post("preferences", dict(timezone="Berlin", keyboard="German (Germany)")).status_code, 200)
        self.assertEqual(w.read(w.g.CONFIG)["timezone"], "Berlin")
        self.assertEqual(self.post("preferences", dict(timezone="unknown", keyboard="invalid")).status_code, 400)

    def test_ubuntu_accepts_many_single_core_sockets(self):
        endpoint = ("127.0.0.1", 22, Path("known_hosts"), "SHA256:test", 41759)
        topology = {"cpu_count": 5, "sockets": 5, "cores_per_socket": 1,
                    "threads_per_core": 1, "vast_advertised_vcpus": 6}
        environment = {"compatible": True, "vm": "kvm", "container": "none",
                       "pid1": "systemd", "systemd_state": "running"}
        network = {"assessment": "UDP is available", "udp_outbound": True}
        verified = "\n".join((
            "UBUNTU=Ubuntu 26.10", "KERNEL=7.3.0-23-generic",
            "NVIDIA=NVIDIA GeForce RTX 3070, 620.73.04", "TAILSCALED=active",
            "DISPLAY_MANAGER=active", "SESSION_TYPE=x11", "XDG_CONFIG_WRITABLE=active",
            "XFCONF_DAEMON=active", "XFCE_SESSION=active", "VIRTUAL_DISPLAY=1920x1080@60",
            "SUNSHINE_PROCESS=active", "SUNSHINE_H264_NVENC=active",
            "SUNSHINE_HEVC_NVENC=active", "AUDIO_MONITOR=available", "SUNSHINE_UI=401", ""))
        login_file = w.g.ROOT / "private" / "linux-login-test.json"

        with patch.object(w, "find_guest", return_value=endpoint), \
             patch.object(w, "wait_for", side_effect=lambda probe, minutes: probe()), \
             patch.object(w, "linux_environment_preflight", return_value=environment), \
             patch.object(w, "linux_cpu_topology", return_value=topology), \
             patch.object(w, "tailscale_linux_preflight", return_value=network), \
             patch.object(w, "save_host_observation"), \
             patch.object(w, "stage_ubuntu_26_10", return_value=endpoint), \
             patch.object(w, "ubuntu_setup_script", return_value=login_file), \
             patch.object(w, "configure_ubuntu_sunshine", return_value="example-password"), \
             patch.object(w, "ubuntu_sunshine_login_works", return_value=True), \
             patch.object(w, "linux_command", return_value=w.sp.CompletedProcess([], 0, "", "")), \
             patch.object(w, "verify_ubuntu_setup", return_value=w.sp.CompletedProcess([], 0, verified, "")), \
             patch.object(w, "ubuntu_tailscale_login", return_value=(
                 "Approve this VM in Tailscale.", "awaiting_tailscale", "https://login.tailscale.com/a/test"
             )), \
             patch.object(w, "auto_destroy_unsuitable_cpu_instance") as destroy, \
             patch.object(w, "progress") as progress, patch.object(w.pref, "update") as update:
            w.active_run = 1
            w.deploy({"id": 77, "machine": 123, "host_id": 456, "vcpus": 6,
                      "os_target": "ubuntu-26.10", "smb": False})

        destroy.assert_not_called()
        self.assertTrue(any(call.kwargs.get("status") == "awaiting_tailscale" for call in update.call_args_list))
        self.assertEqual(progress.call_args.kwargs["link"], "https://login.tailscale.com/a/test")
        self.assertTrue(any("Username: vast · Password: example-password" in call.args[0]
                            for call in progress.call_args_list))

    def test_running_rental_includes_direct_ssh_command(self):
        rental = {"id": 45, "actual_status": "running", "public_ipaddr": "192.0.2.10",
                  "ports": {"22/tcp": [{"HostPort": "28296"}], "41641/udp": [{"HostPort": "28995"}]}}
        with patch.object(w, "list_instances", return_value=[rental]):
            self.assertEqual(self.post("instances", {}).json["instances"][0]["ssh_command"],
                             "ssh -p 28296 root@192.0.2.10")
            rental["actual_status"] = "stopped"
            self.assertNotIn("ssh_command", self.post("instances", {}).json["instances"][0])

    def test_tailscale_login_link_is_recorded_in_the_private_log(self):
        started = w.pref.now()
        w.pref.update(45, started=started, hardware={})
        link = "https://login.tailscale.com/a/test"
        with patch.multiple(w, active_instance=45, active_started=started, active_run=1):
            w.progress("Approve the VM.", "done", link=link)
            self.assertEqual(self.post("status", {}).json["events"][-1]["link"], link)
            self.assertIn(link, w.deployment_log_path(45).read_text(encoding="utf-8"))


class WindowsRebootTests(unittest.TestCase):
    def test_tailscale_path_probe_waits_for_a_real_reachable_route(self):
        with patch.object(w.shutil, "which", return_value="tailscale"), \
             patch.object(w.sp, "run", return_value=type("Result", (), {"returncode": 1})()) as run:
            self.assertFalse(w.tailscale_route_ready("100.64.0.10"))
            run.return_value.returncode = 0
            self.assertTrue(w.tailscale_route_ready("100.64.0.10"))
            self.assertEqual(run.call_args.args[0][-2:], ["--until-direct=false", "100.64.0.10"])

    def test_sunshine_pair_cleanup_removes_whole_conflicting_cert_groups(self):
        records = [("one", "a" * 64), ("other", "b" * 64),
                   ("repeat", "a" * 64), ("third", "c" * 64),
                   ("repeat-again", "a" * 64)]
        self.assertEqual(w.g.sunshine_duplicate_uuids(records),
                         ["one", "repeat", "repeat-again"])

    def test_waits_for_a_new_boot_and_streaming_services(self):
        old_boot = "2026-12-29T22:00:00+00:00"
        new_boot = "2026-12-29T22:15:00+00:00"
        services = {"sshd": "Running", "Tailscale": "Running", "SunshineService": "Running"}

        def health(boot, *, pending=False, sunshine=True):
            return dict(bootTime=boot, setup={"complete": True, "rebootFrom": boot if pending else None},
                        services=services, tailState="Running", sunshineListening=sunshine), "SSH authenticated."

        item = {"actual_status": "running", "public_ipaddr": "192.0.2.1",
                "ports": {"22/tcp": [{"HostPort": "2222"}]}}
        observations = [health(old_boot), health(new_boot, pending=True),
                        health(new_boot, sunshine=False), health(new_boot)]
        with patch.object(w, "vast", return_value={"instances": item}) as vast, \
             patch.object(w, "windows_connection", return_value=["ssh"]), \
             patch.object(w, "probe_windows_boot", side_effect=observations) as probe, \
             patch.object(w, "tailscale_route_ready", return_value=True), \
             patch.object(w, "progress") as progress, patch.object(w.time, "sleep"):
            boot, endpoint = w.wait_for_windows_boot({"id": 8}, 1, previous_boot=old_boot, require_tailnet=True)
        self.assertEqual(boot["bootTime"], new_boot)
        self.assertEqual(endpoint, ("192.0.2.1", 2222))
        self.assertEqual(probe.call_count, 4)
        reports = [call.args[0] for call in progress.call_args_list]
        self.assertIn("Waiting for a new Windows boot", reports[0])
        self.assertIn("Waiting for the Windows NVIDIA reboot", reports[1])
        self.assertIn("Web UI unavailable", reports[2])
        self.assertTrue(all(call.args[0] == "GET" for call in vast.call_args_list))

    def test_timeout_saves_the_last_console_checkpoint(self):
        log = 'Computer is booting, SAC started and initialized.\n\x1b[2JBdsDxe: starting Boot0004 "Windows Boot Manager"\n'
        with TemporaryDirectory() as folder, \
             patch.multiple(w.g, ROOT=Path(folder), PRIVATE=Path(folder) / "private"), \
             patch.object(w, "vast_console_log", return_value=log):
            with self.assertRaisesRegex(w.WindowsBootTimeout, "UEFI started Windows Boot Manager"):
                w.wait_for_windows_boot({"id": 8}, 0)
            saved, = (w.g.PRIVATE / "logs").glob("windows-console-8-*.log")
            self.assertNotIn("\x1b", saved.read_text(encoding="utf-8"))
            with patch.object(w, "vast_console_log", return_value=log + "Loading files...\n"):
                self.assertIn("Windows boot loader reported loading files", w.save_windows_console(8))

    def test_reboot_route_accepts_one_confirmed_request_for_the_displayed_instance(self):
        with TemporaryDirectory() as folder, \
             patch.multiple(w, job_path=Path(folder) / "job.json", active_instance=None,
                            active_started=None, active_run=1,
                            state={"stage": "error", "instance": 8, "windows_reboot": True}), \
             patch.object(w.pref, "records", return_value=[]), \
             patch.object(w, "progress"), patch.object(w.threading, "Thread") as thread:
            w.write(w.job_path, {"id": 8, "windows_ssh": {"host": "192.0.2.1"}})
            headers = {"Origin": w.root, "X-Wizard": w.token}
            with w.app.test_client() as client:
                def reboot(instance, confirmation):
                    return client.post("/api/windows-reboot", base_url=w.root, headers=headers,
                                       json={"id": instance, "confirmation": confirmation})

                self.assertEqual(reboot(9, "REBOOT 9").status_code, 400)
                self.assertEqual(reboot(8, "").status_code, 400)
                thread.assert_not_called()
                self.assertEqual(reboot(8, "REBOOT 8").status_code, 200)
                self.assertEqual(reboot(8, "REBOOT 8").status_code, 400)
                thread.assert_called_once()
                self.assertTrue(w.read(w.job_path)["windows_reboot_requested_at"])


class UbuntuInstallerTests(unittest.TestCase):
    def test_candidate_key_is_saved_only_for_the_expected_guest(self):
        scan = w.sp.CompletedProcess([], 0, b"[127.0.0.1]:2222 ssh-ed25519 test\n", b"")
        keygen = w.sp.CompletedProcess([], 0, "256 SHA256:test guest (ED25519)\n", "")
        with TemporaryDirectory() as folder, patch.object(w, "ssh_tool", side_effect=str):
            path = Path(folder) / "alpine-8.hosts"
            for previous_key, should_verify, should_save in (
                ("SHA256:test", False, False),
                ("SHA256:previous", True, False),
                ("SHA256:previous", True, True),
            ):
                with self.subTest(previous_key=previous_key, should_save=should_save):
                    with patch.object(w.sp, "run", side_effect=[scan, keygen]), \
                         patch.object(w, "linux_command", return_value=w.sp.CompletedProcess(
                             [], 0 if should_save else 1, "ALPINE_READY\n" if should_save else "", ""
                         )) as remote, \
                         patch.object(w, "progress"), \
                         patch.object(w, "vast", return_value={"instances": {
                             "machine_id": 7, "actual_status": "running", "public_ipaddr": "127.0.0.1",
                             "ports": {"22/tcp": [{"HostPort": "2222"}]},
                         }}), patch.object(w.g, "PRIVATE", Path(folder)), \
                         patch.object(w, "wait_for", side_effect=lambda probe, minutes: probe()):
                        endpoint = w.wait_for_ubuntu_guest(
                            {"id": 8, "machine": 7, "ssh_pin_phase": "alpine"}, previous_key,
                            name="the Alpine installer", probe="test -s /etc/alpine-release\n",
                            ready_marker="ALPINE_READY", minutes=20)
                        self.assertEqual(remote.called, should_verify)
                        self.assertEqual(bool(endpoint), should_save)
                        self.assertEqual(path.exists(), should_save)

    def test_timeout_reports_closed_ssh_and_latest_console_boot(self):
        def find_guest(job, *, previous_boot_key, report, verify):
            report("SSH port 28956: the connection was closed during the SSH handshake.")

        def expired(probe, minutes):
            probe()
            raise TimeoutError("Generic timeout")

        console = w.requests.Response()
        console.status_code = 200
        console._content = (
            b"Alpine Init\n***** HOLD 2 *****\nAlpine Init\n"
            b"Installing packages to root filesystem: ok.\n"
        )
        with patch.object(w, "find_guest", side_effect=find_guest), \
             patch.object(w, "wait_for", side_effect=expired), patch.object(w, "progress"), \
             patch.object(w, "vast", return_value={"result_url": "https://example.test/console"}), \
             patch.object(w.requests, "get", return_value=console):
            with self.assertRaises(TimeoutError) as error:
                w.wait_for_ubuntu_guest({"id": 8}, "SHA256:previous",
                                        name="the Alpine installer", probe="exit 0",
                                        ready_marker="ALPINE_READY", minutes=20)
        self.assertIn("within 20 minutes", str(error.exception))
        self.assertIn("connection was closed", str(error.exception))
        self.assertIn("Alpine installed its initial packages", str(error.exception))
