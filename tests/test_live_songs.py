"""A phone, a memory library and a script that may answer late."""

import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import song
import stagerig_songs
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
        self.live = dict(session=1, n=0, plays=0, free=True, take=False, clip=True, data=True, active=None,
                         songs=[], work=None, done=[])
        self.read()

    def read(self, **more):
        self.live["n"] += 1
        self.live.update(more)
        self.pc.receive("/stagerig/stat_song", [1, json.dumps(self.live)])

    def active(self, key="one", why=""):
        return dict(self.library.version(key), ok=not why, why=why, follows=False, meter_ok=True)

    def choose(self, key="two", request="q", **more):
        self.pc.perform("chooseSong", dict(more, request=request, id=key))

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

    def last(self):
        return json.loads(self.sent[-1][2])

    def test_rehearsal_stop_never_loads(self):
        self.read(active=self.active(), free=False, plays=1)
        self.choose()
        self.assertEqual(self.next()["button"], "Play")
        self.read(free=True)
        self.assertFalse(self.orders())
        self.assertEqual(self.next()["button"], "Play")

    def test_play_goes_to_a_running_set_at_once(self):
        self.read(active=self.active(), free=False, plays=1)
        self.choose()
        self.tap()
        self.assertEqual((self.last()["do"], self.last()["play"]), ("load", True))
        self.choose("three", "b", go="play")               # in one tap, and the other one is taken back
        self.assertEqual(self.orders(), ["load", "cancel"])
        self.read(done=[[self.sent[0][1], "cancelled", ""]])
        self.assertEqual((self.last()["title"], self.last()["play"]), ("three", True))
        self.read(active=self.active("three"), plays=2, done=[[self.sent[-1][1], "", ""]])
        self.assertIsNone(self.next())
        self.choose("three", "c", go="play")               # the song that is on starts over
        self.assertEqual((self.last()["title"], self.last()["play"]), ("three", True))

    def test_play_waits_for_live_but_not_forever_and_never_beats_a_take(self):
        self.read(work=[7, "load", "import"])
        self.choose(go="play")
        self.assertFalse(self.orders())
        self.now += 20
        self.pc.poll()
        self.read(work=None)
        self.assertFalse(self.orders())
        self.assertEqual((self.next()["state"], self.next()["button"]), ("prepared", "Play"))
        self.read(take=True, free=False)
        self.choose("three", "b", go="play")
        self.assertEqual((self.next()["code"], self.next()["message"]), ("take", "Finish the take first, then tap Play."))
        with self.assertRaisesRegex(ValueError, "Finish the take"):
            self.tap("", "b")
        self.read(take=False, free=True)
        self.assertFalse(self.orders())

    def test_play_on_a_song_that_is_becoming_active_still_plays(self):
        self.choose("two", "a", quiet=True)
        self.choose("two", "b", go="play")
        self.assertEqual(self.orders(), ["load"])
        self.read(active=self.active("two"), done=[[self.sent[0][1], "", ""]])
        self.assertEqual((self.orders(), self.last()["play"]), (["load"] * 2, True))

    def test_a_quiet_song_becomes_active_or_joins_the_set(self):
        self.choose("one", "a", quiet=True)
        self.assertEqual((self.orders(), self.next()), (["load"], None))
        self.assertEqual(self.pc.state()["joining"], ["one"])
        self.read(done=[[self.sent[-1][1], "other", {"music": ["Keys"]}]])   # nobody is asked, it joins muted
        self.assertEqual((self.orders(), self.next()), (["load", "prepare"], None))
        self.read(done=[[self.sent[-1][1], "room", ""]])
        self.assertEqual(self.pc.state()["misses"], {"one": "Live has no room for another track."})
        self.assertEqual(self.pc.state()["joining"], [])
        self.assertIsNone(self.pc.state()["prepare"])
        self.read(free=False, plays=1)
        self.choose("two", "b", quiet=True)                                  # Live plays, so it only joins
        self.assertEqual((self.orders()[-1], self.last()["title"]), ("prepare", "two"))
        self.read(songs=[["000000000001", "ready"], ["000000000002", "ready"]], done=[[self.sent[-1][1], "", ""]])
        self.assertEqual(self.pc.state()["misses"], {})

    def test_songs_join_while_live_plays_but_not_during_a_take(self):
        self.read(free=False, plays=1)
        self.pc.add("one")
        self.pc.add("two")
        self.pc.add("two")
        self.assertEqual(self.pc.state()["joining"], ["one", "two"])
        self.read(plays=2)
        self.read(done=[[self.sent[-1][1], "take", ""]], take=True)
        self.assertEqual(self.orders(), ["prepare"])
        self.read(take=False)
        self.assertEqual((self.orders(), self.last()["title"]), (["prepare"] * 2, "one"))
        self.read(done=[[self.sent[-1][1], "", ""]], songs=[["000000000001", "ready"]])
        self.assertEqual(self.last()["title"], "two")
        self.read(done=[[self.sent[-1][1], "", ""]], songs=[["000000000001", "ready"], ["000000000002", "ready"]])
        self.assertEqual(self.pc.state()["joining"], [])
        self.pc.add("one")
        self.assertEqual(self.orders(), ["prepare"] * 3)

    def test_an_older_part_in_live_asks_for_one_restart(self):
        pc = LiveSongs(lambda *a: self.sent.append(a), self.library, lambda: None, lambda: self.now)
        del self.live["take"]
        for _ in range(5):
            pc.receive("/stagerig/stat_song", [1, json.dumps(self.live)])
            pc.receive("/stagerig/status", [1])
        pc.perform("chooseSong", dict(request="q", id="one", go="play"))
        self.assertRegex(pc.state()["next"]["message"], "Close and reopen Ableton Live once")
        self.assertFalse(self.orders())

    def test_start_and_stop_during_preparation(self):
        self.choose(None)
        self.read(plays=1)
        self.pc.ready("q", "one")
        self.assertFalse(self.sent)
        self.assertEqual(self.next()["button"], "Play")
        self.tap()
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
        self.assertEqual(self.next()["button"], "Play anyway")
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

    def test_an_order_names_every_song_that_must_stay(self):
        names = ["00000000000%d" % n for n in (1, 2, 3)]
        self.read(songs=[[name, "ready"] for name in names])
        self.pc.listed = lambda: ["two"]
        self.choose("one", go="play")
        self.assertEqual((self.last()["keep"], self.last()["tidy"]), ([names[1]], True))
        self.read(done=[[self.sent[-1][1], "", ""]], more=1)          # not every song of the set is named
        self.choose("three", "b", go="play")
        self.assertFalse(self.last()["tidy"])

    def test_an_order_with_the_most_songs_still_fits(self):
        names = ["%012x" % n for n in range(4, 604)]
        for ready in (0, 150, 300):
            with self.subTest(ready=ready):
                self.pc._keep = names[:ready]
                self.read(songs=[[name, "ready"] for name in names], done=[[self.sent and self.sent[-1][1], "", ""]])
                with patch.object(self.pc, "_needed", lambda: names[:300]):
                    self.choose("one", "r%d" % ready, go="play")
                self.assertLess(len(self.sent[-1][2].encode()), stagerig_songs.PACKET)
                self.assertEqual(set(self.last()["keep"]) | set(self.last()["preload"]), set(names[:300]))

    def test_prepare_skips_loaded_versions_and_goes_on_while_live_plays(self):
        self.read(songs=[["000000000001", "ready"]])
        self.pc.perform("prepareInLive", dict(ids=["one", "two", "three"]))
        self.assertEqual(self.orders(), ["prepare"])
        self.assertEqual(self.pc.state()["prepare"]["done"], 1)
        self.read(plays=1, free=False)
        self.read(songs=[["00000000000%d" % n, "ready"] for n in (1, 2)], done=[[self.sent[-1][1], "", ""]])
        self.assertEqual(self.orders(), ["prepare", "prepare"])
        self.pc.perform("stopPrepare", {})
        self.assertEqual(self.orders(), ["prepare", "prepare", "cancel"])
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

    def test_malformed_active_or_song_list_cannot_replace_a_chart(self):
        self.read(active=self.active())
        self.read(active=dict(self.active("two"), why=[], ok=False))
        self.read(active=None, songs=[[{}, "ready"]])
        self.assertEqual(self.pc.active_id(), "one")

    @unittest.skipUnless(hasattr(song.Songs, "now"), "Needs the song coordinator")
    def test_play_with_the_song_coordinator(self):
        self.library.current = lambda: None
        self.library.items = lambda key: [dict(id="row", version="three"), dict(id="new", version="")]
        self.library.about = self.library.version
        self.library.opened = True
        self.library.setting = lambda name: False
        rig = SimpleNamespace(connected=True, lock=threading.RLock(), is_playing=True,
                              send_osc=lambda *args: self.sent.append(args),
                              performance=SimpleNamespace(recording=False, take="idle", perform=self.sent.append))
        studio = SimpleNamespace(base=Path(), state=lambda: "off", size=lambda: 0, stems=lambda: False)
        self.pc = songs = song.Songs(rig, library=self.library, studio=studio, clock=lambda: self.now)
        self.assertEqual(songs.live.listed(), ["three"])                  # the open list, as it is now
        with rig.lock:
            self.read(active=self.active(), plays=1, free=False)
            songs._ends["one"] = 50
            songs.receive("/stagerig/position", [49, 120, 1])
            songs._request(song.Ask("two", version="two"))
            self.assertEqual(songs.now("band")["active"]["rendition"], "one")
            line = songs.now()["next"]
            self.assertEqual(line["button"], "Play")
            self.assertFalse(self.orders())
            songs.do(dict(do="activate", id=line["id"], agree=line["code"]))
            order = json.loads(self.sent[-1][2])
            self.assertEqual((order["do"], order["play"]), ("load", True))
            self.read(active=self.active("two"), done=[[self.sent[-1][1], "", ""]])
            self.assertEqual(songs.now("band")["active"]["rendition"], "two")
            self.assertIsNone(songs.now()["next"])
