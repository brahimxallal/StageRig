"""From a tap to Live: what becomes of a request, whatever happens in between.

The library, LiveSongs and the audio process are the real ones. Live itself and the add-on's tools are stand-ins.
"""

import json
from pathlib import Path
import random
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from jobs import JobStore  # noqa: E402
import library as lib  # noqa: E402
import song  # noqa: E402
import studio  # noqa: E402
from studio_device import save_device  # noqa: E402
from test_worker import behave, log, ready_studio  # noqa: E402


class Clock:
    """The real time, and tests can jump ahead."""

    def __init__(self):
        self.ahead = 0.0

    def __call__(self):
        return time.monotonic() + self.ahead


class Live:
    """Third Hand's part inside Live. It answers when the test says so, as a packet that arrives later."""

    def __init__(self):
        self.session, self.n, self.plays, self.playing, self.taking = 1, 0, 0, False, False
        self.files, self.active, self.done, self.inbox = {}, None, [], []
        self.loads, self.sent, self.code, self.slow, self.deaf = [], [], {}, False, False
        self.takes, self.can = 0, ["remove"]
        self.worked = ""  # The file on whose track the player has worked in Live

    def send(self, address, *args):
        self.sent.append((address, *args))
        if address in ("/stagerig/song", "/stagerig/stat*", "/live/song/stop_playing"):
            self.inbox.append((address, args))

    def answer(self):
        """The packets that Live sends now."""
        inbox, self.inbox = self.inbox, []
        if self.deaf:
            return []
        out = []
        for address, args in inbox:
            if address == "/live/song/stop_playing":
                self.playing = False
                out.append(("/live/song/get/is_playing", (0,)))
            elif address == "/stagerig/song":
                if self.slow:
                    self.inbox.append((address, args))
                    continue
                self.work(args[0], json.loads(args[1]))
        return out + [("/live/song/get/is_playing", (int(self.playing),)), self.state()]

    def work(self, number, order):
        if any(done[0] == number for done in self.done):
            return
        code, do = "", order["do"]
        if order["session"] != self.session:
            code = "cancelled"
        elif do in ("load", "prepare", "place"):
            now, along = order.get("play") or order.get("stop"), do == "prepare"
            if self.taking:
                code = "take"
            elif self.playing and not now and not along:
                code = "playing"
            elif order["plays"] != self.plays and not now and not along:
                code = "played"
            elif self.code.get(order["file"], self.code.get("*", "")) not in order["agree"]:
                code = self.code.get(order["file"], self.code.get("*"))
            else:
                self.files[order["file"]] = order
                if do != "prepare":
                    self.active = order
                    self.loads.append(order["title"])
                    self.playing = bool(order.get("play"))
                    self.plays += self.playing
        elif do == "close":
            self.active = None
        elif do == "remove":
            code = "" if not self.takes or "takes" in order["agree"] else "takes"
            if order["file"] == self.worked and "changed" not in order["agree"]:
                code = "changed"
            if not code:
                self.files.pop(order["file"], None)
                self.active = None if self.active and self.active["file"] == order["file"] else self.active
        self.done = (self.done + [[number, code, "gone" if code == "check" else "2" if code == "takes" else ""]])[-8:]

    def state(self):
        self.n += 1
        active = self.active and dict(file=self.active["file"], title=self.active["title"], bpm=self.active["bpm"],
                                      beats=self.active["beats"], meter=self.active["meter"], follows=False, ok=True,
                                      why="", meter_ok=True)
        songs = [[f[9:21], "on" if self.active and self.active["file"] == f else "ready"] for f in self.files]
        return ("/stagerig/stat_song", (1, json.dumps(dict(
            session=self.session, n=self.n, plays=self.plays, free=not self.playing and not self.taking,
            take=self.taking, clip=True, data=True, active=active,
            songs=songs, more=0, found=[], work=None, done=self.done, can=self.can))))


class World:
    """A PC with Third Hand, Live and the add-on."""

    def __init__(self, folder, addon=True, disk=False, **plan):
        self.root, self.clock, self.live = Path(folder), Clock(), Live()
        self.rig = SimpleNamespace(
            lock=threading.RLock(), connected=True, is_playing=False, tempo=120.0, data={"songs": []}, send_osc=self.live.send)
        self.jumps = []
        self.rig.performance = SimpleNamespace(recording=False, take="idle", book=[], _has_takes=True, perform=self.perform,
                                               _locate=self.jumps.append)
        self.studio = ready_studio(self.root / "app", **dict(dict(seconds=8), **plan))
        if not addon:
            (self.studio.tools / "installed").unlink()
        self.errors, self.events, self.disk = [], [], disk
        self.start()
        self.library.open()
        self.library.setting("online", True)
        self.hear(self.live.state())
        self.seconds(6)  # Live has stood still for a moment, so nothing has to be gentle to it.

    def start(self):
        """Third Hand starts. It knows what stands on the disk. The list of jobs is only there if the test needs it."""
        self.library = lib.Library(self.root / "app" / "library", self.root / "Music")
        self.jobs = JobStore(self.root / "app" / "jobs.db" if self.disk else None,
                             lambda event, **more: self.events.append(dict(more, event=event)))
        self.jobs.open()
        self.songs = song.Songs(self.rig, self.library, self.studio, clock=self.clock, jobs=self.jobs)
        self.songs.carrier.drives = lambda: []
        self.songs.log = lambda error, **more: self.errors.append(repr(error))

    def close(self):
        self.songs.close()
        self.jobs.close()

    def restart(self):
        self.close()
        self.studio.worker.closed = self.studio.ears.closed = False
        self.start()
        self.hear(self.live.state())

    def perform(self, intent):
        assert intent == {"type": "stop"}
        self.rig.is_playing = False
        self.live.send("/live/song/stop_playing")
        return True

    def hear(self, *packets):
        with self.rig.lock:
            for address, args in packets:
                if address == "/live/song/get/is_playing":
                    self.rig.is_playing = bool(args[0])
                self.songs.receive(address, args)

    def step(self, poll=False):
        """Live's packets arrive, and a second passes if the test says so."""
        self.hear(*self.live.answer())
        if poll:
            with self.rig.lock:
                self.songs.poll()

    def seconds(self, count):
        for _ in range(count):
            self.clock.ahead += 1
            self.step(poll=True)

    def until(self, check, limit=10):
        end, polled = time.monotonic() + limit, 0.0
        while time.monotonic() < end:
            now = time.monotonic()
            self.step(poll=now - polled > 0.2)
            polled = now if now - polled > 0.2 else polled
            value = check()
            if value:
                return value
            time.sleep(0.005)
        raise AssertionError("Waited too long. Next: %s, errors: %s" % (self.next, self.errors))

    def idle(self):
        """Nobody works, and nothing could start now."""
        with self.songs.lock:
            return all(lane.job is None and self.songs._pick(lane) is None for lane in self.songs.lanes)

    def settle(self):
        """Nothing is left to do."""
        self.until(lambda: self.idle() and not self.live.inbox)

    def play(self):
        self.live.playing, self.live.plays = True, self.live.plays + 1
        self.hear(("/live/song/get/is_playing", (1,)), self.live.state())

    def stop(self):
        self.live.playing = False
        self.hear(("/live/song/get/is_playing", (0,)), self.live.state())

    def at(self, beat):
        self.hear(("/stagerig/position", (float(beat), 120.0, 1)))

    def tap(self, do, **body):
        return self.songs.do(dict(body, do=do))

    def load(self, text, **body):
        return self.tap("load", text=text, **body)["id"]

    def save(self, *titles):
        """Songs that are prepared, as after an evening with the add-on. Live has none of them."""
        out = []
        for title in titles:
            self.load(title)
            self.until(lambda: self.active == title)
            out.append(self.songs.now()["active"]["rendition"])
        self.live.active, self.live.files = None, {}
        self.live.loads.clear()
        self.step()
        self.settle()
        return out

    def separates(self):
        return self.studio.ears.phase == "separating" and self.studio.ears.alive()

    def prepared(self):
        """The recordings that were heard, one after the other."""
        return [row[1] for row in log(self.studio) if row[0] == "prepare"]

    def fetched(self):
        """The recordings that were only downloaded, one after the other."""
        return [row[1] for row in log(self.studio) if row[0] == "fetch"]

    def row(self, n=0):
        return self.songs.home()["set"]["songs"][n]

    def orders(self, *kinds):
        """What Live was asked to do with songs."""
        said = [json.loads(m[2]) for m in self.live.sent if m[0] == "/stagerig/song"]
        return [order for order in said if order["do"] in kinds]

    @property
    def now(self):
        return self.songs.now()

    @property
    def next(self):
        return self.songs.now()["next"]

    @property
    def active(self):
        active = self.songs.now()["active"]
        return active and active["title"]


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True) if sys.version_info > (3, 10) \
            else tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / "Bühne 音楽"
        for patcher in (patch.object(studio, "WINDOWS", True), patch.object(studio, "STEM", None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def world(self, **plan):
        world = World(self.folder, **plan)
        self.addCleanup(lambda: world.close())
        self.addCleanup(lambda: self.assertEqual(world.errors, []))
        return world

    def later(self, w, **body):
        """The tap waits for Live, so it runs beside the test."""
        out = []

        def tap():
            try:
                out.append(w.tap("delete", **body))
            except ValueError as error:
                out.append(error)
        thread = threading.Thread(target=tap)
        thread.start()
        w.until(lambda: not thread.is_alive())
        thread.join()
        return out[0]



class DeleteTests(Case):
    def test_a_song_that_is_on_leaves_live_and_the_pc(self):
        w = self.world()
        version, _ = w.save("Alpha", "Beta")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        wav = w.library.output / w.library.version(version)["file"]
        self.assertTrue(wav.is_file())
        self.assertTrue(self.later(w, rendition=version)["ok"])
        w.until(lambda: w.library.version(version) is None)
        w.settle()
        self.assertEqual((w.live.files, w.active, wav.exists()), ({}, None, False))

    def test_a_deleted_song_is_gone_from_every_list(self):
        w = self.world()
        version, _ = w.save("Alpha", "Beta")
        for title in ("Alpha", "Beta"):
            w.tap("set", op="add", text=title)
        w.tap("set", op="new", name="Second")
        w.tap("set", op="add", text="Alpha")

        def lists():
            return [[row["title"] for row in w.library.items(entry["id"])] for entry in w.library.lists()]
        self.assertEqual(lists(), [["Alpha", "Beta"], ["Alpha"]])
        self.assertTrue(self.later(w, rendition=version)["ok"])
        self.assertEqual(lists(), [["Beta"], []])

    def test_a_song_that_stays_keeps_its_place_in_the_list(self):
        w = self.world()
        version, = w.save("Alpha")
        w.tap("set", op="add", text="Alpha")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.live.takes = 2
        self.assertEqual(self.later(w, rendition=version).code, "refused")
        self.assertEqual([row["version"] for row in w.library.items(w.library.current())], [version])

    def test_a_song_that_waits_to_be_heard_takes_its_job_along(self):
        w = self.world()
        w.play()  # So nobody listens to it yet.
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["live"] and w.jobs.active())
        w.stop()
        self.assertTrue(self.later(w, rendition=w.row()["rendition"])["ok"])
        w.settle()
        self.assertEqual((w.live.files, w.jobs.active(), w.now["jobs"]), ({}, [], []))

    def test_a_song_with_takes_asks_first(self):
        w = self.world()
        version, = w.save("Alpha")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.live.takes = 2
        no = self.later(w, rendition=version, tap="t1")
        self.assertEqual((str(no), no.code, no.details), ("This song has 2 takes. They stay in Live, muted.", "refused", {"agree": "takes"}))
        self.assertIsNotNone(w.library.version(version))
        self.assertTrue(self.later(w, rendition=version, agree=no.details["agree"], tap="t2")["ok"])
        w.until(lambda: w.library.version(version) is None)

    def test_while_live_plays_or_records_it_stays(self):
        w = self.world()
        version, = w.save("Alpha")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.play()
        no = self.later(w, rendition=version)
        self.assertEqual((str(no), no.code), ("Live is playing. Stop it first.", "refused"))
        w.live.playing, w.live.taking = False, True
        w.stop()
        no = self.later(w, rendition=version)
        self.assertEqual((str(no), no.code), ("Finish the take first.", "recording"))
        self.assertIsNotNone(w.library.version(version))

    def test_a_song_that_is_not_in_live_goes_at_once(self):
        w = self.world()
        version, = w.save("Alpha")
        w.play()  # Another song plays, that is no reason to wait.
        self.assertTrue(self.later(w, rendition=version)["ok"])
        w.until(lambda: w.library.version(version) is None)

    def test_nobody_looks_for_the_chords_of_a_deleted_song(self):
        w = self.world(stay=["*", "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.active == "Alpha" and w.now["jobs"] and w.now["jobs"][0]["kind"] == "analysis")
        self.assertTrue(self.later(w, rendition=w.row()["rendition"])["ok"])
        w.until(lambda: not w.now["jobs"], 5)
        w.settle()
        self.assertEqual((w.live.files, w.library.drafts(), w.jobs.active()), ({}, [], []))

    def test_the_next_song_can_be_deleted_too(self):
        w = self.world()
        one, two = w.save("Alpha", "Beta")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.play()
        w.load("Beta")
        self.assertEqual(w.next["title"], "Beta")
        self.assertTrue(self.later(w, rendition=two)["ok"])
        w.until(lambda: w.library.version(two) is None)
        self.assertIsNone(w.next)


class NewSongTests(Case):
    def test_a_new_title_is_found_prepared_and_loaded_by_itself(self):
        w = self.world(step=0.02)
        seen = []
        w.songs.changed = lambda what: seen.append(what)
        number = w.load("Alpha")
        self.assertEqual((w.next["id"], w.next["title"], w.next["can_cancel"]), (number, "Alpha", True))
        w.until(lambda: w.next and w.next["phase"] == "downloading" and w.next["percent"])
        self.assertIsNone(w.now["active"])
        w.until(lambda: w.active == "Alpha")
        self.assertIsNone(w.next)
        self.assertEqual(w.live.loads, ["Alpha"])
        self.assertEqual(set(seen), {"now", "library"})

    def test_the_same_tap_twice_is_one_request(self):
        w = self.world(step=0.02)
        first = w.tap("load", text="Alpha", tap="t1")
        self.assertEqual(w.tap("load", text="Alpha", tap="t1"), first)
        w.until(lambda: w.active == "Alpha")
        w.settle()
        self.assertEqual((w.live.loads, len(w.prepared())), (["Alpha"], 1))

    def test_two_threads_with_the_same_tap_get_one_answer(self):
        w = self.world(step=0.02)
        answers = []
        threads = [threading.Thread(target=lambda: answers.append(w.tap("load", text="Alpha", tap="t1"))) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual({a["id"] for a in answers}, {"q_1"})

    def test_a_refused_tap_is_refused_again(self):
        w = self.world()
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "Type a title"):
                w.tap("load", text=" ", tap="t1")

    def test_the_song_in_the_same_key_as_the_running_work_is_not_started_twice(self):
        w = self.world(step=0.05)
        w.load("Alpha")
        w.until(lambda: w.next["percent"])
        w.load("alpha")
        w.until(lambda: w.active == "Alpha")
        w.settle()
        self.assertEqual(len(w.prepared()), 1)


class GateTests(Case):
    def test_gate_2_the_active_song_stays_and_a_replaced_one_never_loads(self):
        """Prepare B while A is on, replace it with C, let the process die, renew the pairing: A stays, B never loads."""
        w = self.world(step=0.03)
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.play()
        w.load("Beta")
        w.until(lambda: w.next["phase"] == "downloading")
        band = w.songs.now("band")
        self.assertEqual((band["active"]["title"], set(band)), ("Alpha", {"seq", "active"}))
        w.load("Gamma")
        w.until(lambda: w.next["phase"] == "downloading")
        w.studio.ears.proc.kill()
        w.songs.forget()
        w.until(lambda: w.next["phase"] == "prepared")
        self.assertEqual((w.next["title"], w.next["button"], w.active), ("Gamma", "Play", "Alpha"))
        w.stop()
        w.seconds(3)
        self.assertEqual((w.live.loads, w.active), (["Alpha"], "Alpha"))
        w.tap("activate", id=w.next["id"], agree=w.next["code"])
        w.until(lambda: w.active == "Gamma")
        self.assertEqual(w.live.loads, ["Alpha", "Gamma"])
        self.assertNotIn("Beta", str(w.library.data["recordings"]))

    def test_gate_4_a_failure_of_the_graphics_card_goes_on_with_the_processor(self):
        w = self.world(step=0.01)
        (w.studio.tools / "stem.onnx").write_bytes(b"x")
        with patch.object(studio, "STEM", ("https://example.com/stem.onnx", "0" * 64, 0)):
            for title, failure in (("Alpha", dict(die=["*", "separating"])), ("Beta", dict(error={"yt:beta0000000": "gpu"}))):
                with self.subTest(title):
                    save_device(w.studio.tools, "dml", "test", w.studio._parts())
                    behave(w.studio, seconds=8, **failure)
                    w.load(title, want={"mute": ["bass"]})
                    w.until(lambda: w.studio.processor()["provider"] == "cpu")
                    behave(w.studio, seconds=8)
                    w.until(lambda: w.active == title)
                    self.assertEqual((w.studio.ears.provider, w.now["studio"]["provider"]), ("cpu", "CPU"))
                    self.assertTrue(w.studio.processor()["reason"].startswith("The graphics card can't separate instruments."))

    def test_gate_4_a_crash_elsewhere_never_changes_the_processor(self):
        w = self.world(step=0.01, die=["*", "beat"])
        save_device(w.studio.tools, "dml", "test", w.studio._parts())
        w.load("Alpha")
        w.until(lambda: w.next["phase"] == "failed")
        self.assertEqual((w.next["text"], w.next["offer"]), (song.WHY["twice"][0], "retry"))
        self.assertEqual((w.studio.processor()["provider"], w.studio.ears.starts), ("dml", 2))

    def test_gate_4_little_space_says_how_much(self):
        w = self.world()
        with patch("studio_device.free", return_value=100_000_000), patch.object(song, "free", return_value=100_000_000):
            w.load("Alpha")
            w.until(lambda: w.next["phase"] == "failed")
        self.assertRegex(w.next["text"], r"^Free at least \d+50 MB on the PC|^Free at least \d+00 MB on the PC")
        self.assertEqual(w.next["offer"], "space")
        w.tap("retry", id=w.next["id"])
        w.until(lambda: w.active == "Alpha")

    def test_gate_4_a_separation_that_fills_the_memory_stops_and_says_so(self):
        self.fills_the_memory()

    def test_gate_4_a_separation_that_waits_for_live_with_the_memory_full_ends_too(self):
        self.fills_the_memory(play=True)

    def test_gate_4_a_separation_waits_until_live_stands_still(self):
        """While Live plays it would only be stopped again, and each time a process has to start."""
        with patch.object(studio, "STEM", ("https://example.com/stem.onnx", "0" * 64, 0)):
            w = self.world(stay=["*", "separating"])
            (w.studio.tools / "stem.onnx").write_bytes(b"x")
            save_device(w.studio.tools, "cpu", "test", w.studio._parts())
            w.load("Alpha", want={"mute": ["bass"]})
            w.until(w.separates)
            behave(w.studio, seconds=8, deaf=True, stay=["*", "separating"])  # It doesn't answer in time, so it is ended.
            w.play()
            w.until(lambda: not w.studio.ears.alive())
            asked = len(w.prepared())
            w.seconds(20)
            w.settle()
            self.assertEqual((len(w.prepared()), w.next["phase"]), (asked, "paused"))
            behave(w.studio, seconds=8)
            w.stop()
            w.seconds(7)
            w.until(lambda: w.next["phase"] == "prepared" or w.active == "Alpha")

    def fills_the_memory(self, play=False):
        with patch.object(studio, "STEM", ("https://example.com/stem.onnx", "0" * 64, 0)):
            w = self.world(step=0.05, steps=20)
            (w.studio.tools / "stem.onnx").write_bytes(b"x")
            save_device(w.studio.tools, "cpu", "test", w.studio._parts())
            with patch.object(song, "memory_tight", side_effect=lambda was: w.separates()):
                w.load("Alpha", want={"mute": ["bass"]})
                w.until(w.separates)
                if play:
                    w.play()
                    w.until(lambda: w.next["phase"] == "paused")
                w.seconds(5)
                w.until(lambda: w.next["phase"] == "failed")
                self.assertEqual((w.next["text"], w.next["offer"]), (song.WHY["memory"][0], "retry"))
                self.assertFalse(w.studio.ears.alive())
                w.seconds(20)
                w.settle()
                self.assertEqual((w.next["phase"], len(w.prepared())), ("failed", 1))
            with patch.object(song, "memory_tight", return_value=False):
                w.stop()
                behave(w.studio, seconds=8)
                w.tap("retry", id=w.next["id"])
                w.until(lambda: w.active == "Alpha")


class TableTests(Case):
    """Every event of the plan's table that is not in the classes above."""

    def test_waveform_reuses_the_local_wav_and_tracks_changes(self):
        import wave

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Bühne 音楽.wav"
            with wave.open(str(path), "wb") as wav:
                wav.setparams((2, 2, 44100, 0, "NONE", ""))
                wav.writeframes(bytes(2048) + b"\x00\x80\0\0" * 512)
            peaks = song.waveform(path, 1)
            self.assertEqual(peaks, [0] * 256 + [255] * 256)
            self.assertIs(song.waveform(path, 1), peaks)
            self.assertIsNot(song.waveform(path, 2), peaks)

    def test_a_saved_song_needs_no_thread_and_no_process(self):
        w = self.world(step=0.01)
        w.save("Alpha")
        w.songs.close()
        w = self.world()
        with patch.object(threading.Thread, "start", side_effect=AssertionError("a thread")), \
                patch("subprocess.Popen", side_effect=AssertionError("a process")):
            answer = w.tap("load", text="alpha")
        self.assertEqual((answer["song"]["next"]["phase"], answer["chart"]["title"]), ("loading", "Alpha"))
        self.assertEqual(json.loads([m for m in w.live.sent if m[0] == "/stagerig/song"][-1][2])["do"], "load")
        w.until(lambda: w.active == "Alpha")

    def test_a_saved_song_answers_while_the_songs_thread_writes(self):
        w = self.world()
        w.save("Alpha")
        free, held = threading.Event(), threading.Event()

        def writer():
            with w.library.files:
                held.set()
                free.wait(10)

        thread = threading.Thread(target=writer)
        thread.start()
        held.wait(5)
        began = time.monotonic()
        w.load("Alpha")
        self.assertLess(time.monotonic() - began, 1)
        free.set()
        thread.join()
        w.until(lambda: w.active == "Alpha")

    def test_a_replaced_song_stops_within_two_seconds(self):
        w = self.world(step={"yt:alpha000000": 0.5}, steps=30, deaf=True)  # A minute for Alpha, and it doesn't listen.
        w.load("Alpha")
        w.until(lambda: w.prepared())
        began = time.monotonic()
        w.load("Beta")
        w.until(lambda: "yt:beta0000000" in w.prepared())
        self.assertLess(time.monotonic() - began, 4)
        w.until(lambda: w.active == "Beta")
        self.assertEqual(w.live.loads, ["Beta"])

    def test_a_new_request_waits_until_live_has_answered_the_running_one(self):
        w = self.world()
        w.save("Alpha", "Beta")
        w.live.slow = True
        w.load("Alpha")
        w.step()
        w.load("Beta")
        w.step()
        self.assertEqual((w.next["title"], w.next["phase"], w.next["can_cancel"]), ("Beta", "loading", False))
        w.live.slow = False
        w.until(lambda: w.active == "Beta")
        self.assertIsNone(w.next)

    def test_cancel_stops_the_work_and_saves_nothing(self):
        w = self.world(start=0.5, step=0.05)
        number = w.load("Alpha")
        w.until(lambda: w.studio.ears.starts)
        w.tap("cancel", id=number)
        self.assertIsNone(w.next)
        w.settle()
        w.tap("cancel", id=number)
        self.assertEqual((w.library.data["versions"], w.live.loads, list((w.root / "Music").iterdir())), ({}, [], []))

    def test_cancel_is_too_late_while_live_loads(self):
        w = self.world()
        w.save("Alpha")
        w.live.slow = True
        number = w.load("Alpha")
        self.assertEqual(w.tap("cancel", id=number)["song"]["next"]["phase"], "loading")
        w.live.slow = False
        w.until(lambda: w.active == "Alpha")

    def test_a_button_of_an_old_picture_is_refused(self):
        w = self.world()
        w.save("Alpha", "Beta")
        w.play()
        old = w.load("Alpha")
        w.load("Beta")
        for do in ("activate", "retry", "full_mix"):
            with self.assertRaisesRegex(ValueError, "This song was replaced."):
                w.tap(do, id=old)

    def test_live_ran_since_the_tap_so_the_song_waits_for_a_button(self):
        w = self.world(step=0.05)
        number = w.load("Alpha")
        w.until(lambda: w.next["percent"])
        w.play()
        w.stop()
        w.until(lambda: w.next["phase"] == "prepared")
        w.seconds(2)
        self.assertEqual((w.live.loads, w.next["button"]), ([], "Play"))
        w.tap("activate", id=number, agree=w.next["code"])
        w.until(lambda: w.active == "Alpha")

    def test_a_lost_connection_another_set_and_a_renewed_pairing_take_the_permission(self):
        for event in ("reset", "set", "forget"):
            with self.subTest(event):
                w = self.world(step=0.05)
                title = event.title()
                w.load(title)
                w.until(lambda: w.next["percent"])
                if event == "set":
                    w.live.session += 1
                elif event == "forget":
                    w.songs.forget()
                else:
                    with w.rig.lock:
                        w.songs.reset()
                w.until(lambda: w.next["phase"] == "prepared")
                w.seconds(2)
                self.assertEqual(w.live.loads, [])
                w.tap("activate", id=w.next["id"], agree=w.next["code"])
                w.until(lambda: w.active == title)
                w.songs.close()

    def test_a_question_of_live_is_shown_and_answered(self):
        w = self.world()
        version, = w.save("Alpha")
        w.live.code[w.library.version(version)["file"]] = "check"
        number = w.load("Alpha")
        w.until(lambda: w.next["code"] == "check")
        self.assertEqual((w.next["text"], w.next["button"], w.next["text_no"]),
                         ("The recording of this song was removed in Live.", "Add a new copy", 1))
        w.live.code.clear()
        w.tap("activate", id=number, agree="check")
        w.until(lambda: w.active == "Alpha")

    def test_a_choice_is_remembered_for_the_typed_text(self):
        entries = [dict(id=c * 11, title="Alpha" + t, channel="Band", duration=200) for c, t in (("a", " (Audio)"), ("b", ""))]
        w = self.world(entries={"alpha": entries})
        w.load("alpha")
        w.until(lambda: w.active)
        self.assertEqual(w.prepared(), ["yt:aaaaaaaaaaa"])
        w.play()
        w.load("alpha")
        self.assertIsNone(w.next)  # It is on already.
        w.stop()
        w.live.slow = True
        item = w.tap("grab", text="alpha")["item"]
        choices = w.tap("others", item=item)["choices"]
        self.assertEqual([c["title"] for c in choices], ["Alpha"])  # The one that was taken isn't offered again.
        w.live.slow = False
        w.tap("load", text="Alpha", choice=choices[0]["id"])
        w.until(lambda: len(w.prepared()) == 2 and w.next is None)
        w.settle()
        self.assertEqual(w.library.match("alpha")["source"], "yt:bbbbbbbbbbb")
        self.assertGreaterEqual(len(w.library.match("alpha")["choices"]), 1)

    def test_the_process_dies_once_and_the_request_goes_on(self):
        w = self.world(step=0.1)
        number = w.load("Alpha")
        w.until(lambda: w.next["percent"])
        w.studio.ears.proc.kill()
        w.until(lambda: w.active == "Alpha")
        self.assertEqual((w.studio.ears.starts, number, w.live.loads), (2, "q_1", ["Alpha"]))

    def test_a_song_goes_on_gently_while_live_plays_and_stands_still_during_a_take(self):
        w = self.world(step=0.05, steps=10)
        w.load("Alpha")
        w.until(lambda: w.next["percent"])
        w.play()
        w.rig.performance.recording = True
        w.step(poll=True)
        w.until(lambda: w.next["phase"] == "paused")
        self.assertEqual(w.songs._pace, "hold")
        w.rig.performance.recording = False
        w.until(lambda: w.next["phase"] == "prepared")
        self.assertIn(["pace", "gentle"], log(w.studio))

    def test_reasons_and_their_second_way(self):
        w = self.world(error={"yt:alpha000000": "refused", "yt:beta0000000": "slow", "yt:gamma000000": "nonsense"},
                       entries={"nothing": [], "long": [dict(id="l" * 11, title="long", channel="X", duration=2000)]})
        for text, said, offer in (
            ("Alpha", "This recording can't be downloaded. Choose another version.", ""),
            ("Beta", "The download stopped. Tap Try again.", "retry"),
            ("Gamma", "The song couldn't be prepared. Tap Try again.", "retry"),
            ("nothing", "Nothing found. Add the artist, or paste a link.", ""),
            ("long", "This recording is too long. Choose a shorter one.", ""),
        ):
            with self.subTest(text):
                w.load(text)
                w.until(lambda: w.next["phase"] == "failed")
                self.assertEqual((w.next["text"], w.next["offer"], w.next["can_cancel"]), (said, offer, True))
        behave(w.studio, offline=True)
        w.load("Delta")
        w.until(lambda: w.next["phase"] == "failed")
        self.assertEqual((w.next["text"], w.next["offer"]), ("No internet on the PC. Saved songs still work.", "retry"))
        behave(w.studio, seconds=8)
        number = w.next["text_no"]
        w.tap("retry", id=w.next["id"])
        w.until(lambda: w.active == "Delta")
        self.assertEqual(number, w.songs._said_no)

    def test_what_the_pc_knows_about_its_network_says_more_than_a_failed_download(self):
        w = self.world(error={"yt:alpha000000": "slow", "yt:beta0000000": "refused"})
        w.songs.internet = lambda: "This network wants a login first."
        for text, said, offer in (("Alpha", "This network wants a login first.", "retry"),
                                  ("Beta", "This recording can't be downloaded. Choose another version.", "")):
            with self.subTest(text):
                w.load(text)
                w.until(lambda: w.next["phase"] == "failed")
                self.assertEqual((w.next["text"], w.next["offer"]), (said, offer))

    def test_without_online_search_nothing_leaves_the_pc(self):
        w = self.world()
        w.library.setting("online", False)
        self.assertEqual(w.songs.online("Alpha"), [])
        w.load("Alpha")
        self.assertEqual((w.next["phase"], w.next["offer"]), ("failed", "online"))
        self.assertEqual((w.studio.worker.starts, w.studio.ears.starts), (0, 0))
        w.songs.pc_do({"do": "online", "on": True})  # The request goes on by itself.
        w.until(lambda: w.active == "Alpha")

    def test_the_download_tools_come_by_themselves_and_the_song_loads_only_if_live_was_not_used(self):
        for used in (False, True):
            with self.subTest(used):
                w = self.world(addon=False)
                title = "Used" if used else "Rested"
                wait = threading.Event()

                def install(stop, progress):
                    wait.wait(5)
                    (w.studio.tools / "installed").write_text(json.dumps(dict(pack=studio.PACK_ID)), encoding="utf-8")
                    w.studio.look()

                with patch.object(w.studio, "install", install):
                    w.load(title)
                    self.assertEqual((w.next["phase"], w.now["studio"]["state"]), ("tools", "installing"))
                    if used:
                        w.play()
                        w.stop()
                    wait.set()
                    if used:
                        w.until(lambda: w.next["phase"] == "prepared")
                        w.seconds(2)
                        self.assertEqual(w.live.loads, [])
                    else:
                        w.until(lambda: w.active == title)
                w.songs.close()

    def test_a_changed_file_is_checked_first(self):
        w = self.world()
        version, = w.save("Alpha")
        path = w.root / "Music" / w.library.version(version)["file"]
        w.live.slow = True
        path.touch()
        answer = w.tap("load", text="Alpha")
        self.assertEqual(answer["song"]["next"]["phase"], "checking")
        w.live.slow = False
        w.until(lambda: w.active == "Alpha")
        data = bytearray(path.read_bytes())
        data[-1] ^= 1
        path.write_bytes(data)
        w.load("Alpha")
        w.until(lambda: w.next and w.next["phase"] == "failed")
        self.assertEqual((w.next["text"], w.next["offer"]), ("The recording was changed on this PC.", "retry"))
        w.tap("retry", id=w.next["id"])
        w.until(lambda: w.next is None)
        self.assertNotEqual(w.library.version(version)["file"], path.name)
        self.assertEqual(path.read_bytes(), bytes(data))

    def test_a_missing_recording_shows_its_chart_and_is_made_again(self):
        w = self.world()
        version, = w.save("Alpha")
        path = w.root / "Music" / w.library.version(version)["file"]
        path.unlink()
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        self.assertTrue(path.is_file())
        w.live.active = None
        w.step()
        path.unlink()
        (w.studio.tools / "installed").unlink()
        with patch.object(studio, "WINDOWS", False):  # A PC that can't get the download tools.
            w.studio._state = "none"
            w.load("Alpha")
        self.assertEqual((w.next["phase"], w.next["text"], w.next["offer"], w.next["show"], w.next["rendition"]),
                         ("failed", "The recording is missing on this PC.", "", True, version))
        self.assertTrue(w.songs.chart(version)["chords"])

    def test_a_damaged_chart_is_written_again(self):
        w = self.world()
        version, = w.save("Alpha")
        chart = w.library.root / "charts" / w.library.data["versions"][version]["charts"]["pro"]
        chart.write_bytes(b"{}")
        w.library.pages.clear()
        w.library.read_only, w.library.trouble = True, lib.NEWER  # What Third Hand may only read stays as it is.
        w.load("Alpha")
        self.assertEqual((w.next["phase"], w.next["text"], chart.read_bytes()), ("failed", lib.NEWER, b"{}"))
        w.library.read_only, w.library.trouble = False, ""
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        self.assertTrue(w.songs.chart(version)["chords"])

    def test_a_changed_recording_without_the_add_on_is_not_called_missing(self):
        w = self.world()
        version, = w.save("Alpha")
        with open(w.root / "Music" / w.library.version(version)["file"], "ab") as out:
            out.write(b"x")
        (w.studio.tools / "installed").unlink()
        with patch.object(studio, "WINDOWS", False):
            w.studio._state = "none"
            w.load("Alpha")
        self.assertEqual((w.next["phase"], w.next["text"], w.next["offer"]),
                         ("failed", "The recording was changed on this PC.", ""))

    def test_free_timing_is_said_while_the_song_waits(self):
        w = self.world()
        w.save("Alpha")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.play()
        behave(w.studio, seconds=8, made={"lock": False}, chart={"lock": False})
        w.load("Beta")
        w.until(lambda: w.next["phase"] == "prepared")
        self.assertEqual((w.next["text"], w.next["button"]),
                         ("This song has no steady tempo. The chart follows the recording.", "Play"))

    def test_no_disk_and_no_process_while_a_tap_on_a_pad_would_wait(self):
        w = self.world(step=0.01)
        caught = []

        def audit(event, args):
            if self.auditing and event in ("open", "subprocess.Popen", "os.listdir", "os.scandir", "os.rename", "os.remove",
                                           "os.mkdir", "socket.connect") and args[0] != "/proc/meminfo":
                if w.rig.lock._is_owned() or w.songs.lock._is_owned():
                    caught.append((event, str(args[0])))

        self.auditing = True
        self.addCleanup(setattr, self, "auditing", False)
        sys.addaudithook(audit)
        for title in ("Alpha", "Beta"):
            w.tap("set", op="add", text=title)
        w.load("Zulu")
        w.until(lambda: w.active == "Zulu")
        w.tap("prepare")
        w.tap("grab", text="Gamma")
        w.until(w.idle)
        rows = [row["id"] for row in w.songs.home()["set"]["songs"]][1:]
        w.tap("play", item=rows[1])
        w.until(lambda: w.active == "Beta" and w.live.playing)
        w.tap("others", item=rows[0])
        w.stop()
        w.tap("load", item=rows[0])
        w.until(lambda: w.active == "Alpha")
        w.tap("key", rendition=w.now["active"]["rendition"], rev=w.now["active"]["rev"], tonic=2, mode="major")
        w.tap("set", op="advance", on=True)
        w.play()
        w.at(19.8)
        w.at(20.1)
        w.seconds(3)
        w.until(lambda: w.active == "Beta")
        w.tap("stage")
        w.songs.pc()
        w.songs.find("a")
        w.seconds(30)
        w.songs.forget()
        w.settle()
        self.auditing = False
        self.assertEqual(caught, [])

    def test_closing_ends_the_process_and_leaves_nothing_half_saved(self):
        w = self.world(step=0.05)
        w.load("Alpha")
        w.until(lambda: w.next["percent"])
        proc = w.studio.ears.proc
        w.songs.close()
        w.songs.close()
        self.assertIsNotNone(proc.poll())
        self.assertEqual(list((w.root / "Music").iterdir()), [])


class WalkTests(Case):
    def test_a_random_evening_always_ends_in_a_clean_state(self):
        for seed in range(3):
            with self.subTest(seed=seed):
                w, r = self.world(step=0.004, steps=2), random.Random(seed)
                w.library.setting("advance", bool(seed % 2))
                names = ["Alpha", "Beta", "Gamma", "Delta"]
                for name in names[:3]:
                    w.library.list_add(w.library.current(), {"title": name})
                for _ in range(130):
                    self.one_step(w, r, names)
                    w.step(poll=r.random() < 0.3)
                    self.assertTrue(w.active is None or w.active in names)
                    time.sleep(r.random() * 0.02)
                w.live.slow = w.live.deaf = False
                w.rig.connected, w.rig.performance.recording = True, False
                # A late Play still starts Live. While Live plays, a song waits for a tap, so Live stops after that.
                w.until(lambda: not w.songs.live._out and (not w.next or w.next["phase"] != "loading"))
                w.stop()
                w.load("Zulu")
                w.until(lambda: w.active == "Zulu", 20)
                w.settle()
                self.assertIsNone(w.songs.ask)
                self.assertEqual([lane.job for lane in w.songs.lanes], [None, None])
                self.assertEqual(list((w.root / "Music").glob("*.part")) + list((w.root / "Music").glob(".*.part")), [])
                for version in list(w.library.data["versions"]):
                    self.assertTrue(w.library.verify(version))
                w.songs.close()

    def one_step(self, w, r, names):
        kind, song_ = r.random(), w.next
        try:
            if kind < 0.15:
                w.load(r.choice(names))
            elif kind < 0.27:
                w.tap("grab", text=r.choice(names))
            elif kind < 0.35:
                w.tap("play", item=r.choice(w.library.items(w.library.current()))["id"], go=r.choice(["play", "stop"]))
            elif kind < 0.45 and song_ and song_["id"]:
                w.tap("cancel", id=song_["id"])
            elif kind < 0.55 and song_:
                w.tap("activate", id=song_["id"], agree=song_["code"])
            elif kind < 0.65:
                w.play()
                w.at(r.choice([4, 12, 100]))
            elif kind < 0.78:
                w.stop()
            elif kind < 0.82:
                w.live.deaf = not w.live.deaf
            elif kind < 0.86:
                w.rig.connected = not w.rig.connected
                with w.rig.lock:
                    (w.songs.sync if w.rig.connected else w.songs.reset)()
            elif kind < 0.90 and (w.studio.worker.proc or w.studio.ears.proc):
                (w.studio.ears.proc or w.studio.worker.proc).kill()
            elif kind < 0.93:
                w.songs.forget()
            elif kind < 0.96:
                w.live.session += 1
                w.live.files, w.live.active, w.live.done = {}, None, []
            elif kind < 0.98:
                w.tap("prepare")
            else:
                w.clock.ahead += 3
        except ValueError as refused:
            self.assertTrue(str(refused))
        except AttributeError:
            if w.studio.worker.proc and w.studio.ears.proc:
                raise


if __name__ == "__main__":
    unittest.main()
