"""A phone, a memory library and a script that may answer late."""

import json
import unittest
from unittest.mock import patch

import stagerig_songs
from live_songs import LiveSongs, track_name


class Library:
    SONGS = ("one", "two", "three")
    gone = ()  # Songs whose recording is missing on the disk. The library still knows what it was called.

    def version(self, key):
        if key not in self.SONGS or key in self.gone:
            return None
        name = "StageRig-%012x.wav" % (self.SONGS.index(key) + 1)
        return dict(id=key, file=name, bytes=16, seconds=30, beats=60, bpm=120, meter=[4, 4],
                    title=key, artist="", key="C", revision="0" * 10)

    def by_file(self, name):
        return next((key for n, key in enumerate(self.SONGS, 1) if name == "StageRig-%012x.wav" % n), None)

    def about(self, key):
        return dict(recording="r_" + key, pitch=0)


class NameTests(unittest.TestCase):
    def test_a_track_gets_a_name_that_can_be_read(self):
        for title, artist, name in (
                ("Harbour Lights", "The Old Mill", "Harbour Lights"),
                ("Harbour Lights (Official Video) [Lyrics] (HD)", "The Old Mill", "Harbour Lights"),
                ("The Old Mill - Harbour Lights", "The Old Mill", "Harbour Lights"),
                ("Harbour Lights (Live at the Old Mill, the Long Version)", "", "Harbour Lights (Live)"),
                ("Harbour Lights - Live from the Old Mill 1997", "", "Harbour Lights (Live)"),
                ("Harbour Lights (Live)", "", "Harbour Lights (Live)"),  # Another recording than the usual one
                ("Harbour Lights - Acoustic", "The Old Mill", "Harbour Lights (Acoustic)"),
                ("Harbour Lights - Acoustic", "", "Harbour Lights (Acoustic)"),
                ("Harbour Lights (feat. Somebody Else)", "", "Harbour Lights"),
                ("(Live at the Old Mill)", "", "(Live at the Old Mill)"),  # Nothing else would be left of it.
                ("Live in the Harbour", "", "Live in the Harbour"),
                ("The Longest Night in the Harbour of the Old Town", "", "The Longest Night in the Harbour"),
                ("Harbour Lights (Somebody Else and the Others Remix)", "", "Harbour Lights (Remix)"),
                ("The Longest Night in the Harbour of the Old Town (Live)", "", "The Longest Night in the (Live)"),
                ("Boats in the Harbour Tonight / The Lights", "", "Boats in the Harbour Tonight"),
                ("O" * 40, "", "O" * 32), ("-" * 40, "", "-" * 32),
                ("The Harbour Lights of the Old Tow", "", "The Harbour Lights of the Old"),
                ("The Harbour Lights of the Old To", "", "The Harbour Lights of the Old To"),  # 32 letters
                ("(In the Harbour of the Old Town of the North", "", "(In the Harbour of the Old Town"),
                ("音" * 40, "", "音" * 32),
                ("#1 Harbour", "", "1 Harbour"), ("#", "", "#")):
            with self.subTest(title):
                self.assertEqual(track_name(title, artist), name)
                self.assertLessEqual(len(name), 32)


class Decisions(unittest.TestCase):
    def setUp(self):
        self.now = 10
        self.sent = []
        self.changes = []
        self.library = Library()
        self.pc = LiveSongs(lambda *a: self.sent.append(a), self.library,
                            lambda: self.changes.append(self.pc.state()), lambda: self.now)
        self.live = dict(session=1, n=0, plays=0, free=True, take=False, clip=True, data=True, active=None,
                         songs=[], work=None, done=[], can=list(stagerig_songs.CAN))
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

    def test_a_take_is_named_after_the_song_as_the_pages_show_it(self):
        version = self.library.version
        self.library.version = lambda key: dict(version(key), title="Harbour Lights (feat. Somebody Else)")
        self.read(active=self.active())
        self.assertEqual(self.pc.span()["title"], "Harbour Lights")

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

    def test_nothing_is_tidied_away_when_an_order_has_no_room_for_every_name(self):
        names = ["%012x" % n for n in range(4, 304)]
        self.pc.listed = lambda: ["one"]
        self.read(songs=[["000000000001", "ready"]])
        for kept, tidy in ((299, True), (300, False)):  # And the song of the list, which is in the set
            self.pc._keep = names[:kept]
            self.choose("two", "r%d" % kept, go="play")
            self.assertEqual(self.last()["tidy"], tidy, kept)
            self.read(done=[[self.sent[-1][1], "", ""]])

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
        self.read(active=None, songs=[], can="remove")
        self.assertEqual(self.pc.active_id(), "one")

    def delete(self, key="one", agree=""):
        """What the page of a song has to say when the player deletes it."""
        said = []
        self.pc.remove(key, agree, lambda *answer: said.append(answer))
        return said

    def test_a_deleted_song_leaves_live_first(self):
        self.read(active=self.active(), songs=[["000000000001", "on"], ["000000000002", "ready"]])
        said = self.delete()
        self.assertEqual((said, self.last()["do"], self.last()["file"]), ([], "remove", self.library.version("one")["file"]))
        self.pc.poll()  # It is asked once, whatever happens meanwhile.
        self.assertEqual(self.orders(), ["remove"])
        self.read(active=None, songs=[["000000000002", "ready"]], done=[[self.sent[-1][1], "", ""]])
        self.assertEqual(said, [("", "")])
        self.assertIsNone(self.pc.active_id())
        self.read()
        self.assertEqual((len(said), self.orders()), (1, ["remove"]))

    def test_the_player_reads_why_a_song_stays(self):
        for code, detail, text in (
                ("takes", "1", "This song has 1 take. It stays in Live, muted."),
                ("takes", "12", "This song has 12 takes. They stay in Live, muted."),
                ("changed", "", "You worked on this song's track in Live. It would go too."),
                ("found", "My X mix", "This recording is also on the track My X mix in Live. Delete it there first."),
                ("two", "", "This song is in Live twice. Delete one of the two tracks there first."),
                ("playing", "", "Live is playing. Stop it first."), ("take", "", "Finish the take first."),
                ("uncertain", "", "Live couldn't delete this song. Check Live, then try again.")):
            with self.subTest(code):
                said = self.delete()
                self.read(done=[[self.sent[-1][1], code, detail]])
                self.assertEqual(said, [(code, text)])
        said = self.delete(agree="takes changed")
        self.assertEqual(self.last()["agree"], "takes changed")
        self.read(done=[[self.sent[-1][1], "", ""]])
        self.assertEqual(said, [("", "")])

    def test_a_song_is_only_deleted_when_live_can_let_go_of_it(self):
        self.read(free=False, plays=1, songs=[["000000000001", "ready"]])
        self.assertEqual(self.delete(), [("playing", "Live is playing. Stop it first.")])
        self.read(take=True)
        for key in ("one", "two"):
            self.assertEqual(self.delete(key), [("take", "Finish the take first.")])
        self.read(free=True, take=False, can=["shift"], songs=[["000000000001", "ready"]])
        self.assertEqual(self.delete(), [("old", "Close Ableton Live and open it again, then delete the song.")])
        self.assertEqual(self.orders(), [])
        self.assertEqual(self.delete("two"), [("", "")])  # The open set doesn't have it.
        self.read(can=stagerig_songs.CAN)
        self.assertEqual(self.delete("unknown"), [("", "")])  # Its file is gone.
        self.pc.reset()
        self.assertEqual(self.delete(), [("", "")])           # Live is closed, so no open set has it.
        self.pc.receive("/live/song/get/tempo", [120.0])
        self.assertEqual(self.delete(), [("reading", "Still reading your Live set. Try again in a moment.")])
        for _ in range(4):
            self.pc.receive("/stagerig/status", [1])
        self.assertEqual(self.delete()[0][0], "old")

    def test_while_live_plays_a_song_that_is_not_in_the_set_can_be_deleted(self):
        self.read(active=self.active(), songs=[["000000000001", "on"]], free=False, plays=1)
        said = self.delete("two")
        self.assertEqual((said, self.orders(), self.last()["file"]), ([], ["remove"], self.library.version("two")["file"]))
        self.read(done=[[self.sent[-1][1], "", ""]])
        self.assertEqual(said, [("", "")])

    def test_a_song_that_is_loading_or_leaving_already_is_not_deleted(self):
        self.choose("two")
        self.assertEqual(self.delete("two"), [("busy", "Live is still loading. Try again in a moment.")])
        said = self.delete("one")  # The player's next song goes first.
        self.assertEqual((self.orders(), self.delete("one")[0][0]), (["load"], "busy"))
        self.read(active=self.active("two"), done=[[self.sent[-1][1], "", ""]])
        self.assertEqual((self.orders(), said), (["load", "remove"], []))

    def test_a_song_that_waits_to_join_the_set_does_not_come_back(self):
        self.pc.perform("prepareInLive", dict(ids=["two", "one", "three"]))
        said = self.delete("one")
        self.assertEqual(self.orders(), ["prepare"])
        self.read(songs=[["000000000002", "ready"]], done=[[self.sent[-1][1], "", ""]])
        self.assertEqual(self.orders(), ["prepare", "remove"])
        self.read(done=[[self.sent[-1][1], "", ""]])
        self.assertEqual((said, self.orders(), self.last()["title"]), ([("", "")], ["prepare", "remove", "prepare"], "three"))
        self.assertEqual(self.last()["preload"], ["000000000002", "000000000003"])

    def test_a_song_that_is_just_joining_the_set_leaves_right_after(self):
        self.pc.perform("prepareInLive", dict(ids=["one"]))
        said = self.delete("one")
        self.read(songs=[["000000000001", "ready"]], done=[[self.sent[-1][1], "", ""]])
        self.assertEqual((said, self.orders()), ([], ["prepare", "remove"]))
        self.read(songs=[], done=[[self.sent[-1][1], "", ""]])
        self.assertEqual((said, self.orders()), ([("", "")], ["prepare", "remove"]))

    def test_a_song_that_waits_for_play_can_be_deleted(self):
        self.read(free=False, plays=1)
        self.choose("two")
        self.assertEqual((self.delete("two"), self.orders()), ([], ["remove"]))

    def test_a_song_that_had_to_stay_is_still_one_that_is_needed(self):
        self.pc.perform("prepareInLive", dict(ids=["one"]))
        self.read(songs=[["000000000001", "ready"]], done=[[self.sent[-1][1], "", ""]])
        self.delete("one")
        self.read(done=[[self.sent[-1][1], "takes", "1"]])
        self.choose("two")
        self.assertEqual(self.last()["preload"], ["000000000001"])

    def test_a_song_whose_recording_is_missing_leaves_the_open_set_as_well(self):
        self.read(songs=[["000000000001", "ready"]])
        self.library.gone = ("one",)
        self.delete("one")
        self.assertEqual((self.orders(), self.last()["file"]), (["remove"], "StageRig-000000000001.wav"))

    def test_nothing_is_asked_for_while_live_is_at_work(self):
        self.read(active=self.active(), songs=[["000000000001", "on"]], work=[9, "load", "import"])
        said = self.delete("one")
        self.assertEqual((said, self.orders()), ([], []))
        self.read(work=None)
        self.assertEqual(self.orders(), ["remove"])

    def test_a_deletion_always_ends_with_an_answer(self):
        said = self.delete()
        for _ in range(8):  # Every packet is lost.
            self.now += 1
            self.read()
        self.assertEqual(said, [("lost", "Live didn't answer. Try again.")])
        for end, code in ((lambda: self.read(session=2), "set"), (self.pc.reset, "offline")):
            said = self.delete()
            end()
            self.assertEqual([one[0] for one in said], [code])

    def test_better_numbers_reach_the_song_that_is_on(self):
        self.read(active=dict(self.active(), bpm=100, beats=50), songs=[["000000000001", "on"]])
        self.assertEqual((self.orders(), self.last()["bpm"], self.last()["agree"]), (["renew"], 120, ""))
        self.read(done=[[self.sent[-1][1], "", ""]])  # It has takes, so Live kept the old ones.
        self.pc.poll()
        self.assertEqual(self.orders(), ["renew"])
        self.read(session=2, plays=0)
        self.assertEqual(self.orders(), ["renew"] * 2)
        self.read(done=[[self.sent[-1][1], "played", ""]])  # The player was faster.
        self.assertEqual(self.orders(), ["renew"] * 3)

    def test_nobody_is_disturbed_for_better_numbers(self):
        old = dict(self.active(), bpm=100, beats=50)
        for more in (dict(free=False), dict(work=[9, "load", "import"]), dict(can=["remove"]), dict(active=dict(old, ok=False, why="tempo")),
                     dict(active=dict(old, ok=False, why="muted")),  # The player did that, and it would come on again.
                     dict(active=self.active())):
            with self.subTest(more):
                self.setUp()
                self.read(**dict(dict(active=old), **more))
                self.assertEqual(self.orders(), [])
        self.setUp()
        self.read(work=[9, "load", "import"])
        self.pc.perform("prepareInLive", dict(ids=["two"]))
        self.read(active=old, work=None)  # One after the other
        self.assertEqual(self.orders(), ["prepare"])
        self.setUp()
        self.choose("one")
        self.read(active=old, done=[[self.sent[-1][1], "uncertain", ""]])  # Now nothing moves in Live without a tap.
        self.assertEqual(self.orders(), ["load"])
        self.setUp()
        self.read(free=False, plays=1)
        self.choose("two")  # It waits for Play, so the bar grid stays until it is on.
        self.read(active=old, free=True)
        self.assertEqual(self.orders(), [])

    def test_key_and_octaves_go_with_the_song(self):
        on = []
        self.pc.on, self.pc.tuned = on.append, "tuned for {}".format
        self.read(active=None)
        self.choose("two")
        self.assertEqual((self.last()["do"], self.last()["shift"]), ("load", "tuned for r_two +0"))
        self.read(active=self.active("two"), done=[[self.sent[-1][1], "", ""]])
        self.read(active=dict(self.active("two"), ok=False, why="changed"))  # It is still this song.
        self.read(active=dict(self.active("two"), file="StageRig-00000000000f.wav"))  # Not in the library
        self.assertEqual(on, ["", "r_two +0", "r_two +0", "StageRig-00000000000f.wav"])
        self.pc.perform("prepareInLive", dict(ids=["one"]))
        self.assertNotIn("shift", self.last())  # It joins the set silently.
        self.read(can=[], done=[[self.sent[-1][1], "", ""]])
        self.choose("three", "b")
        self.assertNotIn("shift", self.last())

    def test_key_and_octaves_go_with_a_song_that_only_the_player_knows_of(self):
        on = []
        self.pc.on = on.append
        self.read(active=None, data=False)  # This Live can't remember which song is on.
        self.choose("three")
        self.tap("data")
        self.read()
        self.assertEqual((on, self.pc.active_id()), (["", "r_three +0"], "three"))
