"""Live's sound of a take on its way to the video: the arithmetic, and the whole road with a stand-in for Live."""

import json
import random
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

import camera
import cover
from camera import Camera
from performance import Performance
from tests.test_bridge import Stage
from tests.test_performance import rig_stub


def report(**more):
    return {"file": "", "rate": 48000.0, "length": 480000, "start": 64.0, "end": 84.0, "marker": .5, "warped": True,
            "warps": [[0, 0], [32, 16]], "cut": False, "tempo": 120, "times": [[64.0 + 2 * s, 500.25 + s] for s in range(9)],
            **more}


class PlaceTests(unittest.TestCase):
    def test_a_beat_finds_its_place_in_the_file(self):
        for more in ({}, {"warped": False, "marker": .25}):
            second = cover.places(report(**more))
            self.assertAlmostEqual(second(64), .25)
            self.assertAlmostEqual(second(84), 10.25)
        second = cover.places(report(marker=0, warps=[[0, 0], [8, 4], [16, 12]]))  # 120, then 60 beats a minute.
        self.assertEqual([second(beat) for beat in (68, 72, 76, 88)], [2, 4, 8, 20])
        self.assertEqual(cover.line_up(report())["began"], 500)
        self.assertEqual(cover.line_up(report(), ahead=2)["began"], 502)

    def test_the_bars_are_those_of_live_or_of_a_song_with_its_own_timing(self):
        with_bars = report(bar=4, notes="")
        self.assertEqual(cover.line_up(with_bars)["bars"], [.25, 2.25, 4.25, 6.25, 8.25, 10.25])
        self.assertEqual(cover.line_up(dict(with_bars, lines=[60, 64.5, 68.25, 73, 99]))["bars"], [.5, 2.375, 4.75])

    def test_what_makes_no_sense_is_refused(self):
        for more in (dict(warps=[]), dict(warps=[[0, 0]]), dict(warps=[[0, 0], [0, 1]]), dict(cut=True),
                     dict(warps=[[0, 0], [1, float("nan")]]), dict(warped=False, tempo=-1), dict(times=[]),
                     dict(times=[[64 + s, 500 + .51 * s] for s in range(80)])):
            with self.subTest(**more), self.assertRaises(ValueError):
                cover.line_up(report(**more))

    def test_late_readings_and_a_sound_card_with_its_own_clock(self):
        """Simulated: Live tells its place every 60 ms, the script looks every 10 to 25 ms, and 80 ppm of drift."""
        dice = random.Random(3)
        times, now, told = [], 0.0, -1.0
        while now < 240:
            now += .01 + dice.random() * .015
            place = now // .06 * .06
            if place != told:
                told = place
                times.append([64 + (place - .25) * 2, 7000 + place * 1.00008 + (now - place)])
        best = {}
        for beat, clock in times:  # As stagerig_sound.py thins them out.
            slot = int(clock // 2)
            if slot not in best or clock - beat / 2 < best[slot][1] - best[slot][0] / 2:
                best[slot] = [beat, clock]
        line = cover.line_up(report(times=list(best.values())))
        for second in (0, 120, 240):
            self.assertAlmostEqual(line["began"] + line["rate"] * second, 7000 + second * 1.00008, delta=.004)
        self.assertLess(line["unsure"], .005)


class CopyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_only_finished_sound_files_are_copied(self):
        source = self.folder / "Take 1.WAV"
        source.write_bytes(b"RIFF" * 100)
        copy = cover.copy_sound({"file": str(source)}, self.folder / "key.sound")
        self.assertEqual((copy.name, copy.read_bytes()), ("key.wav", source.read_bytes()))
        copy.unlink()
        for name in ("missing.wav", "notes.txt", ""):
            with self.assertRaises(FileNotFoundError):
                cover.copy_sound({"file": str(self.folder / name)}, copy)
        real = cover.shutil.copyfile

        def grows(a, b):
            real(a, b)
            with open(a, "ab") as out:
                out.write(b"more")
        with patch.object(cover.shutil, "copyfile", grows), self.assertRaises(OSError):
            cover.copy_sound({"file": str(source)}, copy)
        self.assertFalse(copy.exists())


class Studio(Stage):
    """Live with the bridge in it, the recorder of the server, and the camera. The phone is played by the test."""

    def __init__(self, test, folder, **options):
        self.p = None
        super().__init__(test, **options)
        self.rig = rig_stub([])
        self.rig.send_osc = self.live.ask
        self.rig.raw_tracks = {0: {"arm": True, "has_midi_input": True, "can_be_armed": True}}
        self.p = Performance(self.rig)
        now = Mock(wraps=time, monotonic=lambda: self.live.now, perf_counter=lambda: self.live.now,
                   time=lambda: self.live.now + 5e8, sleep=lambda s: None)
        for target in (patch.object(camera, "time", now), patch.object(camera, "make_certificate"),
                       patch.object(camera, "POLL", 0), patch("time.monotonic", lambda: self.live.now)):
            target.start()
            test.addCleanup(target.stop)
        self.live.recorded = str(folder / "Recorded")
        self.camera = self.rig.camera = Camera(folder / "camera", [folder / "videos"], started=self.p.film_started)
        self.camera.open([])
        self.talk(hello=True)
        self.p.receive("/live/song/get/cue_points", ["Blue Moon", 64.0, "Fly", 200.0])
        self.p.sync()
        self.run(1.2)
        self.live.ask("/live/song/get/current_song_time")
        self.p.song_time = 64.0

    def receive(self, address, args, way):
        super().receive(address, args, way)
        if self.p:
            self.p.receive(address, list(args))

    def talk(self, **more):
        return self.camera.talk({"page": "a", "phone": "b", "state": "ready", **more})

    def run(self, seconds=30.0, until=None):
        for _ in range(int(round(seconds * 100))):
            if self.live.now - self.asked >= 1:
                self.asked = self.live.now
                if self.p:
                    self.p.poll()
                    self.talk()
                else:
                    self.live.ask("/stagerig/stat*")
            self.live.run(.01)
            if until and until():
                return True
        return until is None

    def film(self):
        """Tap Record, and let the phone answer with its first picture."""
        self.p.perform({"type": "recordTake", "film": True, "bars": 2})
        key = self.talk()["roll"]
        self.began = self.live.now
        self.talk(rolling=key)
        return key

    def bring(self, key, seconds):
        self.camera.piece(key, 0, b"video", seconds)
        self.camera.done({"key": key, "size": 5, "seconds": seconds, "frames": 30, "began": self.began * 1000,
                          "clock": [[self.began * 1000, self.began, 2]]})


class RoadTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "Recorded").mkdir()

    def studio(self, **options):
        return Studio(self, self.folder, **options)

    def record(self, studio, write=True):
        key = studio.film()
        studio.until("recording", 40)
        studio.heard = studio.live.now
        studio.run(6)
        clip = studio.ours()[0].arrangement_clips[-1] if studio.ours() else None
        if clip and write:
            with wave.open(clip.file, "wb") as out:
                out.setparams((2, 3, 48000, 0, "NONE", ""))
                out.writeframes(b"\1\2\3" * 960)
        studio.p.perform({"type": "stopTake"})
        studio.until("playing").run(.2)
        self.wait()
        return key

    @staticmethod
    def wait():
        for thread in threading.enumerate():
            if thread.name == "take-sound":
                thread.join(5)

    def facts(self, studio):
        return json.loads(studio.camera.last.path.with_suffix(".json").read_text())

    def test_video_and_sound_lie_next_to_each_other_with_their_times(self):
        for early in (True, False):  # Whether the video is here before the sound.
            with self.subTest(early=early):
                studio = self.studio()
                if early:
                    with patch.object(studio.camera, "take_sound") as later:
                        key = self.record(studio)
                        self.assertEqual(studio.camera.view()["film"], "Saving the video")
                        studio.bring(key, 12)
                        self.assertEqual(studio.camera.view()["film"], "Saving the sound")
                        self.assertTrue(studio.camera.busy())
                    studio.camera.take_sound(*later.call_args[0])
                    self.wait()
                else:
                    key = self.record(studio)
                    studio.bring(key, 12)
                self.assertIn(studio.camera.view()["film"], (cover.WHY["none"], cover.WHY["studio"]))
                self.assertFalse(studio.camera.busy())
                facts, video = self.facts(studio), studio.camera.last.path
                sound = video.with_suffix(".wav")
                self.assertEqual((facts["sound"]["file"], sound.stat().st_size > 2000), (sound.name, True))
                self.assertIn("Blue Moon", sound.name)
                # Simulated clocks: the song begins as long after the first picture as it really did.
                begins = facts["sound"]["began"] + .125 - facts["began"]
                self.assertAlmostEqual(begins, studio.heard - studio.began, delta=.03)
                studio.until("review").run(.5)
                self.assertEqual(studio.ours(), [])
                self.assertEqual(len(list(video.parent.glob("*"))), 3 if early else 6)

    def test_the_video_moves_with_the_bars_of_the_song(self):
        """A song with its own free timing has its own bars. One that nobody has heard yet has only the place where it begins, and
        then the bars are those of Live, which the count-in was played to."""
        live = [2.0 * n for n in range(4)]  # 120 beats a minute from bar 1, in seconds.
        for lock, rows, bars in ((False, [[0.0, .1], [4.5, 2.3], [8.0, 4.0]], [0.0, 2.25, 4.0]), (False, [[0.0, .1]], live),
                                 (True, [[0.0, .1], [4.0, 2.1]], live)):
            with self.subTest(lock=lock, rows=len(rows)):
                studio = self.studio()
                span = {"id": "v1", "song": "f.wav", "title": "Alpha", "start": 0.0, "end": 200.0}
                studio.rig.songs = Mock(chart=lambda version: {"lock": lock, "map": rows}, live=Mock(span=lambda: span))
                studio.bring(self.record(studio), 12)
                sound = self.facts(studio)["sound"]
                self.assertEqual([round(bar - sound["bars"][0], 2) for bar in sound["bars"]][:4], bars)

    def test_a_cancelled_take_leaves_nothing(self):
        studio = self.studio()
        studio.film()
        studio.until("countIn").run(1)
        studio.p.perform({"type": "stopTake"})
        studio.until("idle").run(1)
        self.assertEqual((studio.ours(), studio.p._sounds, list((self.folder / "videos").glob("*"))), ([], {}, []))

    def test_the_video_is_kept_when_the_sound_is_not(self):
        studio = self.studio(most_tracks=1)
        studio.bring(self.record(studio), 12)
        self.assertEqual(studio.camera.view()["film"],
                         "Video saved, but without the sound of Live. Live has no room for another track.")
        self.assertEqual(self.facts(studio)["sound"], {"why": "Live has no room for another track."})

    def test_a_file_that_cannot_be_copied_stays_in_live(self):
        studio = self.studio()
        studio.bring(self.record(studio, write=False), 12)
        self.assertIn("It is still in Live, on the track Third Hand sound.", studio.camera.view()["film"])
        studio.until("review").run(1)
        self.assertEqual(len(studio.ours()), 1)

    def test_a_bridge_from_before_the_update_records_without_sound(self):
        studio = self.studio()
        del studio.live.manager.osc_server.handlers["/stagerig/sound"]
        studio.p.can_sound = False
        studio.bring(self.record(studio), 12)
        self.assertIn("Close and reopen Ableton Live once.", studio.camera.view()["film"])

    def test_a_live_that_falls_silent_is_not_asked_for_ever(self):
        studio = self.studio()
        with patch.dict(studio.live.manager.osc_server.handlers, {"/stagerig/sound": lambda args: None}):
            studio.bring(self.record(studio), 12)
            studio.run(20)
        self.assertIn("Live did not answer.", studio.camera.view()["film"])
        self.assertFalse(studio.camera.busy())

    def test_sound_that_was_here_before_a_restart_finds_its_video(self):
        studio = self.studio()
        key = self.record(studio)
        again = Camera(self.folder / "camera", [self.folder / "videos"])
        again.open([])
        again.talk({"page": "a", "phone": "b", "state": "ready"})
        studio.camera = again
        studio.bring(key, 12)
        (video,) = (self.folder / "videos").glob("*.mp4")
        self.assertTrue(video.with_suffix(".wav").exists())
        self.assertIn("began", json.loads(video.with_suffix(".json").read_text())["sound"])


if __name__ == "__main__":
    unittest.main()
