"""A phone, a memory library and a script that may answer late."""

import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest

import song
from live_songs import LiveSongs


class Library:
    def version(self, key):
        if key not in ("one", "two", "three"):
            return None
        name = "StageRig-%012x.wav" % (("one", "two", "three").index(key) + 1)
        return dict(id=key, file=name, bytes=16, seconds=30, beats=60, bpm=120, meter=[4, 4],
                    title=key, artist="", key="C", revision="0" * 10)

    def by_file(self, name):
        for key in ("one", "two", "three"):
            if self.version(key)["file"] == name:
                return key


class Decisions(unittest.TestCase):
    def setUp(self):
        self.now = 10
        self.sent = []
        self.changes = []
        self.library = Library()
        self.pc = LiveSongs(lambda *a: self.sent.append(a), self.library,
                            lambda: self.changes.append(self.pc.state()), lambda: self.now)
        self.live = dict(session=1, n=0, plays=0, free=True, clip=True, data=True, active=None,
                         songs=[], work=None, done=[])
        self.read()

    def read(self, **more):
        self.live["n"] += 1
        self.live.update(more)
        self.pc.receive("/stagerig/stat_song", [1, json.dumps(self.live)])

    def active(self, key="one", why=""):
        return dict(self.library.version(key), ok=not why, why=why, follows=False, meter_ok=True)

    def choose(self, key="two", request="q"):
        self.pc.perform("chooseSong", dict(request=request, id=key))

    def tap(self, code="", request="q"):
        self.pc.perform("loadSong", dict(request=request, agree=code))

    def orders(self):
        return [json.loads(a[2])["do"] for a in self.sent if a[0] == "/stagerig/song"]

    def next(self):
        return self.pc.state()["next"]

    def test_ready_is_not_active_and_repeated_tap_is_one_order(self):
        self.read(active=self.active())
        self.choose(None)
        self.pc.progress("q", "Working.")
        self.assertEqual(self.next()["message"], "Working.")
        self.pc.ready("q", "two")
        self.choose()
        self.tap()
        self.assertEqual(self.orders(), ["load"])
        self.assertEqual(self.pc.active_id(), "one")
        self.pc.receive("/stagerig/song", [1, self.sent[0][1]])
        self.assertEqual(self.next()["state"], "loading")
        self.read(active=self.active("two"), done=[[self.sent[0][1], "", ""]])
        self.assertIsNone(self.next())
        self.assertEqual(self.pc.active_id(), "two")
        self.assertEqual(self.pc.span()["end"], 60)

    def test_rehearsal_stop_never_loads(self):
        self.read(active=self.active(), free=False, plays=1)
        self.choose()
        self.assertEqual(self.next()["button"], "")
        self.pc.receive("/stagerig/position", [61, 120, 1])
        self.assertEqual(self.next()["button"], "Stop and load")
        self.read(free=True)
        self.assertFalse(self.orders())
        self.assertEqual(self.next()["button"], "Load")

    def test_stop_and_load_waits_for_stop_and_never_plays(self):
        self.read(active=self.active(), free=False, plays=1)
        self.pc.receive("/stagerig/position", [61, 120, 1])
        self.choose()
        self.tap("playing")
        self.read()
        self.assertFalse(self.orders())
        self.read(free=True)
        self.assertEqual(self.orders(), ["load"])
        self.assertFalse(any("start_playing" in a[0] for a in self.sent))

    def test_stop_timeout_even_without_updates(self):
        self.read(active=self.active(), free=False, plays=1)
        self.pc.receive("/stagerig/position", [61, 120, 1])
        self.choose()
        self.tap("playing")
        self.now += 2.01
        self.pc.poll()
        self.read(free=True)
        self.assertFalse(self.orders())
        self.assertEqual(self.next()["state"], "prepared")

    def test_start_and_stop_during_preparation(self):
        self.choose(None)
        self.read(plays=1)
        self.pc.ready("q", "one")
        self.assertFalse(self.sent)
        self.assertEqual(self.next()["code"], "played")
        self.tap("played")
        self.assertEqual(self.orders(), ["load"])

    def test_unpair_cancels_outstanding_import_and_preparation(self):
        self.choose()
        self.pc.expire()
        self.assertEqual(self.orders(), ["load", "cancel"])
        self.now += 1
        self.read()
        self.assertEqual(self.orders().count("load"), 1)
        self.choose(None, "q2")
        self.pc.expire()
        self.pc.ready("q2", "three")
        self.assertEqual(self.next()["state"], "prepared")

    def test_overtaken_packets_and_old_sets_are_ignored(self):
        self.read(active=self.active())
        old = dict(self.live)
        self.read(session=2, n=1, active=self.active("two"))
        self.pc.receive("/stagerig/stat_song", [1, json.dumps(old)])
        self.assertEqual(self.pc.active_id(), "two")
        self.read(n=0, active=None)
        self.assertEqual(self.pc.active_id(), "two")

    def test_reset_during_import_keeps_chart_until_reconnected(self):
        self.read(active=self.active())
        self.choose()
        self.pc.reset()
        self.assertEqual(self.pc.active_id(), "one")
        self.assertFalse(self.pc.busy())
        self.now += 1
        self.read(active=self.active())
        self.assertEqual(self.orders().count("load"), 1)
        self.assertEqual(self.next()["state"], "prepared")

    def test_silent_import_and_lost_answer(self):
        self.choose()
        first = self.sent[-1]
        self.now += .6
        self.read()
        self.assertEqual(self.sent[-1], first)
        self.read(work=[first[1], "load", "import"])
        self.now += 12
        self.pc.poll()
        self.assertTrue(self.pc.busy())
        self.assertEqual(self.next()["state"], "loading")
        self.now += 49
        self.assertFalse(self.pc.busy())
        self.read(active=self.active("two"), work=None, done=[[first[1], "", ""]])
        self.assertIsNone(self.next())

    def test_unanswered_attempts_end_and_late_preparation_is_ignored(self):
        self.choose(None)
        self.choose("two", "b")
        self.pc.failed("q", "Failed.")
        self.pc.ready("q", "one")
        for _ in range(6):
            self.now += 1
            self.read()
        self.assertEqual(self.orders(), ["load"] * 5)
        self.assertEqual(self.next()["code"], "lost")
        self.assertEqual(self.next()["id"], "two")

    def test_replacing_an_import_waits_for_the_cancel(self):
        self.choose()
        first = self.sent[-1][1]
        self.choose("three", "b")
        self.assertEqual(self.orders(), ["load", "cancel"])
        self.now += 1
        self.read(work=[first, "load", "import"])
        self.assertEqual(self.orders()[-1], "cancel")
        self.read(work=None, done=[[first, "cancelled", ""]])
        self.assertEqual(self.orders()[-1], "load")
        self.assertEqual(json.loads(self.sent[-1][2])["title"], "three")
        with self.assertRaises(ValueError):
            self.tap()

    def test_questions_must_match_and_are_scoped_to_one_set(self):
        self.choose()
        self.read(done=[[self.sent[-1][1], "other", {"music": ["Keys"]}]])
        self.assertEqual(self.next()["button"], "Load anyway")
        with self.assertRaises(ValueError):
            self.tap()
        self.tap("other")
        self.read(session=2, done=[])
        self.assertEqual(self.next()["code"], "set")
        with self.assertRaises(ValueError):
            self.tap("other")
        self.tap("set")
        self.assertEqual(json.loads(self.sent[-1][2])["agree"], "")

    def test_uncertain_requires_successful_tap(self):
        self.choose()
        self.read(done=[[self.sent[-1][1], "uncertain", ""]])
        self.choose("one", "b")
        self.assertEqual(self.orders(), ["load"])
        self.tap("", "b")
        self.read(done=[[self.sent[-1][1], "", ""]], active=self.active())
        self.choose("three", "c")
        self.assertEqual(self.orders(), ["load"] * 3)

    def test_manual_after_disconnection_is_exclusive(self):
        self.read(active=self.active())
        self.pc.reset()
        self.choose()
        for _ in range(5):
            self.pc.receive("/live/song/get/is_playing", [0])
            self.pc.poll()
        self.tap("none")
        self.assertIsNone(self.pc.state()["active"])
        self.assertEqual(self.pc.active_id(), "two")
        self.assertFalse(self.orders())

    def test_no_manual_fallback_from_silence_or_old_bridge(self):
        self.pc.reset()
        self.choose()
        for _ in range(8):
            self.pc.poll()
        self.assertEqual(self.next()["code"], "offline")
        for _ in range(4):
            self.pc.receive("/stagerig/status", [1])
        self.assertEqual(self.next()["code"], "old")
        self.assertFalse(self.sent)

    def test_bad_packets_and_send_failure_do_not_end_polling(self):
        self.read(active=self.active())
        for bad in (dict(done=[1]), dict(n="bad"), dict(active={}), dict(work=[1])):
            self.pc.receive("/stagerig/stat_song", [1, json.dumps(dict(self.live, **bad))])
            self.assertEqual(self.pc.active_id(), "one")
        def broken(*args):
            raise OSError
        self.pc = LiveSongs(broken, self.library, lambda: None, lambda: self.now)
        self.read()
        self.pc.sync()
        self.choose()
        self.pc.poll()
        self.assertEqual(self.pc.active_id(), "one")

    def test_prepare_skips_loaded_versions_and_stops_on_start(self):
        self.read(songs=[["000000000001", "ready"]])
        self.pc.perform("prepareInLive", dict(ids=["one", "two", "three"]))
        self.assertEqual(self.orders(), ["prepare"])
        self.assertEqual(self.pc.state()["prepare"]["done"], 1)
        self.read(plays=1)
        self.assertEqual(self.orders(), ["prepare", "cancel"])
        self.assertFalse(self.pc.state()["prepare"]["running"])

    def test_stale_retry_does_not_run_on_a_rehearsal_stop(self):
        self.choose()
        self.now += 1
        self.read(plays=1, free=False)
        self.read(free=True)
        self.assertEqual(self.orders().count("load"), 1)

    def test_busy_does_not_obscure_regular_operations(self):
        self.read(active=self.active())
        self.pc.perform("followTempo", dict(on=True))
        self.assertFalse(self.pc.busy())

    def test_coordinator_can_stop_at_chart_end_before_audio_tail(self):
        self.read(active=self.active(), free=False, plays=1)
        self.pc.receive("/stagerig/position", [51, 120, 1])
        self.choose()
        self.tap("playing")
        self.assertFalse(self.orders())
        self.read(free=True)
        self.assertEqual(self.orders(), ["load"])

    def test_malformed_active_or_song_list_cannot_replace_a_chart(self):
        self.read(active=self.active())
        self.read(active=dict(self.active("two"), why=[], ok=False))
        self.read(active=None, songs=[[{}, "ready"]])
        self.assertEqual(self.pc.active_id(), "one")

    @unittest.skipUnless(hasattr(song.Songs, "now"), "Needs the song coordinator")
    def test_chart_end_with_the_song_coordinator(self):
        self.library.current = lambda: None
        self.library.items = lambda key: []
        self.library.about = self.library.version
        self.library.opened = True
        self.library.setting = lambda name: False
        rig = SimpleNamespace(connected=True, lock=threading.RLock(), is_playing=True,
                              send_osc=lambda *args: self.sent.append(args),
                              performance=SimpleNamespace(recording=False, take="idle", perform=self.sent.append))
        studio = SimpleNamespace(base=Path(), state=lambda: "off", size=lambda: 0, stems=lambda: False)
        self.pc = songs = song.Songs(rig, library=self.library, studio=studio, clock=lambda: self.now)
        with rig.lock:
            self.read(active=self.active(), plays=1, free=False)
            songs._ends["one"] = 50
            songs.receive("/stagerig/position", [49, 120, 1])
            songs._request(song.Ask("two", version="two"))
            self.assertEqual(songs.now("band")["active"]["rendition"], "one")
            self.assertEqual(songs.now()["next"]["button"], "")
            songs.receive("/stagerig/position", [51, 120, 1])
            line = songs.now()["next"]
            self.assertEqual(line["button"], "Stop and load")
            songs.do(dict(do="activate", id=line["id"], agree=line["code"]))
            self.assertEqual(self.sent, [{"type": "stop"}, ("/stagerig/stat*",)])
            self.read(free=True)
            self.assertEqual(json.loads(self.sent[-1][2])["do"], "load")
            self.read(active=self.active("two"), done=[[self.sent[-1][1], "", ""]])
            self.assertEqual(songs.now("band")["active"]["rendition"], "two")
            self.assertIsNone(songs.now()["next"])
