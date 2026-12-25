"""Saved rigs, malformed OSC packets and snapshot recall. No ports or user data."""

import http.client
import json
import os
import random
import re
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time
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
        self.assertIn("Open the Third Hand window", self.pin(self.http.pins["control"])[1]["error"]["message"])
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
        with patch.object(server, "time", Mock(monotonic=lambda: clock[0])), patch.object(server, "obs"):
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


def page_function(name):
    """The source of one function of ui.html, to run it alone."""
    source = (ROOT / "ui.html").read_text(encoding="utf-8")
    return re.search(r"^function %s\(.*?^\}$" % name, source, re.M | re.S).group(0)


def random_state(dice):
    """The parts of a state that patches treat in their own way: tracks, mixer channels and the rest."""
    def rows(indices, fields):
        return [dict({k: dice.choice((0, .5, 1, "a", True)) for k in fields if dice.random() < .97}, index=i)
                for i in indices]
    pads = dice.sample(range(5), dice.choice((0, 3, 3, 5)))
    channels = dice.sample(range(-3, 5), dice.choice((0, 4, 4, 6)))
    return {"run": "r", "version": dice.randrange(9), "connected": dice.random() < .9, "tempo": dice.choice((120, 121)),
            "tracks": rows(sorted(pads), ("volume", "mute", "name")),
            "mix_tracks": rows(channels, ("volume", "solo", "send_c", "identity"))}


@unittest.skipUnless(shutil.which("node"), "needs Node.js")
class PageLogicTests(unittest.TestCase):
    def run_js(self, code, value):
        done = subprocess.run(["node", "-e", code], input=json.dumps(value), capture_output=True,
                              text=True, encoding="utf-8", check=True)
        return json.loads(done.stdout)

    def test_the_page_applies_patches_as_the_server_makes_them(self):
        dice = random.Random(3)
        state, steps = random_state(dice), []
        for _ in range(400):
            new = json.loads(json.dumps(state))
            if dice.random() < .2:
                new = random_state(dice)
            else:
                for row in dice.sample(new["tracks"] + new["mix_tracks"], min(2, len(new["tracks"]))):
                    for key in row:
                        if key != "index" and dice.random() < .6:
                            row[key] = dice.choice((0, .25, .75, "b", False))
                new["tempo"] = dice.choice((120, 121))
            changed, tracks = server.state_patch(state, new)
            new["version"] = state["version"] + 1
            steps.append((state, {"run": "r", "base": state["version"], "version": new["version"],
                                  "set": changed, "tracks": tracks}, new))
            state = new
        code = """var app = {}, out;
            function resync() { throw new Error('resync'); }
            function applyIncomingState(next) { out = next; }
            %s
            var steps = JSON.parse(require('fs').readFileSync(0));
            console.log(JSON.stringify(steps.map(function(s) { app.state = s[0]; applyPatch(s[1]); return out; })));
        """ % page_function("applyPatch")
        for number, (got, (_, patched, want)) in enumerate(zip(self.run_js(code, steps), steps)):
            self.assertEqual(got, want, (number, patched))

    def test_a_fader_reads_like_the_one_in_live(self):
        """With Live's table, and without it: the old path only knows the straight part of the fader."""
        def live(v):
            return None if v <= 0 else round(40 * v - 34 if v >= .4 else -18 - 150 * (.4 - v), 1)
        table = [live(n / 100) for n in range(101)]
        code = """var app = {state:{}};
            %s
            var input = JSON.parse(require('fs').readFileSync(0));
            console.log(JSON.stringify(input[1].map(function(v) {
              app.state = {scale: {volume: input[0], send: input[0]}};
              var exact = levelText('volume', v);
              app.state = {};
              return [exact, levelText('volume', v), levelText('send_a', v)];
            })));
        """ % page_function("levelText")
        values = [0, .005, .2, .4, .4025, .55, .7, .85, .8501, 1]
        out = dict(zip(values, self.run_js(code, [table, values])))
        self.assertEqual([out[v][0] for v in (0, .2, .55, .7, .85, .8501, 1)],
                         ["-inf dB", "-48.0 dB", "-12.0 dB", "-6.0 dB", "0.0 dB", "0.0 dB", "6.0 dB"])
        self.assertEqual(out[.4025][0], "-17.9 dB")  # Between two entries of the table.
        self.assertEqual([out[v][1] for v in (0, .2, .55, .7, .85, 1)],
                         ["-inf dB", "Below -18 dB", "-12.0 dB", "-6.0 dB", "0.0 dB", "6.0 dB"])
        self.assertEqual(out[.55][2], "55 %")


def browser():
    """The browser of tests/ui_check.py, where this machine has it."""
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return None
    path = os.environ.get("STAGERIG_BROWSER", "")
    return path if os.path.isfile(path) else None


@unittest.skipUnless(browser(), "needs Playwright and STAGERIG_BROWSER")
class MixerPageTests(unittest.TestCase):
    """The Mixer tab and the balance of a song, in a real page on the demo."""

    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        cls.demo = patch.object(server, "DEMO", True)  # No MIDI or OSC ports, and no rig file.
        cls.demo.start()
        cls.addClassCleanup(cls.demo.stop)
        threading.Thread(target=server.run_server, args=(port,), daemon=True).start()
        for _ in range(100):
            if server.http_srv:
                break
            time.sleep(.05)
        cls.addClassCleanup(server.http_srv.shutdown)
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        chromium = playwright.chromium.launch(executable_path=browser())
        cls.addClassCleanup(chromium.close)
        cls.page = chromium.new_page(viewport={"width": 390, "height": 844})
        cls.page.set_default_timeout(5000)
        cls.base = f"http://127.0.0.1:{port}/"

    def setUp(self):
        self.page.goto(self.base)
        self.page.wait_for_selector(".pad")
        self.page.wait_for_function("app.sseOk")

    def balance(self):
        """The chart of the song in Live, with its Balance open."""
        songs = server.rig.songs
        songs._make_active(5)
        songs._tell()
        self.addCleanup(songs.do, {"do": "close"})
        self.page.click("#tabSong")
        self.page.wait_for_function("document.querySelector('#songForm') && app.state.mix_tracks[0].role === 'backing'")
        self.page.evaluate("if (!document.querySelector('.map .bar')) document.querySelector('.pick[data-value=i_5]').click()")
        self.page.click("#tBalance")
        self.page.wait_for_selector("#balance .gain")

    def test_songs_has_one_fader_and_it_is_the_one_of_the_mixer(self):
        self.addCleanup(server.rig.raw_tracks[100].__setitem__, "color", server.rig.raw_tracks[100]["color"])
        server.rig.raw_tracks[100]["color"] = "#4A90D9"  # Not the page's own colour.
        self.balance()
        self.assertEqual(self.page.locator("#song [role=slider]:not(.edge)").count(), 1)  # The edges choose the bars.
        self.assertEqual(self.page.locator("#song .solo, #song .mute, #song .ch-open, #song .ch-strip").count(), 0)
        fader = self.page.get_by_role("slider", name="Backing track volume")
        self.assertEqual(fader.get_attribute("aria-valuetext"), "0.0 dB")
        server.rig.perform({"type": "setParam", "track": 100, "param": "volume", "value": .55})  # Another phone moves it.
        self.page.wait_for_function("document.querySelector('#balance .gain').getAttribute('aria-valuetext') === '-12.0 dB'")
        bar = "document.querySelector('#balance .gain i i')"
        self.assertAlmostEqual(self.page.evaluate(f"{bar}.getBoundingClientRect().width / {bar}.parentNode.getBoundingClientRect().width"), .55, 2)
        self.assertEqual(self.page.evaluate(f"getComputedStyle({bar}).backgroundColor"), "rgb(74, 144, 217)")
        fader.press("PageUp")
        self.assertEqual(fader.get_attribute("aria-valuetext"), "-8.0 dB")
        self.page.click("#tabMix")
        self.page.wait_for_function("document.querySelector('[data-role=backing] [role=slider]').getAttribute('aria-valuetext') === '-8.0 dB'")
        self.assertEqual(round(server.rig.raw_tracks[100]["volume"], 4), .65)
        self.assertEqual({round(t["volume"], 4) for i, t in server.rig.raw_tracks.items() if i < 8}, {.85, .8, .75})  # And nothing else.

    def test_the_mixer_follows_what_another_phone_changes(self):
        for param, name in (("solo", "Solo"), ("mute", "Mute")):
            self.addCleanup(server.rig.perform, {"type": "setParam", "track": 1, "param": param, "value": False})
        self.page.click("#tabMix")
        self.page.wait_for_selector(".ch-strip")
        for param, name in (("solo", "Solo"), ("mute", "Mute")):
            server.rig.perform({"type": "setParam", "track": 1, "param": param, "value": True})
            self.page.wait_for_selector(f".ch-strip:nth-child(2) [aria-pressed=true]:has-text('{name}')", timeout=3000)

    def hold(self, selector):
        """A finger goes down on a slider and moves a little past its current value."""
        self.page.locator(selector).scroll_into_view_if_needed()
        box = self.page.locator(selector).bounding_box()
        value = float(self.page.locator(selector).get_attribute("aria-valuenow"))
        x, y = box["x"] + box["width"] * value, box["y"] + box["height"] / 2
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.page.mouse.move(x - box["width"] * .1, y)

    def test_a_held_fader_survives_news_about_the_song_and_the_set(self):
        self.balance()
        songs, row = server.rig.songs, server.rig.raw_tracks[3]
        self.addCleanup(row.__setitem__, "raw_name", row["raw_name"])
        self.hold("#balance .gain")
        self.page.evaluate("window.held = document.querySelector('#balance .gain')")
        # The chart is drawn again, a track gets a new name, and Live opens another song. None of it takes the fader away.
        self.page.evaluate("document.querySelector('[data-act=section]').click()")
        row["raw_name"] = "Renamed"
        songs._make_active(6)
        songs._tell()
        self.page.wait_for_function("app.state.mix_tracks[0].name === 'Harbour Lights' && app.state.tracks[3].name === 'Renamed'")
        self.page.wait_for_timeout(100)  # Long enough for the page to draw it.
        self.assertTrue(self.page.evaluate("held.isConnected"))
        self.assertEqual(server.rig.raw_tracks[100]["volume"], .85)  # The finger holds the fader of the song before.
        self.page.mouse.up()
        self.page.wait_for_function("app.dragging === 0", timeout=3000)
        # Then the fader is the one of the song that is on now.
        self.page.wait_for_function("!held.isConnected && document.querySelector('#balance .gain')", timeout=3000)
        self.assertTrue(self.page.evaluate("document.activeElement === document.querySelector('#balance .gain')"))  # The keyboard goes on there.
        self.page.locator("#balance .gain").press("PageDown")
        self.page.wait_for_function("app.state.mix_tracks[0].volume === .75", timeout=3000)

    def test_main_opens_with_its_button_and_locks_again(self):
        self.page.evaluate("""app.state.mix_tracks = [{index:-1, identity:'m', role:'main', name:'Main', color:'#888',
            volume:.85}]; app.tab = 'mix'; render()""")
        fader = self.page.locator("[data-role=main] .v-fader")
        self.assertEqual(fader.get_attribute("aria-disabled"), "true")
        self.page.click(".main-lock")
        self.page.evaluate("render()")  # News from another phone redraws the page.
        self.assertEqual(fader.get_attribute("aria-disabled"), "false")
        self.page.evaluate("app.mainUntil = Date.now() - 1; updateLevels()")  # Nobody touched it for a while.
        self.page.wait_for_selector("[data-role=main] .v-fader[aria-disabled=true]", timeout=2000)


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
