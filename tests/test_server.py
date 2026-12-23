"""Saved rigs, malformed OSC packets and snapshot recall. No ports or user data."""

import http.client
import json
import os
import re
import select
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import server
from performance import Performance

ROOT = Path(__file__).resolve().parent.parent
RIG = {"ui": {"theme": "light"}, "combos": [{"id": "c", "name": "Verse"}], "songs": [{"id": "s", "name": "Song"}]}


def controller():
    rig = server.RigController.__new__(server.RigController)
    rig.lock = threading.RLock()
    rig.connected, rig.is_playing, rig.tempo = True, False, 120
    rig.last_rx_mono, rig.version = 0.0, 0
    rig.last_track_sig, rig.num_tracks = ("Keys",), 1
    rig.raw_tracks, rig.device_params = {}, {}
    rig.listened_tracks, rig.live_scenes = set(), []
    rig.send_slots_ok = {0: True, 1: True}
    rig.storage_error = rig.recovered = ""
    rig.data = json.loads(json.dumps(server.DEFAULT_DATA))
    rig.send_osc, rig._schedule_broadcast = Mock(), Mock()
    rig.performance = Performance(rig)
    return rig


class StorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "rig_data.json")
        for target in (patch.object(server, "DATA_PATH", str(self.path)), patch.object(server, "obs")):
            target.start()
            self.addCleanup(target.stop)
        self.rig = controller()

    def files(self):
        return sorted(p.name for p in self.path.parent.iterdir())

    def test_locked_file_is_never_replaced_by_an_empty_rig(self):
        self.path.write_text(json.dumps(RIG))
        with patch.object(server.RigController, "_read_rig", side_effect=PermissionError("locked")):
            self.rig._load_data()
            self.assertIn("in use", self.rig.storage_error)
            with self.assertRaisesRegex(ValueError, "in use"):
                self.rig.perform({"type": "configure", "ui": {"haptics": False}})
            self.rig._retry_load()
            self.assertTrue(self.rig.storage_error)
        self.assertEqual(json.loads(self.path.read_text()), RIG)
        # The lock is gone. The rig returns before any change is accepted.
        with self.assertRaisesRegex(ValueError, "again"):
            self.rig.perform({"type": "configure", "combos": []})
        self.assertEqual(self.rig.get_snapshot()["combos"], RIG["combos"])
        self.rig.perform({"type": "configure", "ui": {"haptics": False}})
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved["combos"], saved["songs"], saved["ui"]["haptics"]), (RIG["combos"], RIG["songs"], False))

    def test_damaged_file_is_kept_and_the_last_good_copy_returns(self):
        self.path.write_text(json.dumps(RIG))
        self.rig._load_data()
        self.assertEqual(self.files(), ["rig_data.json", "rig_data.json.bak"])
        for damage in ('{"combos": [', "[]"):
            self.path.write_text(damage)
            rig = controller()
            rig._load_data()
            self.assertEqual(rig.data["combos"], RIG["combos"])
            self.assertIn("last good copy", rig.recovered)
            self.assertEqual(rig.storage_error, "")
            self.assertEqual(json.loads(self.path.read_text())["songs"], RIG["songs"])
        self.assertTrue(any(".damaged-" in name for name in self.files()))

    def test_version_1_rig_loads_without_being_rewritten(self):
        old = {"ui": {"theme": "sunburst", "wakeLock": True}, "trackMeta": {"Keys": {"label": "Rhodes"}}, "busMeta": {},
               "combos": [{"id": "c", "name": "Verse", "armedNames": ["Keys"], "armedIndices": [0]}],
               "songs": [{"id": "s", "name": "Song", "key": "Eb min", "bpm": 90, "sections": []}]}
        self.path.write_text(json.dumps(old))
        self.rig._load_data()
        self.assertEqual(json.loads(self.path.read_text()), old)
        self.assertEqual(json.loads(Path(str(self.path) + ".bak").read_text()), old)
        self.rig.perform({"type": "configure", "ui": {"haptics": False}})
        saved = json.loads(self.path.read_text())
        for key in ("trackMeta", "combos", "songs"):
            self.assertEqual(saved[key], old[key])

    def test_first_start_saves_normally(self):
        self.rig._load_data()
        self.assertEqual((self.rig.storage_error, self.rig.recovered), ("", ""))
        self.rig.perform({"type": "configure", "songs": RIG["songs"]})
        self.assertEqual(json.loads(self.path.read_text())["songs"], RIG["songs"])

    def test_failed_save_is_reported_undone_and_leaves_no_file(self):
        self.path.write_text(json.dumps(RIG))
        self.rig._load_data()
        with patch.object(server.os, "replace", side_effect=PermissionError()), patch.object(server.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "Couldn't save"):
                self.rig.perform({"type": "configure", "combos": [], "trackMeta": {"Keys": {"label": "A"}}})
        self.assertEqual(self.rig.data["combos"], RIG["combos"])
        self.assertEqual(self.rig.data["trackMeta"], {})
        self.assertEqual(json.loads(self.path.read_text()), RIG)
        self.assertEqual(self.files(), ["rig_data.json", "rig_data.json.bak"])


class RigTests(unittest.TestCase):
    def test_malformed_packets_never_stop_reception(self):
        rig = controller()
        packets = [b"", b"\x00\x01", server.osc_encode("/live/track/get/arm", "x", 1),
                   server.osc_encode("/live/song/get/tempo", "fast"), server.osc_encode("/live/song/get/tempo", 97.0)]

        def recv(size):
            if len(packets) == 1:
                rig._running = False
            return packets.pop(0), ("127.0.0.1", 0)

        rig.recv_sock, rig._running = Mock(), True
        rig.recv_sock.recvfrom.side_effect = recv
        with patch.object(server, "obs"):
            rig._recv_loop()
        self.assertEqual(rig.tempo, 97)

    def test_recall_finds_macros_after_the_rack_moves(self):
        rig = controller()
        params = dict(names=["Device On", "Space"], values=[1, 5], mins=[0, 0], maxs=[1, 127])
        rig._ensure_track(0).update(raw_name="Keys", has_midi_input=True, devices=["Rack"], devices_can_chain=[True])
        rig.device_params[0, 0] = params
        recall = {"type": "recallSnapshot", "armedNames": ["Keys"], "levels": {"Keys": {"volume": 0.5, "macros": [
            {"device": 0, "rack": "Rack", "name": "Space", "param": 1, "value": 80}]}}}
        # Transpose puts a Pitch device before the rack.
        rig.raw_tracks[0].update(devices=["Pitch", "Rack"], devices_can_chain=[False, True])
        rig.device_params = {(0, 1): params}
        with patch.object(server, "obs"):
            rig.perform(recall)
            rig.send_osc.assert_any_call("/live/device/set/parameter/value", 0, 1, 1, 80.0)
            self.assertEqual(rig.performance.error, "")
            rig.raw_tracks[0]["devices"] = ["Pitch", "Other"]
            rig.send_osc.reset_mock()
            rig.perform(recall)
        self.assertNotIn("/live/device/set/parameter/value", [c.args[0] for c in rig.send_osc.call_args_list])
        self.assertIn("left alone", rig.performance.error)


class PinTests(unittest.TestCase):
    def setUp(self):
        with patch.object(server, "DEMO", True):
            self.http = server.StageHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def post(self, body, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/pair", body, dict({"Content-Type": "application/json", "Host": "192.168.1.5"}, **headers))
        response = conn.getresponse()
        return response, json.loads(response.read())

    def pin(self, value, **headers):
        return self.post(json.dumps({"pin": value}), **headers)

    def test_pin_gives_the_same_session_as_the_qr_code(self):
        self.assertIn("Open the Third Hand window", self.pin(self.http.pins["control"])[1]["error"])
        pins = self.http.show_pins()
        self.assertNotEqual(pins["control"], pins["band"])
        for role, page in (("control", "/"), ("band", "/band")):
            response, body = self.pin(pins[role])
            self.assertEqual((response.status, body), (200, {"ok": True, "next": page}))
            self.assertIn(f"stagerig={self.http.pairing[role]};", response.getheader("Set-Cookie"))

    def test_bad_requests_never_pair(self):
        good = json.dumps({"pin": self.http.show_pins()["control"]})
        cases = [self.post(good, Origin="http://evil.example"), self.post(good, **{"Content-Type": "text/plain"}),
                 self.post("{"), self.post("[]"), self.post("5"), self.pin(None), self.pin("é"), self.post(" " * 300)]
        for response, body in cases:
            self.assertEqual((response.status, body["ok"]), (403, False))
            self.assertIsNone(response.getheader("Set-Cookie"))

    def refused(self, path, length, body=b""):
        with socket.create_connection(("127.0.0.1", self.http.server_address[1]), timeout=5) as phone:
            phone.sendall((f"POST {path} HTTP/1.1\r\nHost: 192.168.1.5\r\nOrigin: http://evil.example\r\n"
                           f"Content-Type: application/json\r\n{length}\r\n").encode())
            if body:
                self.assertFalse(select.select([phone], [], [], 0.2)[0], f"{path} answered before it read the body")
                phone.sendall(body)
            reply = b"".join(iter(lambda: phone.recv(4096), b""))
        self.assertTrue(reply.startswith(b"HTTP/1.1 403 "), reply)

    def test_a_refusal_reads_the_body_first(self):
        """Closing with unread data resets the connection, and the phone can lose the answer."""
        for path in ("/api/pair", "/api/perform"):
            self.refused(path, "Content-Length: 300\r\n", b" " * 300)

    def test_a_refusal_never_waits_for_a_wrong_length(self):
        for path in ("/api/pair", "/api/perform"):
            for length in ("", "Content-Length: abc\r\n", "Content-Length: -1\r\n", "Content-Length: 300\r\n"):
                self.refused(path, length)

    def test_a_message_that_stops_halfway_is_given_up(self):
        with patch.object(server.Handler, "body_wait", 0.2):
            with socket.create_connection(("127.0.0.1", self.http.server_address[1]), timeout=5) as phone:
                phone.sendall(b"POST /api/pair HTTP/1.1\r\nHost: 192.168.1.5\r\nContent-Type: application/json\r\n"
                              b"Content-Length: 100\r\n\r\n{")
                self.assertTrue(phone.recv(4096).startswith(b"HTTP/1.1 403 "))

    def test_guessing_is_paused_for_longer_each_time(self):
        good = self.http.show_pins()["control"]
        clock = [server.time.monotonic()]
        with patch.object(server, "time", Mock(monotonic=lambda: clock[0])):
            for pause in (60, 120, 240):
                self.http.show_pins()
                for _ in range(self.http.PIN_TRIES):
                    with self.assertRaisesRegex(server.PinError, "Wrong"):
                        self.http.check_pin("nope")
                clock[0] += pause - 1
                with self.assertRaisesRegex(server.PinError, "Too many"):
                    self.http.check_pin(good)
                clock[0] += 2
            self.http.show_pins()
            self.assertEqual(self.http.check_pin(good), "control")

    def test_forget_changes_pins(self):
        old = dict(self.http.pins)
        with patch.object(server, "DEMO", True):
            self.http.rotate_pairing()
        self.assertNotEqual(old, self.http.pins)


class SendTests(unittest.TestCase):
    def test_a_closed_live_never_stops_the_sender(self):
        """Windows reports a closed Live on the next send, as an error of its own."""
        rig = server.RigController.__new__(server.RigController)
        rig.send_lock = threading.Lock()
        for failures, attempts in ((1, 2), (2, 2)):
            with self.subTest(failures=failures), patch.object(server, "obs", Mock()), patch.object(server, "DEMO", False):
                rig.send_sock = Mock()
                rig.send_sock.sendto.side_effect = [ConnectionResetError()] * failures + [None]
                rig.send_osc("/live/test")
                self.assertEqual(rig.send_sock.sendto.call_count, attempts)


class SourceTests(unittest.TestCase):
    def test_no_wmi_platform_calls(self):
        """On Windows, Python 3.12 can crash when platform.system() runs in a short-lived thread."""
        for path in [*ROOT.glob("*.py"), *ROOT.glob("scripts/*.py")]:
            self.assertIsNone(re.search(r"^\s*(import platform|from platform )|(?<!sys\.)\bplatform\.\w+\(",
                                        path.read_text(encoding="utf-8"), re.M), path.name)

    def test_every_page_asset_is_packaged(self):
        build = (ROOT / "scripts/build-exe.ps1").read_text(encoding="utf-8")
        for name in ("ui.html", "connect.html", "band.html", "pair.html", "awake.js"):
            self.assertTrue(os.path.isfile(ROOT / name))
            self.assertIn(f"$root\\{name};.", build)


if __name__ == "__main__":
    unittest.main()
