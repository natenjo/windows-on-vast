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
        self.assertEqual(self.book.call_args.kwargs["json"]["env"], {"-p 41641:41641/udp": "1"})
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
