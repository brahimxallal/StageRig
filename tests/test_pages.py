"""How songs travel from the PC to the phones: a real server on a free port, invented songs, no user data."""

import ast
import contextlib
import gzip
import http.client
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import server
from connectivity import WHY, Adapter, ConnectivityMonitor, Firewall
from own_wifi import WHY as WIFI_WHY

ROOT = Path(server.__file__).resolve().parent


class Songs:
    """The public face of song.Songs, with one invented song."""

    def __init__(self, folder):
        self.seq = self.rev = 1
        self.changed = lambda what: None
        self.active = {"rendition": "r_aaaaaaaaaaaa", "rev": "1111111111", "title": "Northbound", "artist": "The Halden Trio"}
        self.next = {"title": "Open Water", "percent": 0}
        self.in_live = {"text": "Check tracks in Live"}
        self.wav = Path(folder, "StageRig-aaaaaaaaaaaa.wav")
        self.wav.write_bytes(b"RIFF" + bytes(100))
        self.did = []  # Everything that was asked to change something.
        self.fail = None

    def tell(self, what="now"):
        if what == "library":
            self.rev += 1
        else:
            self.seq += 1
        self.changed(what)

    def now(self, role="control"):
        view = {"seq": self.seq, "active": dict(self.active) if self.active else None}
        if role != "band":
            view.update(next=dict(self.next), live=dict(self.in_live), studio={"state": "ready"})
        return view

    def home(self, local=False):
        return {"local": local, "songs": [{"title": f"Song {i}"} for i in range(200)]}

    def find(self, text):
        return [{"title": text}]

    online = find

    def places(self):
        return {"places": []}

    def chart(self, rendition, rev=""):
        if rendition not in ("r_aaaaaaaaaaaa", "r_bbbbbbbbbbbb"):
            return None
        return {"rendition": rendition, "rev": "1111111111", "title": "Road", "full": 'Road: "Home"/Été', "artist": "Marla Quist",
                "chords": [[4.0, 8.0, 10, 10, "maj", 0]] * 100}

    def file(self, rendition, kind):
        if rendition != "r_aaaaaaaaaaaa":
            return None
        return self.wav if kind == "wav" else "[Verse]\nBb | Eb |"

    def do(self, body, local=False):
        if self.fail:
            raise self.fail
        self.did.append((body, local))
        return {"ok": True}

    def pc(self):
        return {"space": {"free": 5000}}

    def pc_do(self, body):
        self.did.append((body, "pc"))
        return {"ok": True}


def monitor(*adapters, **more):
    """An invented PC. The network and the firewall of the one that runs the tests say nothing."""
    log = more.pop("log", None) or Mock()
    more.setdefault("look", lambda: list(adapters))
    net = ConnectivityMonitor(log, **more)
    net.firewall = Firewall(log, read=lambda: None)
    return net


class PageCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        for target in (patch.object(server, "DEMO", True), patch.object(server, "obs"),
                       patch.object(server, "network", monitor(Adapter("192.168.1.20", type=71))),
                       patch.object(server, "ensure_ableton_osc_installed", return_value={}),
                       patch.object(server, "DemoSongs")):  # The stand-in below takes its place.
            target.start()
            self.addCleanup(target.stop)
        with patch.object(server.threading, "Thread"):  # No heartbeat or broadcaster: the test decides when.
            self.rig = server.RigController()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.songs = Songs(self.folder)
        self.rig.use_songs(self.songs)
        patcher = patch.object(server, "rig", self.rig)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.http = server.StageHTTPServer(("127.0.0.1", 0), server.Handler)
        self.http.daemon_threads = False  # So that closing waits until no request still uses the rig.
        serve = threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True)
        serve.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.addCleanup(self.end_streams)

    def end_streams(self):
        """An unpaired phone's stream ends with its next message."""
        with patch.object(server, "DEMO", True):
            self.http.rotate_pairing()
        with self.rig.sse_lock:
            for q in self.rig.sse_clients:
                q.put_nowait(server.Message(""))
        self.rig.levels.put({"the end": []})

    def request(self, method, path, body=None, who="control", headers=None):
        """"pc" is this computer, "control" and "band" are paired phones, anything else is a stranger."""
        connection = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
        self.addCleanup(connection.close)
        send = dict(headers or {})
        if who != "pc":
            send["Host"] = "stage.test"
            send["Cookie"] = "stagerig=" + self.http.pairing.get(who, "none")
        if body is not None:
            send["Content-Type"] = "application/json"
            body = json.dumps(body)
        connection.request(method, path, body, send)
        return connection.getresponse()

    def answer(self, *args, **kwargs):
        response = self.request(*args, **kwargs)
        return response.status, json.loads(response.read())

    def refusal(self, *args, **kwargs):
        """The status and the sentence."""
        status, body = self.answer(*args, **kwargs)
        self.assertIs(body["ok"], False)
        return status, body["error"]["message"]

    def stream(self, path, who="control"):
        response = self.request("GET", path, who=who)
        self.assertEqual(response.status, 200)
        return response

    @staticmethod
    def event(response):
        name = response.fp.readline().decode("utf-8")[len("event: "):].strip()
        data = json.loads(response.fp.readline()[len("data: "):])
        response.fp.readline()
        return name, data

    def play(self, beat):
        self.rig.is_playing = True
        self.rig.performance.song_time = beat
        self.rig._broadcast_now()

    @staticmethod
    def drain(q):
        events = []
        with contextlib.suppress(queue.Empty):
            while True:
                message = q.get_nowait()
                for block in server.stamp(message).split("\n\n")[:-1]:
                    name, data = block.split("\n", 1)
                    events.append((name[len("event: "):], json.loads(data[len("data: "):])))
        return events


class StreamTests(PageCase):
    def test_only_phones_that_asked_hear_about_songs(self):
        plain = self.stream("/api/events")
        asking = self.stream("/api/events?songs=1")
        self.assertEqual(self.event(plain)[0], "state")
        self.assertEqual([self.event(asking)[0] for _ in range(3)], ["state", "song", "library"])
        self.songs.next["percent"] = 40
        self.songs.tell()
        self.songs.tell("library")
        self.rig._broadcast_now()
        self.rig.raw_tracks[0]["volume"] = 0.2
        self.rig._broadcast_now()
        self.assertEqual(self.event(plain)[0], "patch")
        name, data = self.event(asking)
        self.assertEqual((name, data["next"]["percent"]), ("song", 40))
        self.assertEqual(self.event(asking), ("library", {"rev": 2}))
        self.assertEqual(self.event(asking)[0], "patch")

    def test_the_band_hears_the_song_and_the_clock_and_nothing_else(self):
        band = self.stream("/api/band/events", "band")
        name, view = self.event(band)
        self.assertEqual(name, "band")
        self.assertIn("locators", view)
        self.assertEqual(self.event(band), ("song", {"seq": 1, "active": self.songs.active}))
        self.songs.next["percent"] = 90
        self.songs.tell()  # Next alone is no news for the band.
        self.rig._broadcast_now()
        self.rig.raw_tracks[0]["volume"] = 0.2  # Nor is the mixer.
        self.play(5.0)
        name, view = self.event(band)  # Playing started.
        self.assertEqual(name, "band")
        self.assertNotIn("locators", view)
        name, clock = self.event(band)
        self.assertEqual((name, clock["song_time"]), ("clock", 5.0))
        self.assertLessEqual({"sent", "age"}, set(clock))
        self.songs.active = None
        self.songs.tell()
        self.rig._broadcast_now()
        self.assertEqual(self.event(band), ("song", {"seq": 3, "active": None}))

    def test_a_clock_says_how_old_its_position_is_and_stops_when_live_does(self):
        with patch("time.monotonic", lambda: self.now):
            phone = self.rig.subscribe()
            self.drain(phone)
            self.play(8.125)
            self.now += 0.25
            clock = dict(self.drain(phone))["clock"]
            self.assertEqual((clock["song_time"], clock["sent"], clock["age"]), (8.125, 1000250, 250))
            self.rig.connected = False
            self.rig.performance.reset()
            self.rig._broadcast_now()
            self.assertNotIn("clock", dict(self.drain(phone)))

    def test_a_phone_that_fell_behind_still_gets_the_present_song(self):
        phones = self.rig.subscribe(songs=True), self.rig.subscribe(songs=True, band=True)
        for i in range(server.PHONE_QUEUE + 10):
            if i == 3:
                self.songs.active["title"] = "Open Water"
                self.songs.tell()
            self.play(i + 1.0)
        for phone, picture in zip(phones, ("state", "band")):
            events = self.drain(phone)
            start = [name for name, _ in events].index(picture)
            songs = [data for name, data in events[start:] if name == "song"]
            self.assertEqual(songs[-1]["active"]["title"], "Open Water", picture)

    def test_playing_a_song_costs_under_1_kb_a_second_and_rest_almost_nothing(self):
        phones = self.rig.subscribe(songs=True), self.rig.subscribe(songs=True, band=True)
        self.play(0.0)
        for phone in phones:
            self.drain(phone)

        def bytes_of(phone):
            total = 0
            while not phone.empty():
                total += len(server.stamp(phone.get_nowait()).encode())
            return total

        with patch("time.monotonic", lambda: self.now):
            totals = [0, 0]
            for tick in range(1, 68):  # Ten seconds of positions, one every 150 ms.
                self.now += 0.15
                self.play(tick * 0.15 * 118.0 / 60 + 1000)
                totals = [t + bytes_of(p) for t, p in zip(totals, phones)]
            for total in totals:
                self.assertLess(total / (67 * 0.15), 1024)
            for _ in range(67):
                self.now += 0.15
                self.rig._broadcast_now()  # Live stands still and says the same again.
            self.assertEqual([bytes_of(p) for p in phones], [0, 0])

    def test_how_loud_every_track_is_has_a_stream_of_its_own(self):
        """Only what is newest counts, and Live hears of it only as long as somebody looks."""
        levels = self.rig.levels
        with patch.object(self.rig, "ask_levels") as ask:
            phone = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
            phone.request("GET", "/api/levels", headers={"Host": "stage.test", "Cookie": "stagerig=" + self.http.pairing["control"]})
            looking = phone.getresponse()
            self.assertEqual(self.event(looking), ("levels", {}))
            self.assertEqual((levels.eyes, ask.call_count), (1, 1))
            levels.put({0: [-6.0, -9.5], -1: [0.0, 1.2]})
            self.assertEqual(self.event(looking), ("levels", {"0": [-6.0, -9.5], "-1": [0.0, 1.2]}))
            with levels.news:  # What came while a phone was slow, it never hears.
                for loud in (-5.0, -4.0, -3.0):
                    levels.put({0: [loud, loud]})
            self.assertEqual(self.event(looking), ("levels", {"0": [-3.0, -3.0]}))
            looking.close()
            phone.close()
            for loud in range(200):  # A phone that has left is noticed with the next word to it.
                levels.put({0: [-loud, 0]})
                time.sleep(.02)
                if not levels.eyes:
                    break
            self.assertEqual(levels.eyes, 0)
        quiet = levels.events(lambda: True, quiet=.01)
        self.assertEqual([next(quiet).split()[1] for _ in range(3)], ["levels", "ping", "ping"])

    def test_an_unpaired_phone_loses_its_stream(self):
        streams = [self.stream("/api/events?songs=1"), self.stream("/api/band/events", "band"), self.stream("/api/levels")]
        with patch.object(server, "DEMO", True):
            self.http.rotate_pairing()
        self.songs.active = None
        self.songs.tell()
        self.play(3.0)
        self.rig.levels.put({0: [-1.0, -1.0]})
        for response in streams:
            rest = response.read()  # Ends, and holds nothing that happened after.
            self.assertNotIn(b'"active":null', rest)
            self.assertNotIn(b"-1.0", rest)
            self.assertNotIn(b"clock", rest)


class RequestTests(PageCase):
    def test_the_band_reads_the_active_chart_only_and_changes_nothing(self):
        status, chart = self.answer("GET", "/api/band/chart?r=r_aaaaaaaaaaaa&rev=1111111111", who="band")
        self.assertEqual((status, chart["rendition"]), (200, "r_aaaaaaaaaaaa"))
        status, other = self.answer("GET", "/api/band/chart?r=r_bbbbbbbbbbbb", who="band")
        self.assertEqual((status, other["error"]["message"]), (404, "This song is no longer playing."))
        for path in ("/api/songs", "/api/songs/chart?r=r_aaaaaaaaaaaa", "/api/songs/file?r=r_aaaaaaaaaaaa&as=wav",
                     "/api/songs/pc", "/api/events?songs=1"):
            self.assertEqual(self.answer("GET", path, who="band")[0], 403, path)
        for path in ("/api/songs", "/api/songs/pc", "/api/studio", "/api/perform"):
            self.assertEqual(self.answer("POST", path, {"do": "load"}, who="band")[0], 403, path)
        self.assertEqual(self.answer("GET", "/api/band/chart?r=r_aaaaaaaaaaaa", who="stranger")[0], 401)
        self.assertEqual(self.songs.did, [])
        band = self.answer("GET", "/api/band", who="band")[1]
        self.assertEqual(band["song"], {"seq": 1, "active": self.songs.active})

    def test_the_pc_address_refuses_phones(self):
        for method, body in (("GET", None), ("POST", {"do": "repair"})):
            self.assertEqual(self.answer(method, "/api/songs/pc", body)[0], 403)
        self.assertEqual(self.songs.did, [])
        self.assertEqual(self.answer("GET", "/api/songs/pc", who="pc")[1], self.songs.pc())
        self.assertEqual(self.answer("POST", "/api/songs/pc", {"do": "repair"}, who="pc")[0], 200)
        self.assertEqual(self.songs.did, [({"do": "repair"}, "pc")])

    def test_reading_never_changes_anything(self):
        with patch.object(self.rig, "send_osc") as send:
            for path in ("/api/songs", "/api/songs/find?q=open", "/api/songs/online?q=open", "/api/songs/places",
                         "/api/songs/chart?r=r_aaaaaaaaaaaa", "/api/songs/file?r=r_aaaaaaaaaaaa&as=text",
                         "/api/state?songs=1"):
                self.assertEqual(self.request("GET", path, who="pc").status, 200, path)
        send.assert_not_called()
        self.assertEqual((self.songs.did, self.songs.seq, self.songs.rev), ([], 1, 1))

    def test_a_tap_reaches_the_songs_as_it_was_made(self):
        tap = {"do": "load", "text": "open water", "tap": "t1"}
        self.assertEqual(self.answer("POST", "/api/songs", tap), (200, {"ok": True}))
        self.answer("POST", "/api/songs", tap, who="pc")
        self.assertEqual(self.songs.did, [(tap, False), (tap, True)])
        self.assertEqual(self.answer("POST", "/api/songs", {"do": "load", "text": "a" * 70000})[0], 400)
        self.assertEqual(len(self.songs.did), 2)
        self.songs.fail = ValueError("Choose an available bar.")
        self.assertEqual(self.refusal("POST", "/api/songs", tap), (400, "Choose an available bar."))
        self.assertEqual(self.answer("POST", "/api/songs", {"do": "load"},
                                     headers={"Origin": "http://elsewhere.test"})[0], 403)

    def test_no_answer_names_a_folder_of_the_pc(self):
        self.songs.fail = OSError(2, "No such file", self.folder + "/library.json")
        seen = []
        requests = [("POST", "/api/songs", {"do": "load"}), ("GET", "/api/songs/file?r=r_aaaaaaaaaaaa&as=wav", None),
                    ("GET", "/api/songs", None), ("GET", "/api/songs/file?r=../../x&as=wav", None)]
        for method, path, body in requests:
            response = self.request(method, path, body)
            seen.append(str(response.headers) + response.read().decode("utf-8", "replace"))
        self.songs.wav.unlink()
        response = self.request("GET", "/api/songs/file?r=r_aaaaaaaaaaaa&as=wav")
        self.assertEqual(response.status, 404)
        seen.append(response.read().decode())
        for text in seen:
            self.assertNotIn(os.path.basename(self.folder), text)
            self.assertNotIn("library.json", text)

    def test_downloads_have_clean_names(self):
        for kind, extension, start in (("wav", "wav", b"RIFF"), ("text", "txt", b"[Verse]"),
                                       ("chordpro", "cho", b"[Verse]")):
            response = self.request("GET", "/api/songs/file?r=r_aaaaaaaaaaaa&as=" + kind)
            self.assertTrue(response.read().startswith(start))
            disposition = response.headers["Content-Disposition"]
            self.assertIn(f'filename="Marla Quist - Road Home ?t?.{extension}"', disposition)
            self.assertIn(f"filename*=UTF-8''Marla%20Quist%20-%20Road%20Home%20%C3%89t%C3%A9.{extension}", disposition)
        self.assertEqual(self.answer("GET", "/api/songs/file?r=r_aaaaaaaaaaaa&as=exe")[0], 404)

    def test_charts_are_kept_by_the_phone_and_long_answers_are_packed(self):
        path = "/api/songs/chart?r=r_aaaaaaaaaaaa&rev="
        gzipped = {"Accept-Encoding": "gzip, deflate"}
        response = self.request("GET", path + "1111111111", headers=gzipped)
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        self.assertEqual(response.headers["Cache-Control"], "private, max-age=31536000, immutable")
        self.assertEqual(response.headers["ETag"], '"1111111111"')
        self.assertEqual(json.loads(gzip.decompress(response.read()))["rev"], "1111111111")
        again = self.request("GET", path + "1111111111", headers={"If-None-Match": '"1111111111"'})
        self.assertEqual((again.status, again.read()), (304, b""))
        older = self.request("GET", path + "0000000000")
        self.assertEqual(older.headers["Cache-Control"], "no-store")
        self.assertIsNone(older.headers["Content-Encoding"])
        self.assertEqual(self.answer("GET", "/api/songs/chart?r=r_000000000000")[0], 404)
        short = self.request("GET", "/api/songs/places", headers=gzipped)
        self.assertIsNone(short.headers["Content-Encoding"])
        stream = self.request("GET", "/api/events", headers=gzipped)
        self.assertIsNone(stream.headers["Content-Encoding"])
        stream.close()

    def test_song_files_of_the_page_are_checked_again_each_time(self):
        for name in ("/song.js", "/song.css"):
            response = self.request("GET", name, who="stranger")
            self.assertEqual(response.headers["Cache-Control"], "no-cache")
            self.assertTrue(response.read())
            again = self.request("GET", name, headers={"If-None-Match": response.headers["ETag"]})
            self.assertEqual((again.status, again.read()), (304, b""), name)

    def test_without_songs_every_song_address_says_so(self):
        self.rig.songs = None
        not_ready = (503, "Songs are not ready yet.")
        for path in ("/api/songs", "/api/songs/find?q=a", "/api/songs/chart?r=a", "/api/band/chart?r=a"):
            self.assertEqual(self.refusal("GET", path), not_ready, path)
        self.assertEqual(self.refusal("POST", "/api/songs", {"do": "load"}), not_ready)
        self.assertNotIn("song", self.answer("GET", "/api/state?songs=1")[1])

    def test_an_old_page_is_told_what_to_do(self):
        told = "Reload this page. Covers are now under Song."
        self.assertEqual(self.answer("GET", "/api/studio")[1]["message"], told)  # That page shows this field.
        for method, body in (("GET", None), ("POST", {"action": "studio_search"})):
            self.assertEqual(self.refusal(method, "/api/studio", body), (410, told))
        self.assertEqual(self.answer("GET", "/api/cover.wav")[0], 404)

    def test_state_names_the_songs_only_when_asked(self):
        self.assertEqual(self.answer("GET", "/api/state?songs=1")[1]["song"]["next"], self.songs.next)
        self.assertNotIn("song", self.answer("GET", "/api/state")[1])


@unittest.skipUnless(shutil.which("node"), "needs Node.js")
class WindowTests(PageCase):
    """What the window on the PC says. Its own script runs, with an object for each element of the page."""
    PAGE = """
        var nodes = {}, page = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        function node(id) {
          return nodes[id] = nodes[id] || {hidden: page.hidden.indexOf(id) >= 0, textContent: '', value: '', dataset: {}, getAttribute: function() {},
            setAttribute: function() {}, removeAttribute: function() {}, appendChild: function(child) { return child; },
            set innerHTML(text) { this.value = ''; }, add: function(option) { this.value = this.value || option.value; }, classList: {toggle: function(name, on) { nodes[id].ok = on; }}};
        }
        function Option(text, value) { this.value = value; }
        function setInterval() {}
        function scrollTo() {}
        var heard = {}, wait = setTimeout;
        function addEventListener(name, listener) { heard[name] = listener; }
        setTimeout = function(done) { wait(done, 0); };
        var document = {hidden: true, getElementById: node, querySelectorAll: function() { return []; }, createElement: function() { return {}; },
          addEventListener: function() {}}, location = {reload: function() {}}, calls = [];
        function fetch(url, options) {
          calls.push([url, options.body]);
          var reply = page.replies[url.split('/').pop()];
          return reply ? Promise.resolve({json: function() { return reply; }}) : new Promise(function() {});
        }
        %s
        for (var i = 0; i < 2; i++) { updateNetwork(page.network); display(page.health); }
        page.clicks.forEach(function(id) {
          if (id === 'back') heard.focus();
          else if (typeof id === 'string') node(id).onclick();
          else { updateNetwork(Object.assign({}, page.network, id)); display(page.health); }
        });
        process.once('beforeExit', function() {  // Every answer is in.
          updateNetwork(page.later);
          display(page.health);
          var seen = {};
          Object.keys(nodes).forEach(function(id) { if (!nodes[id].hidden) seen[id] = nodes[id].textContent; });
          console.log(JSON.stringify({seen: seen, ok: Object.keys(nodes).filter(function(id) { return nodes[id].ok; }), calls: calls, code: nodes.code.src}));
        });
    """

    def window(self, network=None, clicks=(), replies=None, later=None, **health):
        """The texts that are there, and the rows with a green light. self.calls is what the window asked of the server by itself or
        after clicks, self.code the address of its picture. Between the clicks can stand "back", when somebody comes back to this
        window, and what is different in the network from then on. replies: what it is told then, by the last word of the address.
        Without one the answer takes forever. later: what is different in the network after the clicks."""
        source = (ROOT / "connect.html").read_text(encoding="utf-8")
        with patch.object(server, "obs", server.Observability()):
            now = dict(self.answer("GET", "/api/network", who="pc")[1], **(network or {}))
            told = {"network": now, "later": {**now, **(later or {})}, "health": dict(self.rig.health(), **health),
                    "hidden": re.findall(r'<[^>]* id="(\w+)"[^>]* hidden[ >]', source), "clicks": clicks, "replies": replies or {}}
        done = subprocess.run(["node", "-e", self.PAGE % re.search("<script>(.*?)</script>", source, re.S)[1]], input=json.dumps(told),
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.stderr, "")
        shown = json.loads(done.stdout)
        self.calls, self.code = shown["calls"], shown.get("code")
        return shown["seen"], shown["ok"]

    # What /api/network tells about the Wi-Fi that this PC can open itself.
    OFF = {"on": False, "starting": False, "name": "", "password": "", "phones": 0, "reason": "", "why": ""}
    ON = {**OFF, "on": True, "name": "Third Hand K7", "password": "abcdefgh2345"}
    NO_DATA = "If the page doesn’t open, turn off mobile data on the phone."  # Some phones prefer it to a Wi-Fi without internet.
    OWN = {"kind": "hotspot", "label": "Wi-Fi of this PC", "ip": "192.168.137.1", "url": "http://192.168.137.1:8765", "priority": 1}
    HOME = {"kind": "wifi", "label": "Wi-Fi", "ip": "192.168.1.20", "url": "http://192.168.1.20:8765", "priority": 0}
    # A mixer hangs on this one. The other end of the second one is on the internet.
    CABLE = {"kind": "ethernet", "label": "Cable", "ip": "10.0.0.5", "url": "http://10.0.0.5:8765", "priority": 4}
    VPN = {"kind": "vpn", "label": "VPN Tailscale", "ip": "100.101.1.1", "url": "http://100.101.1.1:8765", "priority": 6}
    NOWHERE = {"endpoints": [], "link": "no_network", "wifi": OFF}
    FIRST, SECOND = "/api/qr.svg?role=wifi&text=Third%20Hand%20K7", "&text=http%3A%2F%2F192.168.137.1%3A8765"

    def test_where_no_network_is_the_pc_offers_its_own_wifi(self):
        seen, _ = self.window(self.NOWHERE)
        self.assertEqual((seen["noNet"], seen["hint"], seen["wifiOn"]),
                         ("No Wi-Fi here?", "This PC can make its own. It needs no internet and no router.", "Make a Wi-Fi for phones"))
        self.assertIn("wifiOffer", seen)
        for name in ("title", "code", "manual", "network", "next", "wifiFix", "wifiMore", "wifiOff"):
            self.assertNotIn(name, seen)

    def test_a_pc_without_a_wifi_card_offers_none(self):
        for more in ({}, {"endpoints": [self.HOME], "link": "ready"}):
            seen, _ = self.window({**self.NOWHERE, "wifi": None, **more})
            for name in ("wifiOffer", "wifiMore", "wifiOff", "next"):
                self.assertNotIn(name, seen)
        seen, _ = self.window({**self.NOWHERE, "wifi": None})
        self.assertEqual((seen["noNet"], seen["hint"]), (
            "No network yet", "Connect this PC to a Wi-Fi, or turn on the hotspot of your phone. This window changes by itself."))

    def test_one_click_makes_it_and_the_first_code_follows(self):
        working = ("Making the Wi-Fi…", "It takes a few seconds. If Windows asks, click Yes.")
        seen, _ = self.window(self.NOWHERE, clicks=["wifiOn"])
        self.assertEqual((self.calls, seen["feedback"]), ([["/api/local/wifi-on", "{}"]], ""))
        self.assertEqual((seen["wifiOn"], seen["hint"]), working)
        seen, _ = self.window({**self.NOWHERE, "wifi": {**self.OFF, "starting": True}})  # Another window did it, or it came by itself.
        self.assertEqual((seen["wifiOn"], seen["hint"]), working)
        seen, _ = self.window(self.NOWHERE, clicks=["wifiOn"], replies={"wifi-on": {"ok": True}}, later={"wifi": self.ON})
        self.assertEqual((seen["title"], seen["feedback"], self.code), ("Step 1 of 2: join the Wi-Fi", "", self.FIRST))
        self.assertNotIn("wifiOffer", seen)
        self.assertNotIn("next", seen)  # The PC has no address in it yet, so there is no second code.

    def test_a_mixer_on_a_cable_or_a_vpn_does_not_hide_the_offer(self):
        well = {"firewall_ok": True, "phone_link": {"status": "ready", "firewall": "open"}}
        for ways, button in (([self.CABLE], "Show the code for Cable"), ([self.VPN], "Show the code for VPN Tailscale"),
                             ([self.CABLE, self.VPN], "Show the code for Cable")):
            there = {**self.NOWHERE, "endpoints": ways, "link": "ready"}
            seen, lights = self.window(there, **well)
            self.assertEqual((seen["noNet"], seen["next"], seen["route"], "netRow" in lights), ("No Wi-Fi here?", button, "No network for phones yet", False))
            for name in ("code", "manual", "wifiMore", "network"):
                self.assertNotIn(name, seen)
            # A phone can be there all the same, on an access point that hangs on that cable.
            seen, lights = self.window(there, clicks=["next"], **well)
            self.assertEqual((seen["title"], seen["address"], seen["route"], "netRow" in lights), (
                "Scan with your phone", ways[0]["url"], "Phone link ready", True))
            self.assertEqual(("wifiOffer" in seen, "next" in seen, "wifiMore" in seen, "network" in seen), (False, False, True, True))
            seen, _ = self.window({**there, "wifi": None}, **well)  # Without a Wi-Fi card there is nothing better.
            self.assertEqual((seen["title"], seen["route"]), ("Scan with your phone", "Phone link ready"))

    def test_the_first_real_way_takes_the_place_of_a_mixer_on_a_cable(self):
        there, own = {**self.NOWHERE, "endpoints": [self.CABLE], "link": "ready"}, {"endpoints": [self.OWN, self.CABLE], "wifi": self.ON}
        seen, _ = self.window(there, later=own)  # The Wi-Fi of the PC came by itself.
        self.assertEqual((seen["title"], self.code), ("Step 1 of 2: join the Wi-Fi", self.FIRST))
        seen, _ = self.window(there, later={"endpoints": [self.HOME, self.CABLE]})
        self.assertEqual((seen["title"], seen["address"]), ("Scan with your phone", self.HOME["url"]))
        seen, _ = self.window(there, clicks=["next"], later={"endpoints": [self.HOME, self.CABLE]})
        self.assertEqual(seen["address"], self.CABLE["url"])  # What the player has chosen stays.
        seen, _ = self.window({**there, "endpoints": [self.HOME]}, later={"endpoints": [self.OWN, self.HOME], "wifi": self.ON})
        self.assertEqual(seen["address"], self.HOME["url"])  # And so does the code of a network in which phones are.

    def test_the_first_code_joins_the_wifi_and_the_second_opens_third_hand(self):
        there = {"endpoints": [self.OWN], "link": "ready"}
        seen, _ = self.window({**there, "wifi": self.ON})
        self.assertEqual((seen["title"], seen["next"], self.code), ("Step 1 of 2: join the Wi-Fi", "Already joined", self.FIRST))
        self.assertEqual(seen["hint"], "Scan this with your phone. The Wi-Fi has no internet, and that is fine. If the phone asks, stay connected.")
        self.assertEqual((seen["pinLabel"], seen["pin"], "Third Hand K7" in seen["byHand"]), ("Password", "abcdefgh2345", True))
        self.assertNotIn("addressLine", seen)
        self.assertNotIn("network", seen)
        joined = {**there, "wifi": {**self.ON, "phones": 1}}
        for args in ((joined,), ({**there, "wifi": self.ON}, ["next"])):  # Windows says that a phone has joined, or the player does.
            seen, _ = self.window(*args)
            self.assertEqual((seen["title"], seen["next"]), ("Step 2 of 2: open Third Hand", "Join another phone"))
            self.assertEqual((seen["hint"], self.code), (f"Scan this one too. {self.NO_DATA} Keep this code private.", "/api/qr.svg?role=control" + self.SECOND))
            self.assertEqual((seen["address"], "addressLine" in seen, seen["pinLabel"]), (self.OWN["url"], True, "Controller PIN"))
            self.assertNotIn("network", seen)  # There is only one.
        seen, _ = self.window(joined, clicks=["next"])
        self.assertEqual((seen["title"], self.code), ("Step 1 of 2: join the Wi-Fi", self.FIRST))
        seen, _ = self.window(joined, clicks=["next"], later={"wifi": {**self.ON, "phones": 2}})
        self.assertEqual(seen["title"], "Step 2 of 2: open Third Hand")
        seen, _ = self.window({**joined, "link": "blocked"})
        self.assertEqual(seen["hint"], "First allow phone connections, then scan.")

    def test_the_band_and_the_camera_phone_join_first_too(self):
        film = {"on": True, "firewall_ok": True, "ready": False, "here": False, "text": "", "folder": "", "addresses": [self.OWN["ip"]]}
        there = {"endpoints": [self.OWN], "link": "ready", "wifi": {**self.ON, "phones": 1}, "camera": film}
        for who, title, picture in (("band", "Step 2 of 2: open the band view", "/api/qr.svg?role=band" + self.SECOND),
                                    ("camera", "Step 2 of 2: scan with the phone that films", "/api/qr.svg?role=camera&text=192.168.137.1")):
            seen, _ = self.window(there, clicks=[who])
            self.assertEqual((seen["title"], self.code, "steps" in seen), ("Step 1 of 2: join the Wi-Fi", self.FIRST, False))
            seen, _ = self.window(there, clicks=[who], later={"wifi": {**self.ON, "phones": 2}})
            self.assertEqual((seen["title"], self.code, "steps" in seen), (title, picture, who == "camera"))
            self.assertIn(self.NO_DATA, seen["hint"])
            seen, _ = self.window(there, clicks=[who, "control"])
            self.assertEqual(seen["title"], "Step 2 of 2: open Third Hand")
        seen, _ = self.window({**there, "camera": {**film, "here": True}}, clicks=["camera"])
        self.assertEqual((seen["title"], "next" in seen), ("The camera phone is here", False))
        seen, _ = self.window({**there, "camera": {**film, "on": False}}, clicks=["camera"])
        self.assertEqual((seen["title"], "next" in seen, "code" in seen), ("Film with a second phone", False, False))
        seen, _ = self.window({**self.NOWHERE, "camera": {**film, "addresses": []}}, clicks=["camera"])
        self.assertEqual((seen["noNet"], "wifiOffer" in seen, "title" in seen, "steps" in seen), ("No Wi-Fi here?", True, False, False))

    def test_beside_another_network_it_is_one_more_way(self):
        """A guest Wi-Fi often keeps phones and PC apart. Then the codes are for the Wi-Fi that he just asked for."""
        there = {"endpoints": [self.HOME], "link": "ready", "wifi": self.OFF}
        seen, _ = self.window(there)
        self.assertEqual((seen["title"], "wifiMore" in seen, "wifiOffer" in seen), ("Scan with your phone", True, False))
        both = {"endpoints": [self.HOME, self.OWN], "wifi": self.ON}
        for later in (both, {**both, "endpoints": [self.HOME]}):  # Its address can come a moment later.
            seen, _ = self.window(there, clicks=["wifiOnToo"], replies={"wifi-on": {"ok": True}}, later=later)
            self.assertEqual((self.calls[0][0], seen["title"], self.code), ("/api/local/wifi-on", "Step 1 of 2: join the Wi-Fi", self.FIRST))
            self.assertNotIn("wifiMore", seen)
        seen, _ = self.window({**there, **both})  # He chose the other network again, or this window was opened later.
        self.assertEqual((seen["title"], "network" in seen, "next" in seen), ("Scan with your phone", True, False))

    def test_what_is_in_the_way_is_said_once_with_what_helps(self):
        for reason, button, opens in (("off", "Open Wi-Fi settings", "wifi-settings"), ("busy", "Open hotspot settings", "hotspot-settings"),
                                      ("failed", None, None), ("missing", None, None)):
            with self.subTest(reason):
                why = {**self.OFF, "reason": reason, "why": WIFI_WHY[reason]}
                refused = {"ok": False, "error": {"code": "refused", "message": WIFI_WHY[reason]}}
                seen, _ = self.window(self.NOWHERE, clicks=["wifiOn"], replies={"wifi-on": refused}, later={"wifi": why})
                self.assertEqual((seen["hint"], seen["wifiOn"], seen["feedback"]), (WIFI_WHY[reason], "Try again", ""))
                self.assertEqual(seen.get("wifiFix"), button)
                if button:
                    self.window({**self.NOWHERE, "wifi": why}, clicks=["wifiFix"])
                    self.assertEqual(self.calls, [["/api/local/" + opens, "{}"]])
                seen, _ = self.window({"endpoints": [self.HOME], "wifi": self.OFF}, clicks=["wifiOnToo"], replies={"wifi-on": refused},
                                      later={"wifi": why})
                self.assertEqual((seen["feedback"], seen["wifiOnToo"], seen["title"]), (WIFI_WHY[reason], "Try again", "Scan with your phone"))

    def test_whoever_comes_back_from_the_settings_has_nothing_more_to_click(self):
        off = {**self.NOWHERE, "wifi": {**self.OFF, "reason": "off", "why": WIFI_WHY["off"]}}
        asked, settings = ["/api/local/wifi-on", "{}"], ["/api/local/wifi-settings", "{}"]
        seen, _ = self.window(off, clicks=["wifiFix", "back"])
        self.assertEqual((self.calls, seen["wifiOn"]), ([settings, asked], "Making the Wi-Fi…"))
        # A radio that was turned on a moment ago isn't there at once.
        seen, _ = self.window(off, clicks=["wifiFix", "back"], replies={"wifi-on": {"ok": False}})
        self.assertEqual((self.calls, seen["wifiOn"], seen["hint"]), ([settings] + [asked] * 5, "Try again", WIFI_WHY["off"]))
        self.window(off, clicks=["back"])
        self.assertEqual(self.calls, [])  # He was somewhere else.
        self.window(off, clicks=["wifiOn"], replies={"wifi-on": {"ok": False}})
        self.assertEqual(self.calls, [asked])
        self.window({"endpoints": [self.HOME], "wifi": off["wifi"]}, clicks=["wifiFix", "back"])
        self.assertEqual(self.calls, [settings])  # The PC has found its Wi-Fi.
        # Once there was a way, coming back means nothing more.
        for way in ({"endpoints": [self.OWN], "wifi": self.ON}, {"endpoints": [self.HOME]}):
            self.window(off, clicks=["wifiFix", way, off, "back"])
            self.assertEqual(self.calls, [settings])

    def test_the_wifi_that_is_on_says_so_and_can_be_turned_off(self):
        there = {"endpoints": [self.OWN], "link": "ready"}
        for phones, text in ((0, "No phone is in it yet."), (1, "1 phone is in it."), (3, "3 phones are in it.")):
            seen, _ = self.window({**there, "wifi": {**self.ON, "phones": phones}}, clicks=["wifiOff"])
            self.assertEqual((seen["wifiText"], "wifiOff" in seen), ("Its name is Third Hand K7. " + text, True))
            self.assertEqual(self.calls, [["/api/local/wifi-off", "{}"]])
        seen, _ = self.window({**there, "wifi": self.OFF})
        self.assertNotIn("wifiText", seen)
        self.assertNotIn("wifiOff", seen)

    def test_only_what_can_be_put_right_on_the_pc_is_said_about_the_internet(self):
        for status, text in WHY.items():
            with self.subTest(status):
                seen, _ = self.window(internet_probe={"status": status, "text": text})
                self.assertEqual(seen.get("internet"), "New songs: " + text if status in ("login", "clock", "certificate") else None)
                self.assertIn(text, seen["diagnostics"])
        seen, _ = self.window()
        self.assertNotIn("internet", seen)

    BLOCKED = {"demo": False, "firewall_ok": False, "phone_link": {"status": "blocked", "firewall": "closed"}}

    def test_windows_asks_once_by_itself_and_the_window_says_what_to_click(self):
        seen, lights = self.window({"ask": True}, **self.BLOCKED)
        self.assertEqual(self.calls, [["/api/local/firewall", '{"once":true}']])
        self.assertEqual((seen["route"], seen["netStatus"], seen["feedback"]), ("Windows asks now", "Click Yes, so phones can connect.", ""))
        self.assertNotIn("allow", seen)
        self.assertNotIn("netRow", lights)
        seen, _ = self.window({"ask": True}, clicks=["rescan"], replies={"detect": {"ok": True}}, **self.BLOCKED)
        self.assertEqual((len(self.calls), seen["route"]), (2, "Windows asks now"))  # Another answer is not the one of Windows.

    def test_the_code_says_what_comes_before_it(self):
        """It stays there, because the rules could be read wrongly, and then a phone gets in all the same."""
        for link, hint in (("blocked", "First allow phone connections, then scan."), ("ready", "Join the same network as this PC. Keep this code private.")):
            seen, _ = self.window({"link": link})
            self.assertEqual((seen["hint"], "code" in seen), (hint, True))
        for allowed, hint in ((False, "First allow the camera phone, then scan."), (True, "")):
            film = {"on": True, "firewall_ok": allowed, "ready": False, "here": False, "text": "", "folder": "", "addresses": ["192.168.1.20"]}
            seen, _ = self.window({"camera": film}, clicks=["camera"])
            self.assertEqual((seen["hint"], "code" in seen), (hint, True))

    def test_after_a_no_one_click_brings_the_question_back(self):
        seen, _ = self.window({"ask": False}, **self.BLOCKED)
        self.assertEqual(self.calls, [])
        blocked = "Phones can’t connect yet", "Windows keeps them out. Click the button, then Yes."
        self.assertEqual((seen["route"], seen["netStatus"], "allow" in seen), (*blocked, True))
        seen, _ = self.window({"ask": False}, clicks=["allow"], **self.BLOCKED)
        self.assertEqual((self.calls, seen["route"]), ([["/api/local/firewall", "{}"]], "Windows asks now"))
        for reply, feedback in (({"ok": True, "firewall_ok": False}, ""),  # The row says all there is to say after a no.
                                ({"ok": False, "error": {"code": "refused", "message": "Ask whoever looks after it."}}, "Ask whoever looks after it.")):
            seen, _ = self.window({"ask": False}, clicks=["allow"], replies={"firewall": reply}, **self.BLOCKED)
            self.assertEqual((seen["route"], seen["netStatus"], "allow" in seen, seen["feedback"]), (*blocked, True, feedback))

    def test_a_rule_for_some_networks_is_not_called_a_closed_door(self):
        seen, _ = self.window(**dict(self.BLOCKED, phone_link={"status": "blocked", "firewall": "partly"}))
        self.assertEqual((seen["route"], seen["netStatus"], "allow" in seen),
                         ("Phones can’t connect everywhere", "Windows lets them in only in some networks. Click the button, then Yes.", True))

    def test_a_port_that_is_not_open_for_phones_is_not_called_ready(self):
        seen, lights = self.window(phone_link={"status": "down", "firewall": "open"})
        self.assertEqual((seen["route"], seen["netStatus"], "allow" in seen, "netRow" in lights),
                         ("Phones can’t connect", "Quit Third Hand and open it again.", False, False))

    def test_a_question_for_the_camera_is_announced(self):
        self.assertEqual(self.window({"camera": {"on": False}}, clicks=["camOn"])[0]["feedback"], "Turning on the camera. If Windows asks, click Yes.")

    def test_one_button_brings_the_question_for_the_phones_and_the_camera(self):
        closed = {"on": True, "firewall_ok": False, "ready": False, "here": False, "text": "", "folder": "", "addresses": []}
        seen, _ = self.window({"camera": closed})
        self.assertEqual((seen["camText"], "camAllow" in seen, "allow" in seen),
                         ("Windows keeps the camera phone out. Click the button, then Yes.", True, False))
        seen, _ = self.window({"camera": closed}, clicks=["camAllow"])
        self.assertEqual((self.calls, seen["camText"], "camAllow" in seen, seen["feedback"]),
                         ([["/api/local/firewall", "{}"]], "Windows asks now. Click Yes, so the camera phone can connect.", False, ""))
        seen, _ = self.window({"camera": closed, "link": "blocked"}, **self.BLOCKED)
        self.assertEqual((seen["camText"], "camAllow" in seen, "allow" in seen),
                         ("The camera phone can connect as soon as you allow phone connections.", False, True))
        seen, _ = self.window({"camera": dict(closed, addresses=["192.168.1.20"]), "link": "blocked"}, clicks=["camera"], **self.BLOCKED)
        self.assertEqual(seen["hint"], "First allow phone connections, then scan.")  # The same words as on that button.

    def test_a_script_that_needs_repair_has_no_green_light(self):
        """Somebody's own AbletonOSC that brings our part of it along works."""
        for bridge in (False, True):
            _, lights = self.window(demo=False, bridge=bridge, osc_install={"ok": True, "status": "custom_script"})
            self.assertEqual("oscRow" in lights, bridge)

    def test_a_phone_that_gets_no_answer_is_not_told_that_its_network_is_wrong(self):
        """Its page came from the PC, so nobody knows which of the two went away. And iOS alone would wait a minute for an answer."""
        script = re.search("<script>(.*?)</script>", (ROOT / "pair.html").read_text(encoding="utf-8"), re.S)[1]
        for fetch in ("Promise.reject(new TypeError('Load failed'))", "new Promise(function() {})"):
            done = subprocess.run(["node", "-e", """
                var nodes = {}, wait = setTimeout, document = {getElementById: function(id) { return nodes[id] = nodes[id] || {value: '123 456', select: function() {}}; }};
                setTimeout = function(then, ms) { wait(then, ms / 100); };
                function fetch() { return %s; }
                %s
                nodes.form.onsubmit({preventDefault: function() {}});
                wait(function() { console.log(nodes.error.textContent, nodes.go.disabled); }, 150);
            """ % (fetch, script)], capture_output=True, text=True, encoding="utf-8")
            self.assertEqual((done.stdout.strip(), done.stderr),
                             ("The PC doesn’t answer. Third Hand has to be open there, and this phone in the same network. false", ""))

    NO_CHORE = re.compile(r"(?i)powershell|\bcmd\b|command (prompt|line)|terminal|\bpip\b|\.ps1|\bscripts?\b|\bport\b|--port|firewall|packet|"
                          r"\b(sent|received) \d|127\.0\.0\.1")

    def test_no_state_sends_the_player_to_a_terminal_a_script_a_port_or_the_firewall(self):
        rows = [{}, self.BLOCKED, {"rig_notice": "Your saved rig is in use by another app."}]
        for status in ("live_running", "custom_script", "linked_script", "library_offline", "bundle_missing", "bundle_invalid", "blocked", "io_error"):
            for ok in (True, False):
                rows.append({"osc_install": {"ok": ok, "status": status, "path": r"D:\Library\Remote Scripts\AbletonOSC", "configured": True}})
        for health in rows:
            with self.subTest(health=health):
                seen, _ = self.window(**{"demo": False, **health})
                texts = {name: text for name, text in seen.items() if name != "diagnostics"}
                self.assertEqual([text for text in texts.values() if self.NO_CHORE.search(text)], [])
                self.assertNotIn("undefined", str(texts))

    def test_an_iphone_that_does_not_know_focus_visible_loses_no_other_look(self):
        """Safari before 15.4 leaves out the whole rule. A knob then showed its name and its value on top of each other."""
        style = "".join(re.findall("<style>(.*?)</style>", (ROOT / "ui.html").read_text(encoding="utf-8"), re.S))
        rules = [rule.split(",") for rule in re.findall(r"([^{}]+)\{", re.sub(r"/\*.*?\*/", "", style, flags=re.S)) if ":focus-visible" in rule]
        self.assertGreater(len(rules), 3)
        self.assertEqual([rule for rule in rules if not all(":focus-visible" in name for name in rule)], [])

    def test_no_page_and_no_message_sends_anybody_to_a_terminal(self):
        for name in ("camera_setup.html", "connect.html", "pair.html"):
            source = (ROOT / name).read_text(encoding="utf-8")
            markup, script = re.split("<body[^>]*>", source)[1].split("<script>")
            script = re.sub(r"(?m)(^|\s)//.*$", "", script)
            texts = re.findall(r">([^<>]+)<", markup) + [text for text in re.findall(r"'((?:[^'\\\n]|\\.)*)'", script) if " " in text]
            self.assertEqual([text for text in texts if self.NO_CHORE.search(text)], [], name)
        for name in ("api.py", "certificates.py", "connectivity.py", "new_version.py", "self_update.py", "setup.py", "stagerig_app.py"):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            notes = {id(node.body[0].value) for node in ast.walk(tree) if hasattr(node, "body") and isinstance(node.body, list) and node.body
                     and isinstance(node.body[0], ast.Expr)}
            # Who types an option gets an answer about that option.
            notes |= {id(word) for node in ast.walk(tree) if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "error" for word in node.args}
            sentences = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
                         and id(node) not in notes and re.search(r"[a-z]{2} [a-z]{2,}.*\.", node.value)]
            self.assertEqual([text for text in sentences if self.NO_CHORE.search(text)], [], name)


class PackagingTests(unittest.TestCase):
    def test_the_page_key_changes_with_every_page_file(self):
        key = server.page_key()
        self.assertRegex(key, "^[0-9a-f]{8}$")
        read = Path.read_bytes
        for name in ("ui.html", "song.js", "song.css", "band.html"):
            with patch.object(Path, "read_bytes",
                              lambda path: read(path) + (b" " if path.name == name else b"")):
                self.assertNotEqual(server.page_key(), key, name)

    def test_the_song_pages_are_packaged(self):
        build = (ROOT / "scripts/build-exe.ps1").read_text(encoding="utf-8")
        for name in ("song.js", "song.css", "band.html"):
            self.assertTrue((ROOT / name).is_file())
            self.assertIsNotNone(re.search(re.escape(f"$root\\{name};."), build), name)


if __name__ == "__main__":
    unittest.main()
