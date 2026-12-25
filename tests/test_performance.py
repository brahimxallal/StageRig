"""Synthetic controller and Live objects only. No UDP ports, hardware, or user data."""

import json
import re
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

import server
from api import Refused
from performance import Performance
from stagerig_bridge import attach

STATUS = [1, 1, 1, 0, 0, 0]  # A bridge that can import, without transpose.


def rig_stub(sent):
    return Obj(
        tempo=120, is_playing=False, connected=True, lock=threading.RLock(),
        send_osc=lambda *message: sent.append(message),
        last_rx_mono=time.monotonic(), last_track_sig=("Keys", "Piano"),
        raw_tracks={0: {"arm": False}, 1: {"arm": True}},
        device_params={(1, 0): {"names": ["Space"]}},
        _schedule_broadcast=Mock(), camera=None,
    )


class Clock(unittest.TestCase):
    """time.monotonic() that only moves when a test says so."""

    def setUp(self):
        self.now = 1000.0
        clock = patch("time.monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.rig = rig_stub(self.sent)
        self.p = Performance(self.rig)

    def test_metadata_and_groups(self):
        receive = self.p.receive
        self.assertFalse(receive("/live/song/get/is_playing", [1]))
        self.assertFalse(receive("/live/song/get/track_names", ["Keys", "Piano"]))
        self.assertTrue(receive("/live/song/get/track_data", [None, 0]))
        self.assertEqual(self.rig.raw_tracks[1]["group"], "Keys")
        self.assertFalse(receive("/live/song/get/track_data", [None]))
        self.assertTrue(receive("/live/song/get/track_data", [None, None]))
        self.assertEqual(self.rig.raw_tracks[1]["group"], "")
        receive("/live/application/get/version", [12, 3])
        receive("/live/song/get/root_note", [9])
        receive("/live/song/get/scale_name", ["Minor"])
        receive("/live/song/get/signature_numerator", [6])
        receive("/live/song/get/signature_denominator", [8])
        receive("/live/song/get/beat", [17])
        state = self.p.snapshot()
        self.assertEqual(state["key"], "A Minor")
        self.assertEqual(state["song_time"], 17)
        self.assertEqual(state["live_version"], "12.3")
        self.assertEqual(state["beats_per_bar"], 3)

    def test_duplicate_locator_names_preserve_osc_index(self):
        self.assertTrue(self.p.receive("/live/song/get/cue_points", ["A", 0, "A", 32]))
        self.assertFalse(self.p.receive("/live/song/get/cue_points", ["A", 0, "A"]))
        self.assertFalse(self.p.receive("/live/song/get/cue_points", ["A", float("nan")]))
        self.p.perform({"type": "jumpLocator", "index": 1})
        self.assertIn(("/live/song/cue_point/jump", 1), self.sent)
        self.assertTrue(self.p.receive("/live/song/get/cue_points", []))
        with self.assertRaises(ValueError):
            self.p.perform({"type": "jumpLocator", "index": 0})
        self.assertFalse(self.p.perform({"type": "configure"}))

    def test_bridge_detection_and_actions(self):
        with self.assertRaisesRegex(ValueError, "Close Ableton Live and open it again"):
            self.p.perform({"type": "transpose", "step": 1})
        self.p.poll()
        # Match the pinned OSCServer's wildcard rules.
        probe = next(address for address, *_ in self.sent if address.startswith("/stagerig"))
        self.assertTrue(re.match(probe.replace("*", "[^/]+"), "/stagerig/status"))
        self.p.receive("/stagerig/status", [1, 1, 1, 0, 0, 0])
        with self.assertRaisesRegex(Refused, "Close and reopen Ableton Live") as caught:  # Live still runs the bridge from beta 2.
            self.p.perform({"type": "transpose", "step": 1})
        self.assertEqual((caught.exception.code, caught.exception.status, caught.exception.retry), ("waiting_for_live", 503, 2))
        self.p.panic()
        self.assertIn(("/stagerig/panic", 1), self.sent)

    def test_metronome(self):
        self.assertFalse(self.p.snapshot()["metronome"])
        self.p.perform({"type": "metronome", "on": True})
        self.assertEqual(self.sent[-1], ("/live/song/set/metronome", 1))
        self.assertTrue(self.p.snapshot()["metronome"])
        self.assertTrue(self.p.receive("/live/song/get/metronome", [0]))
        self.assertFalse(self.p.snapshot()["metronome"])

    def test_sends_are_named_after_live_return_tracks(self):
        self.p.sync()
        self.assertIn(("/stagerig/return*",), self.sent)
        self.assertTrue(self.p.receive("/stagerig/returns", [1, "A-Reverb", "B-Delay", "C-C-Verb"]))
        self.assertEqual(self.p.snapshot()["send_names"], ["Reverb", "Delay", "C-Verb"])
        self.assertFalse(self.p.receive("/stagerig/returns", [0, "Live couldn't complete that action."]))
        self.assertFalse(self.p.set_send_names(["A-Reverb", "B-Delay", "C-C-Verb"]))


class Take(Clock):
    """A server with a bridge that answers exactly as the real one would."""

    def setUp(self):
        super().setUp()
        self.sent = []
        self.rig = rig_stub(self.sent)
        self.p = Performance(self.rig)
        self.p.receive("/live/song/get/cue_points", ["Blue Moon", 0, "Verse", 16, "Fly", 160])
        self.p.receive("/stagerig/status", STATUS)
        self.clips([[0, 0.0, 128.0, 7, 0], [0, 160.0, 288.0, 8, 0]])
        self.stat("idle", 0)
        self.sent.clear()

    def clips(self, rows, key=1, part=1, parts=1):
        data = dict(key=key, part=part, parts=parts, clips=rows)
        return self.p.receive("/stagerig/clips", [1, json.dumps(data)])

    def stat(self, state, number, start=0.0, end=128.0, wait=0.0, message=""):
        return self.p.receive("/stagerig/stat_take", [1, number, state, start, end, wait, message])

    def tap(self, kind, **more):
        self.assertTrue(self.p.perform({"type": kind, **more}))

    def asked(self):
        """The last request to the take, without the address and id."""
        return [m for m in self.sent if m[0] == "/stagerig/take"][-1][2:]

    def number(self):
        return [m for m in self.sent if m[0] == "/stagerig/take"][-1][1]

    def record(self, **more):
        self.tap("recordTake", bars=more.pop("bars", 2), **more)
        return self.number()

    def review(self, **more):
        number = self.record(**more)
        for state in ("countIn", "recording", "playing", "review"):
            self.stat(state, number)
        return number


class BookTests(Take):
    """The list of takes on the phone."""

    def book(self, *takes, key=1, part=1, parts=1):
        rows = [dict(dict(name="Take", at=1, song="", start=0, end=8, on=True, gone=False), **t) for t in takes]
        return self.p.receive("/stagerig/takes", [1, json.dumps(dict(key=key, part=part, parts=parts, takes=rows))])

    def shown(self):
        return [(t["id"], t["gone"]) for t in self.p.snapshot()["takes"]]

    def test_only_the_takes_of_the_song_that_is_on_are_listed(self):
        self.assertIsNone(self.p.snapshot()["takes"])
        self.assertFalse(self.book(dict(id=3), parts=2))
        self.assertIsNone(self.p.book)
        self.assertTrue(self.book(dict(id=2, song="f.wav"), dict(id=1, gone=True), part=2, parts=2))
        self.assertEqual(self.shown(), [(3, False)])
        self.assertFalse(self.book(dict(id=9), key=0))  # Late.

    def test_a_deleted_take_stays_for_undo_until_another_goes(self):
        self.book(dict(id=2), dict(id=1))
        self.tap("deleteTake", id=1)
        self.assertEqual(self.asked(), ("delete", 1))
        self.book(dict(id=2), dict(id=1, gone=True), key=2)
        self.assertEqual(self.shown(), [(2, False), (1, True)])
        self.now += 5
        self.tap("undoTake", id=1)
        self.assertEqual(self.asked(), ("undelete", 1))
        self.now += 5
        self.tap("deleteTake", id=2)
        self.assertEqual(self.shown(), [(2, False)])

    def test_two_takes_can_be_deleted_quickly_one_after_the_other(self):
        self.book(dict(id=2), dict(id=1))
        self.tap("deleteTake", id=1)
        self.tap("deleteTake", id=2)
        self.assertEqual(self.asked(), ("delete", 2))
        before = self.p.take_step
        self.tap("deleteTake", id=2)  # The same one again: a double tap.
        self.assertEqual(self.p.take_step, before)

    def test_what_cannot_be_done_is_refused_in_words(self):
        self.book(dict(id=2))
        for kind, more, text in (("openTake", {"id": 9}, "isn't in the list"), ("renameTake", {"id": 2, "name": " "}, "Type a name"),
                                 ("renameTake", {"id": 2}, "Type a name")):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, text):
                self.p.perform({"type": kind, **more})
        self.record()
        with self.assertRaisesRegex(ValueError, "Finish the take first"):
            self.p.perform({"type": "deleteTake", "id": 2})
        self.p.panic()
        self.rig.is_playing = True
        with self.assertRaisesRegex(ValueError, "Stop playback first"):
            self.p.perform({"type": "openTake", "id": 2})

    def test_a_take_that_was_moved_on_from_can_be_opened_again(self):
        number = self.review()
        self.tap("keepTake")
        self.stat("idle", number)
        self.book(dict(id=number))
        self.tap("openTake", id=number)
        self.stat("playing", number)
        self.assertEqual((self.p.take, self.p.playing), ("review", True))


class PartTests(Take):
    """Only a part of a prepared song, picked on its chart."""

    def setUp(self):
        super().setUp()
        song = {"id": "v1", "song": "f.wav", "title": "Northbound", "start": 0.0, "end": 200.0}
        self.rig.songs = Obj(live=Obj(span=lambda: song))

    def test_it_records_from_its_first_bar_to_its_last_and_a_second_more_for_the_fade(self):
        number = self.record(part={"song": "v1", "start": 64, "end": 96})
        self.assertEqual(self.asked(), ("record", 64.0, 96.0, 98.0, 2.0, 2))  # 120 beats a minute.
        self.assertEqual(self.p.snapshot()["take_info"], {"playing": False, "song": "Northbound", "start": 64.0, "end": 96.0,
                                                              "view": "arrangement"})
        for state in ("countIn", "recording", "playing", "review"):
            self.stat(state, number, start=64.0, end=96.0)
        self.tap("retake", bars=1)
        self.assertEqual(self.asked(), ("redo", 1))  # Live knows the place still.
        self.assertEqual((self.p.snapshot()["take_info"]["start"], self.p.snapshot()["take_info"]["end"]), (64, 96))

    def test_the_end_of_the_song_may_ring_out(self):
        self.record(part={"song": "v1", "start": 160.5, "end": 200})
        self.assertEqual(self.asked(), ("record", 160.5, 200.0, -1.0, 2.0, 2))

    def test_play_and_repeat_use_the_recording_range_and_refuse_stale_songs(self):
        self.rig.picture = Obj(can_rehearse=True)
        part = dict(song="v1", start=64, end=96)
        for repeat in (True, False):
            self.tap("play", part=part, loop=repeat)
            self.assertEqual(self.sent[-1][0], "/stagerig/play")
            self.assertEqual(self.sent[-1][2:], (64., 96., int(repeat), "f.wav"))
        with self.assertRaises(ValueError):
            self.tap("play", part=dict(part, song="v2"))
        self.rig.picture.can_rehearse = False
        with self.assertRaises(ValueError):
            self.tap("play", part=part)

    def test_a_loop_is_told_until_the_music_stops(self):
        self.rig.picture = Obj(can_rehearse=True)
        part = dict(song="v1", start=64, end=96)

        def looping(playing):
            self.rig.is_playing = playing
            return self.p.snapshot()["looping"]  # Every phone reads which beats repeat.

        self.tap("play", part=part, loop=True)
        self.assertEqual([looping(False), looping(True), looping(True)], [False, [64, 96], [64, 96]])  # Live takes a moment to start.
        self.assertEqual([looping(False), looping(True)], [False, False])  # Stopped and started in Live itself.
        self.tap("stop")
        self.tap("play", part=part, loop=True)
        self.assertFalse(looping(False))
        self.tap("play", part=part, loop=False)
        self.assertFalse(looping(True))
        looping(False)
        self.tap("play", part=part, loop=True)
        self.assertTrue(looping(True))
        other = dict(self.rig.songs.live.span(), id="v2")
        self.rig.songs.live.span = lambda: other  # Another song starts, and Live never stood still.
        self.assertFalse(looping(True))

    def test_a_loop_that_was_stopped_before_it_began_is_forgotten(self):
        self.rig.picture = Obj(can_rehearse=True)
        self.tap("play", part=dict(song="v1", start=64, end=96), loop=True)
        self.tap("stop")
        self.rig.is_playing = True
        self.assertFalse(self.p.snapshot()["looping"])

    def test_a_loop_that_live_refuses_is_forgotten(self):
        self.rig.picture = Obj(can_rehearse=True)
        self.tap("play", part=dict(song="v1", start=64, end=96), loop=True)
        self.p._refused(self.p._play_id, "Live is busy.")
        self.rig.is_playing = True  # Started in Live itself.
        self.assertFalse(self.p.snapshot()["looping"])

    def test_without_a_part_it_is_the_whole_song(self):
        self.record(part=None)
        self.assertEqual(self.asked(), ("record", 0.0, 200.0, -1.0, 2.0, 2))

    def test_a_part_of_another_song_or_none_at_all_is_refused(self):
        for part in ({"song": "v2", "start": 0, "end": 8}, {"song": "v1", "start": 8, "end": 8}, {"song": "v1", "start": -1, "end": 8},
                     {"song": "v1", "start": 0, "end": 201}, {"song": "v1", "start": "0", "end": 8}, {"song": "v1", "start": True, "end": 8},
                     {"song": "v1", "start": float("nan"), "end": 8}, {"song": "v1"}, [0, 8], "all"):
            with self.subTest(part), self.assertRaisesRegex(ValueError, "Choose the part again"):
                self.p.perform({"type": "recordTake", "bars": 2, "part": part})
        self.rig.songs.live.span = lambda: None
        with self.assertRaisesRegex(ValueError, "Choose the part again"):
            self.p.perform({"type": "recordTake", "bars": 2, "part": {"song": "v1", "start": 0, "end": 8}})


class TakeTests(Take):
    def test_one_tap_records_the_song_and_keep_ends_the_take(self):
        state = self.p.snapshot()
        self.assertEqual(state["plan"], {"song": "Blue Moon", "start": 0.0, "end": 128.0, "sure": True})
        self.assertEqual(state["set_songs"][1], {"name": "Fly", "start": 160.0, "end": 288.0})
        self.assertEqual((state["can_record"], state["take"], state["take_info"]), (True, "idle", None))
        number = self.record()
        self.assertEqual(self.asked(), ("record", 0.0, 128.0, 144.0, 2.0, 2))
        self.assertEqual(self.p.take, "countIn")
        self.assertTrue(self.stat("countIn", number, wait=4.0))
        self.assertEqual(self.p.snapshot()["count_in"], 4.0)
        self.now += 1
        self.assertFalse(self.stat("countIn", number, wait=4.0))  # The same report, late.
        self.assertEqual(self.p.snapshot()["count_in"], 3.0)
        self.stat("recording", number)
        self.assertEqual(self.p.snapshot()["take_info"],
                         {"playing": False, "song": "Blue Moon", "start": 0.0, "end": 128.0, "view": "arrangement"})
        self.stat("playing", number)
        self.assertEqual((self.p.take, self.p.snapshot()["take_info"]["playing"]), ("review", True))
        self.stat("review", number)
        self.tap("replayTake")
        self.assertEqual(self.asked(), ("replay",))
        self.stat("playing", number)
        self.tap("keepTake")
        self.assertEqual(self.asked(), ("keep", 0, 0))
        self.assertTrue(self.stat("idle", number))
        self.assertEqual((self.p.take, self.p.snapshot()["take_info"]), ("idle", None))

    def test_record_from_the_playhead_keeps_to_the_end_of_the_take(self):
        self.p.receive("/live/song/get/current_song_time", [40.0])
        self.review(**{"from": "playhead"})
        record = next(m for m in self.sent if m[2:3] == ("record",))
        self.assertEqual(record[3:5], (-1.0, 128.0))
        self.tap("keepTake")
        self.assertEqual(self.asked(), ("keep", 0, 1))

    def test_refused_and_unanswered_requests(self):
        self.record()
        self.assertTrue(self.p.receive("/stagerig/take", [0, self.number(), "Stop playback first."]))
        self.assertEqual((self.p.take, self.p.error), ("idle", "Stop playback first."))
        self.record()
        self.assertEqual(self.p.error, "")
        self.now += 3.1
        self.assertTrue(self.p.poll())
        self.assertEqual((self.p.take, self.p.error),
                         ("idle", "Live didn't confirm recording. Check Live and try again."))
        first = self.review()
        self.tap("retake", bars=0)
        self.assertEqual(self.asked(), ("redo", 0))
        self.p.receive("/stagerig/take", [0, self.number(), "Stop playback first."])
        self.assertEqual((self.p.take, self.p._take_id), ("review", first))

    def test_a_cancelled_redo_returns_to_the_first_take(self):
        first = self.review()
        self.tap("retake", bars=2)
        second = self.number()
        self.stat("countIn", second, wait=4.0)
        self.tap("stopTake")
        self.stat("review", first)
        self.assertEqual((self.p.take, self.p._take_id), ("review", first))
        self.assertFalse(self.stat("countIn", second, wait=4.0))  # Late.
        self.tap("keepTake")
        self.assertEqual(self.asked()[0], "keep")

    def test_a_redo_that_fails_at_once_says_why(self):
        first = self.review()
        self.tap("retake")
        self.assertTrue(self.stat("review", first, message="Stop playback first."))
        self.assertEqual((self.p.take, self.p.error), ("review", "Stop playback first."))
        self.now += 4
        self.p.poll()
        self.assertEqual(self.p.error, "Stop playback first.")

    def test_record_right_after_keep_plans_from_the_take(self):
        self.review()
        self.p.receive("/live/song/get/current_song_time", [150.0])  # Played on into the gap before Fly.
        self.tap("keepTake")
        self.assertEqual(self.p.snapshot()["plan"]["song"], "Blue Moon")

    def test_late_and_repeated_reports_change_nothing(self):
        number = self.record()
        self.assertFalse(self.stat("idle", 0))  # The poll answered before the request arrived.
        self.assertEqual(self.p.take, "countIn")
        self.stat("review", number)
        self.assertFalse(self.stat("review", number))
        self.assertFalse(self.stat("recording", number))
        self.stat("idle", number)
        step = self.p.take_step
        for state in ("review", "recording", "playing", "countIn"):
            self.assertFalse(self.stat(state, number))
        self.assertEqual((self.p.take, self.p.take_step), ("idle", step))
        for broken in ([], [1], [1, 2, "review"], [1, 2, "dancing", 0, 0, 0, ""],
                       [1, 2, "review", float("nan"), 0, 0, ""], [0, 2, "review", 0, 0, 0, ""]):
            self.assertFalse(self.p.receive("/stagerig/stat_take", broken))
        for broken in ([1], [1, "{"], [1, json.dumps({"key": 9})], [1, "[1]"]):
            self.assertFalse(self.p.receive("/stagerig/clips", broken))
            self.assertFalse(self.p.receive("/stagerig/set", broken))

    def test_a_second_tap_or_a_second_phone_does_no_harm(self):
        step = self.p.take_step
        self.record(step=step)
        self.tap("recordTake", step=step)  # Same picture: ignored.
        self.tap("stopTake", step=step)    # Record then Cancel as a double tap.
        self.tap("recordTake")             # A phone without steps.
        self.assertEqual(len(self.sent), 1)
        number = self.number()
        self.stat("recording", number)
        self.assertGreater(self.p.take_step, step)
        self.tap("stopTake")
        self.tap("stopTake")
        self.tap("stop")
        self.assertEqual([m[2] for m in self.sent], ["record", "stop"])
        self.stat("review", number)
        shown = self.p.take_step
        self.tap("keepTake", step=shown)
        self.tap("retake", step=shown)
        self.tap("keepTake")
        self.assertEqual([m[2] for m in self.sent], ["record", "stop", "keep"])
        self.stat("idle", number)
        self.tap("keepTake")
        self.tap("stopTake")
        self.assertEqual(len(self.sent), 3)

    def test_stop_counts_during_the_whole_take_whatever_the_phone_shows(self):
        self.record(step=self.p.take_step)
        counting = self.p.take_step
        number = self.number()
        self.stat("recording", number)
        self.assertGreater(self.p.take_step, counting)
        self.tap("stopTake", step=counting)  # Tapped while the count-in ended.
        self.assertEqual([m[2] for m in self.sent], ["record", "stop"])
        self.stat("review", number)
        self.tap("keepTake", step=counting)  # Everything else needs the picture of now.
        self.assertEqual(len(self.sent), 2)

    def test_a_sentence_that_was_taken_back_is_shown_again(self):
        number = self.review()
        for message, shown in (("Trouble", "Trouble"), ("Trouble", ""), ("", ""), ("Trouble", "Trouble")):
            self.p.error = ""
            self.stat("review", number, message=message)
            self.assertEqual(self.p.error, shown)

    def test_record_needs_an_armed_track_and_a_still_transport(self):
        for message, change in (("No sound is on", lambda: self.rig.raw_tracks[1].update(arm=False)),
                                ("Stop playback", lambda: setattr(self.rig, "is_playing", True)),
                                ("count-in", lambda: None)):
            self.rig.raw_tracks[1]["arm"], self.rig.is_playing = True, False
            change()
            with self.assertRaisesRegex(ValueError, message):
                self.p.perform({"type": "recordTake", "bars": 3 if message == "count-in" else 2})
        self.assertEqual(self.sent, [])

    def test_a_recording_started_in_live_is_followed(self):
        self.stat("recording", 0, 64.0, -1.0)
        self.assertEqual(self.p.snapshot()["take_info"],
                         {"playing": False, "song": "Blue Moon", "start": 64.0, "end": None, "view": "arrangement"})
        self.tap("stopTake")
        self.assertEqual(self.asked(), ("stop",))
        self.stat("review", 0, 64.0, -1.0)
        self.stat("recording", 0, 0.0, -1.0)
        self.assertEqual(self.p.take, "recording")

    def test_messages_are_shown_once(self):
        number = self.record()
        self.stat("idle", number, message="Nothing was recorded.")
        self.assertEqual(self.p.error, "Nothing was recorded.")
        self.p.error = ""
        self.stat("idle", number, message="Nothing was recorded.")
        self.assertEqual(self.p.error, "")

    def test_the_flash_and_the_sync_guide(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
            number = self.record(clapper=True)
            with wave.open(str(Path(folder) / "Music/Third Hand/StageRig-sync-48k.wav")) as wav:
                self.assertEqual((wav.getframerate(), wav.getnframes()), (48000, 1600))
            self.stat("countIn", number, wait=2.0)
            self.assertEqual(self.p.clap_id, 0)
            self.stat("recording", number)
            self.stat("recording", number)
            self.assertEqual(self.p.clap_id, 1)
            self.stat("review", number)
            self.tap("retake", clapper=True)
            redo = self.number()
            self.stat("countIn", redo)
            self.stat("review", number)  # Cancelled: the first take still gets its guide.
            self.tap("keepTake")
            self.assertEqual(self.asked(), ("keep", 1, 0))
            self.p._bridge_until = 0
            self.stat("idle", number)
            with self.assertRaisesRegex(ValueError, "sync guide"):
                self.p.perform({"type": "recordTake", "clapper": True})

    def test_play_back_to_start_and_setlist_send_the_place_first(self):
        self.p.receive("/live/song/get/current_song_time", [200.0])
        self.tap("toStart")
        self.assertEqual((self.sent[-1][0], self.sent[-1][2]), ("/stagerig/locate", 160.0))
        self.tap("play")
        self.assertEqual((self.sent[-1][0], self.sent[-1][2]), ("/stagerig/play", 160.0))
        self.now += 1
        self.tap("play")  # Live's own playhead is exact; the phone only has whole beats.
        self.assertEqual(self.sent[-1][2], -1.0)
        self.tap("jumpLocator", index=1)
        self.assertEqual((self.sent[-1][0], self.sent[-1][2]), ("/stagerig/locate", 16.0))
        self.assertEqual(self.p.song_time, 16.0)
        self.assertFalse(self.p.receive("/live/song/get/current_song_time", [200.0]))  # Asked before the move.
        self.assertEqual(self.p.song_time, 16.0)
        self.p._locate(34.25)  # A bar of a prepared song.
        self.assertEqual((self.sent[-1][0], self.sent[-1][2]), ("/stagerig/locate", 34.25))
        self.assertNotIn("/live/song/continue_playing", [m[0] for m in self.sent])
        self.rig.is_playing = True
        self.tap("jumpLocator", index=2)  # Live keeps its launch quantization.
        self.assertEqual(self.sent[-1], ("/live/song/cue_point/jump", 2))

    def test_a_refused_move_or_play_says_why(self):
        for kind, address in (("toStart", "/stagerig/locate"), ("play", "/stagerig/play")):
            self.tap(kind)
            self.assertTrue(self.p.receive(address, [0, self.p._request, f"No {kind}."]))
            self.assertEqual(self.p.error, f"No {kind}.")
        self.assertFalse(self.p.receive("/stagerig/play", [0, 1, "Old."]))

    def test_moving_on_from_a_playing_take_locates(self):
        number = self.record()
        self.stat("playing", number)
        self.rig.is_playing = True
        self.tap("jumpLocator", index=2)
        self.assertEqual(self.sent[-1][0], "/stagerig/locate")

    def test_record_armed_in_live_while_stopped_does_not_block_play(self):
        self.p.receive("/live/song/get/record_mode", [1])
        self.tap("play")
        self.assertEqual(self.sent[-1][0], "/stagerig/play")

    def test_stop_and_panic(self):
        self.tap("stop")
        self.assertEqual(self.sent, [("/live/song/stop_playing",)])
        number = self.record()
        self.tap("stop")
        self.assertEqual(self.asked(), ("stop",))
        self.p.panic()
        self.assertIn(("/stagerig/panic", 1), self.sent)
        self.assertFalse(self.stat("recording", number))
        self.assertEqual(self.p.take, "idle")

    def test_a_quiet_live_or_sync_live_does_not_lose_the_take(self):
        number = self.record()
        self.stat("recording", number)
        self.now += 11
        self.p.reset()
        self.assertEqual((self.p.take, self.p.snapshot()["can_record"]), ("recording", False))
        self.assertFalse(self.p.poll())
        self.stat("review", number)
        self.assertEqual(self.p.take, "review")

    def test_only_an_answer_that_should_have_come_with_its_name_makes_a_script_older(self):
        """A Live that is busy with a big set may answer other questions long before."""
        started, said = Performance(rig_stub([])), []
        for address, args in (("/live/song/get/beat", [4]), ("/live/song/get/record_mode", [0])):
            for _ in range(2):
                started.receive(address, args)
                said.append(started.snapshot()["live"] and started.snapshot()["live"]["script"])
                self.now += 3
        self.assertEqual(said, [None, None, None, ""])

    def test_an_older_bridge_records_nothing_and_plays_as_before(self):
        self.record()
        for _ in range(3):
            self.p.receive("/stagerig/status", STATUS)
        self.now += 5
        self.assertEqual((self.p.take, self.p.snapshot()["plan"]), ("idle", None))
        with self.assertRaisesRegex(ValueError, "Close and reopen Ableton Live once"):
            self.p.perform({"type": "recordTake"})
        self.sent.clear()
        for kind in ("play", "toStart", "stop"):
            self.tap(kind)
        self.assertEqual(self.sent, [("/live/song/continue_playing",), ("/live/song/set/current_song_time", 0.0),
                                     ("/live/song/stop_playing",)])

    def test_clips_arrive_in_parts(self):
        rows = [[0, 0.0, 64.0, 7, 0], [0, 64.0, 96.0, 7, 0]]
        self.assertFalse(self.clips(rows[:1], key=2, part=1, parts=2))
        self.assertFalse(self.clips([], key=1))  # An older reading.
        self.assertTrue(self.clips(rows[1:], key=2, part=2, parts=2))
        self.assertEqual(self.p.clips, rows)
        self.assertEqual(self.p.snapshot()["set_songs"][0]["end"], 96.0)
        self.p.sync()  # A restarted Live starts counting again.
        self.assertTrue(self.clips(rows[:1], key=1))

    def test_a_new_picture_of_the_set_asks_for_the_clips(self):
        for part in (1, 2):
            self.assertFalse(self.p.receive("/stagerig/set", [1, json.dumps({"part": part})]))
        self.assertEqual(self.sent, [("/stagerig/clips",)])
        self.rig.follows = True
        self.sent.clear()
        self.p.poll()
        self.assertNotIn("/live/song/get/track_data", [m[0] for m in self.sent])


class DemoTests(Clock):
    def setUp(self):
        super().setUp()
        timer = patch("demo_take.threading.Timer")
        timer.start()
        self.addCleanup(timer.stop)
        self.rig = server.RigController.__new__(server.RigController)
        self.rig.__dict__.update(vars(rig_stub([])), raw_tracks={}, device_params={}, data={})
        self.p = self.rig.performance = Performance(self.rig, demo=True)
        self.rig._demo_rig()

    def wait(self, seconds):
        self.now += seconds
        self.p._demo.step()

    def tap(self, kind, **more):
        self.assertTrue(self.p.perform({"type": kind, **more}))

    def test_the_whole_take_without_live(self):
        state = self.p.snapshot()
        self.assertEqual(state["plan"], {"song": "", "start": 0.0, "end": 128.0, "sure": True})
        self.assertTrue(state["can_record"])
        self.tap("jumpLocator", index=2)
        self.assertEqual(self.p.song_time, 48)
        self.tap("recordTake", bars=1)
        self.assertEqual((self.p.take, self.p.song_time), ("countIn", 0.0))
        self.assertAlmostEqual(self.p.snapshot()["count_in"], 4 * 60 / 108, 2)
        self.wait(3)
        self.assertEqual(self.p.take, "recording")
        self.wait(72)  # 128 beats at 108 BPM take 71 seconds.
        self.assertEqual((self.p.take, self.p.playing, self.p.song_time), ("review", True, 0.0))
        self.wait(72)
        self.assertEqual((self.p.take, self.p.playing, self.rig.is_playing), ("review", False, False))
        self.tap("replayTake")
        self.assertTrue(self.p.playing)
        self.tap("stopTake")
        self.tap("retake", bars=0)
        self.wait(0)
        self.tap("stopTake")
        self.assertEqual((self.p.take, self.p.playing), ("review", True))
        self.tap("stopTake")
        self.tap("keepTake")
        self.assertEqual((self.p.take, self.p.song_time), ("idle", 0.0))

    def test_a_song_of_the_demo_keeps_its_key_when_its_chords_come(self):
        songs = self.rig.songs = server.DemoSongs(self.rig)
        songs.drafts = {5}
        songs._make_active(5)
        self.tap("transpose", step=1)
        songs._heard(5)
        songs._make_active(5)
        self.assertEqual(self.p.snapshot()["transpose"], 1)
        songs._make_active(6)
        self.assertEqual(self.p.snapshot()["transpose"], 0)

    def test_the_list_of_takes_without_live(self):
        self.assertEqual(self.p.snapshot()["takes"], [])
        for kind in ("recordTake", "retake"):
            self.tap(kind, bars=0)
            self.wait(0)
            self.wait(5)
            self.tap("stopTake")
            self.tap("stopTake")
            self.now += 5
        takes = self.p.snapshot()["takes"]
        self.assertEqual([(t["name"], t["on"], t["open"]) for t in takes], [("Take 2", True, True), ("Take 1", False, False)])
        self.tap("openTake", id=takes[1]["id"])
        self.assertTrue(self.p.playing)
        self.tap("stopTake")
        self.assertEqual([t["on"] for t in self.p.snapshot()["takes"]], [False, True])
        self.now += 5
        self.tap("renameTake", id=takes[1]["id"], name="Best")
        self.now += 5
        self.tap("deleteTake", id=takes[1]["id"])
        self.assertEqual((self.p.take, self.p.snapshot()["takes"][1]["gone"]), ("idle", True))
        self.now += 5
        self.tap("undoTake", id=takes[1]["id"])
        self.assertEqual([(t["name"], t["gone"]) for t in self.p.snapshot()["takes"]], [("Take 2", False), ("Best", False)])

    def test_cancel_goes_back_and_play_and_stop_work(self):
        self.tap("jumpLocator", index=2)
        self.tap("recordTake", bars=2)
        self.tap("stopTake")
        self.assertEqual((self.p.take, self.p.song_time), ("idle", 48))
        self.tap("play")
        self.wait(10)
        self.assertEqual(self.p.song_time, 66)
        self.tap("stop")
        self.assertFalse(self.rig.is_playing)

    def test_play_next_to_a_song_moves_the_playhead(self):
        songs = server.DemoSongs(self.rig)
        songs.play_next = "play"
        songs._make_active(0)
        self.assertIsNotNone(self.p._demo._timer)  # Without it, Live seems to play and stays at the start.
        self.wait(10)
        self.assertAlmostEqual(self.p.song_time, 10 * self.rig.tempo / 60)

    def test_the_song_of_the_demo_has_its_own_channel_like_in_live(self):
        songs, was = server.DemoSongs(self.rig), {"index", "identity", "role", "name", "color"}
        self.rig.send_slots_ok = {0: True, 1: True}
        with patch.object(server, "DEMO", True):
            self.assertNotIn("backing", [c["role"] for c in self.rig._mix_tracks()])
            seen, walk = set(), iter(self.rig.raw_tracks)
            next(walk)
            for i, name in ((5, "Cold Coffee"), (6, "Harbour Lights")):
                songs._make_active(i)
                next(walk)  # Panic walks over the tracks while another thread opens a song.
                channel, *others = self.rig._mix_tracks()
                self.rig.raw_tracks[channel["index"]]["volume"] = .5  # Turned down, only for this song.
                self.assertEqual((channel["role"], channel["name"], channel["volume"]), ("backing", name, .85))
                self.assertEqual(set(channel) - was, {"volume"})  # Live gives it no Mute, Solo or sends.
                self.assertEqual([c["role"] for c in others], ["instrument"] * 8)
                seen.add(channel["identity"])
            self.assertEqual(len(seen), 2)  # Another song is another track.
            songs.do({"do": "close"})
            self.assertNotIn("backing", [c["role"] for c in self.rig._mix_tracks()])

    def test_the_demo_shows_a_long_title_short_and_still_finds_its_song(self):
        songs = server.DemoSongs(self.rig)
        full = "Harbour Lights (Live at the Old Mill, the Long Version)"
        row = songs.home()["set"]["songs"][6]
        self.assertEqual((row["title"], row["kind"], row["state"]), ("Harbour Lights", "Live", "offline"))
        self.assertEqual([r["title"] for r in songs.find("old mill")], ["Harbour Lights"])
        songs.do({"do": "play", "item": row["id"], "go": "stop"})
        self.assertEqual((songs.next["title"], songs.next["kind"], songs.next["rendition"]), ("Harbour Lights", "Live", row["rendition"]))
        songs._make_active(6)
        self.assertEqual((songs.active["title"], songs.active["kind"]), ("Harbour Lights", "Live"))
        chart = songs.chart(row["rendition"])
        self.assertEqual((chart["title"], chart["kind"], chart["full"]), ("Harbour Lights", "Live", full))
        self.assertIn(full, songs.file(row["rendition"], "text"))
        self.p.song_time = chart["end"]
        self.assertEqual(songs.now()["next"]["title"], "Glass Elevator")  # The one below it in the list.


def track(*devices):
    return Obj(devices=list(devices), has_midi_input=True, arm=True, can_be_armed=True)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.handlers = {}
        self.song = Obj(tracks=[track(), track()], tempo=95,
                        is_playing=False, record_mode=False, session_record=False)
        self.osc = Obj(_remote_addr=("127.0.0.1", 11001), add_handler=self.handlers.__setitem__)
        self.manager = Obj(osc_server=self.osc, song=self.song, _send_midi=Mock())
        with patch("stagerig_take.log"):  # This song has too little for a take.
            attach(self.manager)

    def test_panic_on_control_surface_output_only(self):
        self.osc._remote_addr = ("192.0.2.1", 11001)
        self.assertIsNone(self.handlers["/stagerig/panic"]([1]))
        self.manager._send_midi.assert_not_called()
        self.osc._remote_addr = ("127.0.0.1", 11001)
        self.handlers["/stagerig/panic"]([1])
        self.assertEqual(self.manager._send_midi.call_count, 32)
        for channel in range(16):
            self.manager._send_midi.assert_any_call((0xB0 | channel, 64, 0))
            self.manager._send_midi.assert_any_call((0xB0 | channel, 123, 0))

    def test_import_new_track_only_rollback_on_failure(self):
        importer = self.handlers["/stagerig/import"]
        self.song.tracks[0].create_audio_clip = Mock()
        self.song.create_audio_track = lambda i: self.song.tracks.append(
            Obj(arrangement_clips=[], create_audio_clip=Mock(side_effect=RuntimeError())))
        self.song.delete_track = self.song.tracks.pop
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
            wav = Path(folder) / "Music/Third Hand/StageRig-abcdef012345.wav"
            wav.parent.mkdir(parents=True)
            wav.touch()
            self.assertEqual(importer([str(wav), 120])[0], 0)
            self.assertEqual(importer([wav.name, 120])[0], 0)
            self.assertEqual(len(self.song.tracks), 2)
            self.assertEqual(self.song.tempo, 95)
            self.song.is_playing = True
            self.assertEqual(importer([wav.name, 120])[0], 0)
            self.song.is_playing = False
            self.song.create_audio_track = lambda i: None
            self.assertEqual(importer([wav.name, 120])[0], 0)
            self.assertFalse(hasattr(self.song.tracks[-1], "name"))
            self.song.create_audio_track = lambda i: self.song.tracks.append(Obj(create_audio_clip=Mock()))
            self.assertEqual(importer([wav.name, 120]), (1,))
            self.song.tracks[-1].create_audio_clip.assert_called_once_with(str(wav), 0.0)
            self.assertEqual(self.song.tempo, 120)
            self.song.tracks[0].create_audio_clip.assert_not_called()


class ReceiverTests(unittest.TestCase):
    def test_group_routing_empty_track_to_rack_and_moved_macros(self):
        import server

        rig = server.RigController.__new__(server.RigController)
        rig.lock = threading.RLock()
        rig.connected = True
        rig.tempo = 120
        rig.last_track_sig = None
        rig.raw_tracks, rig.device_params, rig.data = {}, {}, {}
        rig.listened_tracks = set()
        rig.performance = Performance(rig)
        rig._schedule_broadcast = Mock()
        rig.send_osc = Mock()
        rig.recv_sock = Mock()

        def deliver(packets):
            pending = iter(packets)

            def recv(n):
                packet = next(pending, None)
                if packet is None:
                    rig._running = False
                    packet = ("/live/test", "ok")
                return server.osc_encode(*packet), ("127.0.0.1", 0)

            rig.recv_sock.recvfrom.side_effect = recv
            rig._running = True
            with patch.object(server, "obs"):
                rig._recv_loop()

        deliver([
            ("/live/song/get/track_names", "Keys", "Piano"),
            ("/stagerig/status", 1, 1, 1, 0, 0, 999, 0),
            ("/live/track/get/can_be_armed", 0, 0),
            ("/live/track/get/has_midi_input", 0, 0),
            ("/live/track/get/can_be_armed", 1, 1),
            ("/live/track/get/has_midi_input", 1, 1),
            ("/live/song/get/track_data", -1, 0),
            ("/live/track/get/devices/name", 1),
            ("/live/track/get/devices/name", 1, "Rack"),
            ("/live/track/get/devices/can_have_chains", 1, 1),
        ])
        rig.send_osc.assert_any_call("/stagerig/t*kes")
        rig.send_osc.assert_any_call("/live/track/get/devices/can_have_chains", 1)
        self.assertFalse(any(c.args[0] == "/live/track/get/send" for c in rig.send_osc.call_args_list))
        self.assertFalse(any(c.args == ("/live/track/get/input_routing_type", 0)
                             for c in rig.send_osc.call_args_list))
        self.assertEqual(rig.raw_tracks[1]["group"], "Keys")

        def params(device):
            return [("/live/device/get/parameters/" + name, 1, device, *data)
                    for name, data in [("name", ("Device On", "Space")), ("value", (1, 56)),
                                       ("min", (0, 0)), ("max", (1, 127))]]

        deliver(params(0))
        self.assertEqual(rig._build_buses_and_tracks()[1][0]["macros"][0]["value"], 56)
        deliver([("/live/track/get/devices/name", 1, "Pitch", "Rack"),
                 ("/live/track/get/devices/can_have_chains", 1, 0, 1)])
        self.assertNotIn((1, 0), rig.device_params)
        for prop in ("name", "value", "min", "max"):
            rig.send_osc.assert_any_call("/live/device/get/parameters/" + prop, 1, 1)
        deliver(params(1))
        macro = rig._build_buses_and_tracks()[1][0]["macros"][0]
        self.assertEqual(macro, {"name": "Space", "device": 1, "param": 1,
                                 "min": 0, "max": 127, "value": 56})


if __name__ == "__main__":
    unittest.main()
