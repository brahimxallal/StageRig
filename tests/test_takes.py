"""Which take is heard, and how an older one comes back: stagerig_take.py and stagerig_takes.py in the fake Live."""

import itertools
import json
import time
import unittest
from unittest.mock import patch

from stagerig_takes import Kept, contains
from test_bridge import Stage, StageCase
from tests.fake_live import Device, FakeLive, Lane, Loop


def notes(pitch):
    return [(b + .25, .5, pitch) for b in range(400)]


class TakeStage(Stage):
    def __init__(self, test, audio=False, **options):
        self.takes = []
        super().__init__(test, **options)
        if audio:
            self.keys.arm = False
            self.keys = self.live.track("Voice", audio=True, armed=True)

    def receive(self, address, args, way):
        if address == "/stagerig/takes":
            data = json.loads(args[1])
            self.takes = (self.takes if data["part"] > 1 else []) + data["takes"]
        super().receive(address, args, way)

    def play(self, seconds, pitch=60, redo=False, start=0.0):
        """Record or redo for some seconds until the review."""
        self.live.played = notes(pitch) if pitch else []
        number = self.take("redo", 0) if redo else self.record(start)
        self.until("recording").run(seconds)
        self.take("stop")
        self.until("review", 60).run(.1)
        return number

    def heard(self):
        """Every clip that sounds, by track: (start, end, pitches or file)."""
        return {t.name: sorted((round(c.start_time), round(c.end_time), c.file or sorted({n[2] for n in c.notes}))
                               for c in t.arrangement_clips if not c.muted and (c.file or c.notes))
                for t in self.song.tracks if not t.mute and any(not c.muted for c in t.arrangement_clips)}

    def kept(self):
        return [c for t in self.song.tracks if t.name == "Third Hand kept" for c in t.arrangement_clips]


class CopyTests(unittest.TestCase):
    """When a copy isn't needed, because another clip has all of it."""

    def setUp(self):
        self.live = FakeLive()
        self.keys, self.voice = self.live.track("Keys"), self.live.track("Voice", audio=True)

    def clip(self, start, end, *beats, file="", **more):
        """beats: where a note is in the song"""
        clip = self.live.clip(self.voice if file else self.keys, start, end, "", file, [(at - start, .5, 60) for at in beats])
        for name, value in more.items():
            setattr(clip, name, value)
        return self.live.wrap(clip)

    def test_a_clip_with_notes_has_all_of_another_only_at_the_same_place(self):
        whole = self.clip(0, 16, 1, 9)
        for why, one, two, has in (
                ("the end of it", whole, (8, 16, 9), True), ("the front of it", whole, (0, 8, 1), True),
                ("other notes", whole, (8, 16, 10), False), ("the end is longer, with a rest", whole, (8, 20, 9), False),
                ("a rest comes before it", self.clip(8, 16, 9), (4, 16, 9), False)):
            with self.subTest(why):
                self.assertEqual(contains(one, self.clip(*two)), has)
        steps = self.clip(0, 16, midi_clip_type=1)
        self.assertFalse(contains(steps, self.clip(0, 16, midi_clip_type=1)))  # Nobody can read what is in them.

    def test_a_clip_with_sound_has_all_of_another_only_if_the_same_place_of_the_file_is_heard(self):
        def clip(start, end, marker, file="C:/a.wav", warping=True, **more):
            return self.clip(start, end, file=file, start_marker=marker, warping=warping, **more)

        for why, one, two, has in (
                ("the same", clip(0, 16, 2), clip(0, 16, 2), True), ("moved inside", clip(0, 16, 2), clip(0, 16, 3), False),
                ("the end of it", clip(0, 16, 2), clip(8, 16, 10), True),
                ("the front of it", clip(0, 16, 2), clip(0, 8, 2), True),
                ("moved inside, and the end of it", clip(0, 16, 2), clip(8, 16, 2), False),
                ("another file", clip(0, 16, 2), clip(8, 16, 10, "C:/b.wav"), False),
                ("the same, not warped", clip(0, 16, 1, warping=False), clip(0, 16, 1, warping=False), True),
                ("its marker is in seconds", clip(0, 16, 2, warping=False), clip(8, 16, 10), False),
                ("the marker of the other is in seconds", clip(0, 16, 2), clip(0, 8, 2, warping=False), False),
                ("it repeats", clip(0, 16, 2, looping=True), clip(8, 16, 10), False)):
            with self.subTest(why):
                self.assertEqual(contains(one, two), has)
        slot = Loop(self.live, self.voice, 32.0, "", "C:/a.wav")
        slot.start_time = 4.0  # It was started there last.
        self.assertFalse(contains(self.live.wrap(slot), clip(4, 12, 0)))

    def test_only_the_same_clip_in_a_lane_of_live_will_do_for_a_copy(self):
        clip = self.clip(4, 12, 5)
        for start, end, beat, has in ((4, 12, 5, True), (4, 12, 6, False), (4, 13, 5, False), (3, 12, 5, False)):
            with self.subTest(start=start, end=end, beat=beat):
                lane = Lane(self.live, "Take 1")
                lane.arrangement_clips = [self.clip(20, 24).thing, self.clip(start, end, beat).thing]
                self.keys.take_lanes = [Lane(self.live, "Take 2"), lane]
                self.assertEqual(Kept._in_a_lane(self.live.wrap(self.keys), clip), has)


class TakesTests(StageCase):
    def stage(self, **options):
        return TakeStage(self, **options)

    def assertTidy(self, stage):
        super().assertTidy(stage)
        self.assertTrue(all(t.mute for t in stage.song.tracks if t.name == "Third Hand kept"))

    def test_exactly_one_take_is_heard_after_any_redo(self):
        for audio in (False, True):
            for lengths in ((8, 3, 5), (3, 8, 3), (4, 4, 4), (8, 5, 2)):
                for lanes in (True, False):
                    with self.subTest(audio=audio, lengths=lengths, lanes=lanes):
                        stage = self.stage(audio=audio)
                        for number, (seconds, pitch) in enumerate(zip(lengths, (60, 72, 84))):
                            if not lanes:
                                stage.keys.take_lanes = []
                            stage.play(seconds, pitch, redo=number > 0)
                            (heard,) = stage.heard()[stage.keys.name]
                            self.assertAlmostEqual(heard[1], seconds * 2, delta=1)
                            if not audio:
                                self.assertEqual(heard[2], [pitch])
                        self.assertEqual(len(stage.kept()), 2)
                        self.assertTidy(stage)

    def test_notes_of_the_last_pass_end_before_a_redo_and_after_each_take(self):
        stage, sent = self.stage(), []

        def hush():
            sent.append((stage.song.running, stage.song.record_mode, stage.states[-1][1]))
            if len(sent) == 1:
                raise RuntimeError("The MIDI port is gone.")

        stage.part.hush = hush
        with self.assertLogs("abletonosc", "WARNING"):
            stage.play(3)
        self.assertEqual(sent, [(False, False, "recording")])
        stage.take("replay")
        stage.until("playing").run(.5)
        stage.take("redo", 1)
        stage.until("countIn")
        self.assertEqual(sent[1:], [(False, False, "playing")])
        stage.until("recording").run(2)
        stage.take("stop")
        stage.until("review", 60)
        self.assertEqual(len(sent), 3)
        self.assertTidy(stage)

    def test_an_error_that_nobody_expects_is_written_down_and_a_refusal_is_not(self):
        for error, told, lines in ((RuntimeError("no reason"), "Live couldn't finish that. Check the take in Live.", 1),
                                   (ValueError("Try again."), "Try again.", 0)):
            stage = self.stage()
            with patch("stagerig_take.log") as log, patch.object(stage.part, "_listen", side_effect=error):
                stage.record(0.0)
                stage.run(3)
            self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("review", told))
            self.assertEqual([call.args[1:] for call in log.warning.call_args_list], [(error,)] * lines)
            self.assertTidy(stage)
        stage = self.stage()
        with patch("stagerig_take.log") as log:
            stage.live.close_set()
            stage.run(3)
        self.assertLess(log.warning.call_count, 5)  # The set is gone. That isn't said a hundred times a second.

    def test_a_take_is_busy_from_the_tap_until_its_clips_are_in_order(self):
        stage, busy = self.stage(), []

        def look():
            busy.append((stage.states[-1][1], stage.part.busy()))
        first = stage.record(0.0, end=4.0, quiet=0.0, bars=1)
        stage.run(9, look)
        self.assertEqual([on for state, on in busy if state in ("countIn", "recording")].count(False), 0)
        self.assertEqual([on for state, on in busy if state == "playing"].count(True), 0)
        self.assertFalse(stage.part.busy())
        stage.play(3, 72, redo=True)
        stage.run(1)
        del busy[:]
        stage.take("open", first)
        stage.run(.5, look)
        before = [on for state, on in busy if state == "review"]
        self.assertTrue(before and all(before))  # Copies are being laid out, so no track may go now.
        self.assertEqual(busy[-1], ("playing", False))
        del busy[:]
        stage.take("stop")
        stage.run(.5, look)
        self.assertIn(("playing", True), busy)  # What the playback has borrowed goes back.
        self.assertEqual(busy[-1], ("review", False))

    def test_two_taps_at_the_end_of_the_playback_count_both(self):
        for second, state in (("keep", "idle"), ("redo", "recording")):
            with self.subTest(second):
                stage = self.stage(delay=3)
                stage.record(0.0, end=8.0, quiet=0.0)
                stage.until("playing").run(1)
                stage.states.clear()
                stage.take("stop")
                stage.take(second, 0, 0)
                stage.run(2)
                self.assertNotIn("review", stage.path())
                self.assertEqual(stage.states[-1][1], state)

    def test_a_redo_on_another_track_silences_the_first_one(self):
        stage = self.stage()
        synth = stage.live.track("Synth")
        stage.play(4)
        stage.keys.arm, synth.arm = False, True
        stage.play(3, 72, redo=True)
        self.assertEqual(stage.heard(), {"Synth": [(0, 6, [72])]})
        self.assertTidy(stage)

    def test_a_recording_on_another_track_is_a_layer_and_both_are_heard(self):
        stage = self.stage()
        bass = stage.live.track("Bass")
        stage.play(4)
        stage.take("keep", 0, 0)
        stage.run(.5)
        stage.keys.arm, bass.arm = False, True
        stage.play(3, 36)
        self.assertEqual(set(stage.heard()), {"Keys", "Bass"})
        self.assertEqual([t["on"] for t in stage.takes], [True, True])

    def test_recording_the_same_place_again_replaces_the_kept_take(self):
        stage = self.stage()
        stage.play(8)
        stage.take("keep", 0, 0)
        stage.run(.5)
        stage.play(3, 72)
        self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72])]})

    def test_a_part_recorded_into_a_kept_take_leaves_the_rest_of_it(self):
        stage = self.stage()
        stage.play(8)
        stage.take("keep", 0, 0)
        stage.run(.5)
        stage.play(1, 72, start=8.0)
        self.assertEqual(stage.heard(), {"Keys": [(0, 8, [60]), (8, 10, [72]), (10, 16, [60])]})
        self.assertTidy(stage)

    def test_a_redo_leaves_every_clip_of_the_player_alone(self):
        stage = self.stage()
        stage.live.clip(stage.keys, 24.0, 32.0, "mine")
        pad = stage.live.track("Pad")
        stage.live.clip(pad, 0.0, 32.0, "pad")
        stage.play(8)
        stage.play(3, 72, redo=True)
        self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72]), (24, 32, [60])], "Pad": [(0, 32, [60])]})

    def test_opening_a_take_leaves_no_copy_of_what_it_does_not_touch(self):
        """The second keyboard was armed a little later, so there the take begins behind a clip of the player."""
        stage = self.stage()
        pad = stage.live.track("Pad")
        mine = stage.live.clip(pad, 0.0, 2.0, "mine", notes=[(0.0, 1.0, 50)])
        stage.live.played = notes(60)
        first = stage.record(0.0)
        stage.until("recording").run(1.2)
        pad.arm = True
        stage.run(3)
        stage.take("stop")
        stage.until("review").run(1)
        stage.keys.arm = False
        stage.play(1, 72, start=5.0)
        stage.run(1)
        stage.take("open", first)
        stage.until("playing").until("review").run(1)
        self.assertEqual(stage.heard(), {"Keys": [(0, 8, [60])], "Pad": [(0, 2, [50]), (2, 8, [60])]})
        self.assertIn(mine, pad.arrangement_clips)
        self.assertNotIn("mine", [c.name for c in stage.kept()])
        self.assertTidy(stage)

    def test_a_note_held_over_the_end_of_a_redo_does_not_come_back(self):
        stage = self.stage()
        stage.live.played = [(1.0, 14.0, 48)]
        stage.record(0.0)
        stage.until("recording").run(8)
        stage.take("stop")
        stage.until("review", 60)
        stage.play(3, 72, redo=True)
        self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72])]})
        self.assertFalse([c for c in stage.keys.arrangement_clips if not c.muted and c.start_time > 1])

    def test_an_empty_redo_brings_the_take_back(self):
        for audio, lanes in ((False, True), (False, False)):
            with self.subTest(audio=audio, lanes=lanes):
                stage = self.stage()
                first = stage.play(6)
                if not lanes:
                    stage.keys.take_lanes = []
                before = stage.heard()
                stage.play(3, 0, redo=True)
                self.assertEqual(stage.states[-1][:2], [first, "review"])
                self.assertIn("The take before is back", stage.states[-1][5])
                self.assertEqual(stage.heard(), before)
                self.assertEqual([(t["id"], t["on"]) for t in stage.takes], [(first, True)])
                stage.play(3, 72, redo=True)  # And from there Redo works as before.
                self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72])]})
                self.assertTidy(stage)

    def test_an_empty_recording_leaves_older_clips_heard(self):
        stage = self.stage()
        stage.live.clip(stage.keys, 0.0, 16.0, "old")
        stage.live.played = []
        stage.record(4.0)
        stage.until("recording").run(2)
        stage.take("stop")
        stage.until("idle").run(.5)
        self.assertEqual(stage.heard(), {"Keys": [(0, 16, [60])]})

    def test_a_redo_records_on_what_is_armed_now_and_the_rest_of_the_take_is_silent_at_once(self):
        for end in ("played", "empty", "cancelled"):
            with self.subTest(end=end):
                stage = self.stage()
                synth = stage.live.track("Synth", armed=True)
                stage.play(4)
                before = stage.heard()
                self.assertEqual(set(before), {"Keys", "Synth"})
                synth.arm = False
                stage.live.played = notes(72) if end == "played" else []
                stage.take("redo", 1)
                stage.until("countIn").run(.5)
                self.assertTrue(synth.arrangement_clips[0].muted)
                if end != "cancelled":
                    stage.until("recording").run(3)
                stage.take("stop")
                stage.until("review", 60).run(1)
                self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72])]} if end == "played" else before)
                self.assertTidy(stage)

    def test_the_phone_hears_that_a_redo_records_on_other_tracks_than_the_take(self):
        stage = self.stage()
        voice, pad = stage.live.track("Voice", armed=True), stage.live.track("Pad")
        for armed, told in (((True, True, False), ""), ((True, True, False), ""), ((False, True, True), "Redo records on Voice "
                            "and Pad now. The last take was on Keys and Voice."), ((False, True, True), "")):
            stage.keys.arm, voice.arm, pad.arm = armed
            stage.take("redo", 0) if "review" in stage.path() else stage.record(0.0)
            stage.until("countIn")
            self.assertEqual(stage.states[-1][5], told)
            stage.until("recording").run(2)
            stage.take("stop")
            stage.until("review")

    def test_a_redo_takes_the_old_part_away_from_a_track_that_is_armed_but_not_played(self):
        stage = self.stage(audio=True)  # A microphone always records something, keys only what is played.
        keys = next(t for t in stage.song.tracks if t.name == "Keys")
        keys.arm = True
        stage.live.clip(keys, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
        stage.play(4)
        stage.live.played = []
        stage.take("redo", 0)
        stage.until("recording").run(3)
        stage.take("stop")
        stage.until("review", 60).run(1)
        self.assertEqual(stage.heard()["Keys"], [(0, 16, [50])])
        self.assertEqual(len(stage.heard()["Voice"]), 1)
        self.assertTidy(stage)

    def test_only_the_keyboard_that_was_not_played_gets_its_clip_back(self):
        stage = self.stage(audio=True)
        keys = next(t for t in stage.song.tracks if t.name == "Keys")
        keys.arm = True
        stage.live.clip(keys, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
        stage.live.clip(stage.keys, 0.0, 16.0, "mine", file="mine.wav")
        stage.live.played = []
        stage.record(0.0)
        stage.until("recording").run(3)
        stage.take("stop")
        stage.until("review").run(1)
        heard = stage.heard()
        self.assertEqual((heard["Keys"], [row[:2] for row in heard["Voice"]]), ([(0, 16, [50])], [(0, 6), (6, 16)]))
        self.assertIn("Voice-", heard["Voice"][0][2])
        self.assertTidy(stage)

    def test_a_keyboard_that_is_not_played_in_a_redo_gets_back_all_that_the_player_had_there(self):
        """Also what the longer redo covers in addition, on two tracks with the same notes, and nothing under another take."""
        stage = self.stage(audio=True)
        pad, synth = stage.live.track("Pad", armed=True), stage.live.track("Synth")
        for track in (pad, synth):
            for start, pitch in ((0.0, 50), (32.0, 52), (42.0, 54)):
                stage.live.clip(track, start, start + 8, notes=[(0.0, 4.0, pitch)])
        self.kept(stage, 4, 60)
        stage.play(4, 72, start=32.0)
        synth.arm = True
        stage.play(6, 0, redo=True)  # Only the microphone hears something this time.
        stage.run(1)
        heard = stage.heard()
        self.assertEqual((heard["Pad"], heard["Synth"]), ([(0, 8, [60]), (32, 40, [52]), (42, 50, [54])],
                                                          [(0, 8, [50]), (32, 40, [52]), (42, 50, [54])]))
        self.assertEqual([clip[:2] for clip in heard["Voice"]], [(0, 8), (32, 44)])
        self.assertTidy(stage)

    def test_a_keyboard_that_is_not_played_in_a_redo_gets_back_nothing_that_was_off(self):
        """Not what the player had switched off before the take or since, and not the takes before."""
        stage = self.stage(audio=True)
        pad = stage.live.track("Pad", armed=True)
        early, _, late = [stage.live.clip(pad, start, start + 4, notes=[(0.0, 2.0, pitch)])
                          for start, pitch in ((0.0, 50), (4.0, 52), (12.0, 54))]
        early.muted = True
        stage.play(4, 72)
        stage.play(4, 74, redo=True)
        late.muted = True
        stage.play(8, 0, redo=True)
        stage.run(1)
        self.assertEqual(stage.heard()["Pad"], [(4, 8, [52])])
        self.assertTidy(stage)

    def test_a_kept_take_under_a_part_comes_back_where_the_redo_of_the_part_is_not_played(self):
        for start, seconds, over, longer in ((0.0, 8, 4.0, 2), (8.0, 1, 0.0, 8)):  # The part lies in it, or covers all of it.
            with self.subTest(over=over):
                stage = self.stage(audio=True)
                stage.live.track("Pad", armed=True)
                self.kept(stage, seconds, 60, start=start)
                before = stage.heard()["Pad"]
                stage.play(longer, 72, start=over)
                stage.play(longer, 0, redo=True)  # Only the microphone hears something this time.
                stage.run(1)
                self.assertEqual(stage.heard().get("Pad"), before)
                self.assertEqual({take["name"]: take["on"] for take in stage.takes},
                                 {"Take 1": True, "Take 2": False, "Take 3": True})
                self.assertTidy(stage)

    def test_an_empty_or_cancelled_redo_leaves_nothing_behind(self):
        for end in ("empty", "cancelled in the count-in", "failed"):
            with self.subTest(end=end):
                stage = self.stage()
                stage.live.clip(stage.keys, 24.0, 32.0, "mine")
                stage.play(4)
                before, tracks = stage.heard(), list(stage.song.tracks)
                if end == "failed":
                    begin = stage.song.begin
                    stage.song.begin = lambda beat: begin(beat + 20)  # Live starts somewhere else.
                    stage.take("redo", 0)
                    stage.run(2)
                    self.assertIn("another place", stage.states[-1][5])
                elif end == "empty":
                    stage.play(3, 0, redo=True)
                else:
                    stage.take("redo", 2)
                    stage.until("countIn").run(1)
                    stage.take("stop")
                stage.until("review").run(1)
                self.assertEqual((stage.heard(), stage.song.tracks), (before, tracks))
                self.assertTidy(stage)

    def test_a_tap_in_the_middle_of_tidying_up_leaves_no_copy_behind(self):
        for action, at in itertools.product(("redo", "delete"), range(9)):
            with self.subTest(action, at=at):
                stage = self.stage()
                stage.live.track("Pad", armed=True)
                stage.live.clip(stage.keys, 24.0, 32.0, "mine")
                number = stage.play(3)
                stage.run(1)
                stage.live.played = []
                for _ in range(1 + (action == "redo")):
                    stage.take("redo", 0)
                    stage.until("recording").run(.5)
                    stage.take("stop")
                    stage.until("review").run(at / 100)
                if action == "delete":
                    stage.take("delete", number)
                stage.run(2)
                self.assertEqual(stage.kept(), [])
                self.assertTidy(stage)

    def test_the_metronome_stays_as_the_player_has_it(self):
        for on in (True, False):
            stage, written = self.stage(), []
            stage.song.metronome, put = on, stage.song.put
            stage.song.put = lambda name, value: written.append(name) or put(name, value)
            stage.play(3)
            stage.play(2, 72, redo=True)
            self.assertIn("record_mode", written)
            self.assertNotIn("metronome", written)

    def test_an_older_take_comes_back_and_the_newer_one_too(self):
        for audio in (False, True):
            with self.subTest(audio=audio):
                stage = self.stage(audio=audio)
                heard = {}
                for seconds, pitch in ((8, 60), (3, 72), (5, 84)):
                    number = stage.play(seconds, pitch, redo=bool(heard))
                    heard[number] = stage.heard()
                numbers = list(heard)
                self.assertEqual([t["id"] for t in stage.takes], numbers[::-1])
                self.assertEqual([t["on"] for t in stage.takes], [True, False, False])
                for number in (numbers[0], numbers[1], numbers[2], numbers[0]):
                    stage.take("open", number)
                    stage.until("playing").until("review", 60).run(.1)
                    self.assertEqual(stage.states[-1][0], number)
                    self.assertEqual(stage.heard(), heard[number])
                    self.assertEqual([t["id"] for t in stage.takes if t["on"]], [number])
                self.assertEqual(len(stage.kept()), 3)  # No copy is made twice.
                self.assertEqual(len([t for t in stage.song.tracks if t.name == "Third Hand kept"]), 3)
                stage.play(2, 90, redo=True)
                self.assertEqual(len(stage.heard()[stage.keys.name]), 1)
                self.assertTidy(stage)

    def test_a_take_is_found_after_its_track_was_renamed_or_copied(self):
        stage = self.stage()
        first = stage.play(4)
        stage.play(3, 72, redo=True)
        stage.keys.name = "Lead"
        stage.live.track("Keys")
        stage.take("open", first)
        stage.until("playing").until("review", 60)
        self.assertEqual(stage.heard(), {"Lead": [(0, 8, [60])]})

    def test_delete_only_mutes_and_undo_brings_it_back(self):
        stage = self.stage()
        first = stage.play(4)
        tracks, before = list(stage.song.tracks), stage.heard()
        stage.take("delete", first)
        stage.run(.5)
        self.assertEqual((stage.states[-1][1], stage.heard()), ("idle", {}))
        self.assertTrue(stage.takes[0]["gone"])
        self.assertEqual(stage.song.tracks, tracks)
        self.assertEqual(len(stage.keys.arrangement_clips), 1)
        stage.take("open", first)
        stage.run(.1)
        self.assertEqual(stage.answers[stage.number], "Tap Undo first.")
        stage.take("undelete", first)
        stage.run(.5)
        self.assertEqual(stage.heard(), before)
        self.assertFalse(stage.takes[0]["gone"])
        self.assertTidy(stage)

    def test_a_take_that_two_phones_delete_comes_back_with_one_undo(self):
        stage = self.stage()
        first, second = stage.play(4), stage.play(2, 72, redo=True)
        before = stage.heard()
        for number in (second, second, first):  # Nobody hears the first one, so there is nothing to switch off.
            stage.take("delete", number)
            stage.run(.5)
        self.assertEqual((stage.heard(), [take["gone"] for take in stage.takes]), ({}, [True, True]))
        stage.take("undelete", second)
        stage.take("undelete", first)
        stage.run(.5)
        self.assertEqual((stage.heard(), [(take["on"], take["gone"]) for take in stage.takes]),
                         (before, [(True, False), (False, False)]))
        self.assertTidy(stage)

    def test_what_the_player_puts_in_the_place_of_a_take_that_nobody_hears_is_not_that_take(self):
        for why, start in (("another one has its place", 0), ("a longer one covers it", 8)):
            with self.subTest(why):
                stage = self.stage()
                first = stage.play(2, start=float(start))
                end = stage.keys.arrangement_clips[0].end_time
                if start:
                    stage.take("keep", 0, 0)
                    stage.run(.5)
                stage.play(8, 72, redo=not start)
                stage.run(1)
                stage.keys.arrangement_clips = []
                stage.live.clip(stage.keys, start, end, "mine", notes=[(1.0, 1.0, 50)])
                self.assertFalse(stage.takes[-1]["on"])
                stage.take("open", first)
                stage.until("playing").until("review", 60).run(1)
                self.assertEqual(stage.heard(), {"Keys": [(start, start + 4, [60])]})
                self.assertIn("mine", [clip.name for clip in stage.kept()])
                self.assertTidy(stage)

    def test_undo_does_not_switch_on_what_the_player_had_muted(self):
        stage = self.stage()
        first = stage.play(4)
        stage.take("keep", 0, 0)
        stage.run(.5)
        stage.keys.arrangement_clips[0].muted = True
        stage.take("delete", first)
        stage.run(.2)
        stage.take("undelete", first)
        stage.run(.2)
        self.assertTrue(stage.keys.arrangement_clips[0].muted)
        self.assertFalse(stage.takes[0]["on"])
        stage.keys.arrangement_clips[0].muted = False
        self.kept(stage, 2, 72, start=32.0)
        self.assertEqual([take["on"] for take in stage.takes], [True, True])

    def test_a_take_under_a_longer_one_is_not_called_heard(self):
        stage = self.stage()
        part = stage.play(1, 72, start=8.0)
        stage.take("keep", 0, 0)
        stage.run(.5)
        whole = stage.play(8, 60)
        stage.take("keep", 0, 0)
        stage.run(.5)

        def told():
            return {take["id"]: take["on"] for take in stage.takes}

        self.assertEqual(told(), {part: False, whole: True})
        stage.take("delete", whole)
        stage.run(.5)
        self.assertEqual((stage.heard(), told()[part]), ({}, False))
        stage.take("undelete", whole)
        stage.run(.5)
        stage.take("open", part)
        stage.until("playing").until("review", 60).run(.3)
        self.assertTrue(told()[part])
        self.assertIn([72], [heard[2] for heard in stage.heard()[stage.keys.name]])

    def test_a_take_under_a_longer_one_makes_room_when_its_time_has_come(self):
        stage = self.stage()
        with patch.object(time, "time", lambda: 1.7e9 + stage.live.now):
            self.kept(stage, 1, 72, start=8.0)
            whole = self.kept(stage, 8, 60)
            numbers = [stage.play(1, pitch, redo=pitch > 80, start=32.0) for pitch in range(80, 85)]
            stage.run(1)
        self.assertEqual({take["id"]: take["on"] for take in stage.takes},
                         {whole: True, **dict.fromkeys(numbers, False), numbers[-1]: True})

    def test_the_take_that_was_replaced_first_goes_first_whatever_was_opened_since(self):
        stage = self.stage()
        with patch.object(time, "time", lambda: 1.7e9 + stage.live.now):
            one = [stage.play(1, pitch, redo=pitch > 60) for pitch in (60, 61, 62)]
            stage.take("keep", 0, 0)
            stage.run(1)
            two = [stage.play(1, pitch, redo=pitch > 70, start=32.0) for pitch in (70, 71)]
            stage.take("open", one[1])  # So the third one of this place is replaced, and the first one is still the oldest.
            stage.until("playing").until("review").run(1)
            two += [stage.play(1, pitch, redo=pitch > 80, start=64.0) for pitch in (80, 81, 82)]
            stage.run(1)
        self.assertEqual({take["id"] for take in stage.takes}, {*one[1:], *two})

    def test_a_shorter_take_with_the_same_notes_keeps_its_copy(self):
        stage = self.stage()
        numbers = [stage.play(seconds, pitch, redo=seconds < 4) for seconds, pitch in ((4, 60), (2, 60), (1, 72))]
        stage.run(1)
        for number, end in ((numbers[1], 4), (numbers[0], 8)):
            stage.take("open", number)
            stage.until("playing").until("review", 60).run(1)
            self.assertEqual(stage.heard(), {"Keys": [(0, end, [60])]})
        self.assertTidy(stage)

    def test_much_practice_on_one_song_keeps_the_takes_of_another(self):
        stage = self.stage()
        rows = [dict(id=n, group=n, at=1, song="b" if n > 1 else "a", name="", start=0.0, end=4.0, plan=[-1, -1, 2], clips=[])
                for n in range(1, 102)]
        stage.song.data["stagerig_book"] = json.dumps(rows)
        stage.live.ask("/stagerig/takes")
        stage.run(1)
        self.assertEqual({take["id"] for take in stage.takes}, {1, *range(42, 102)})

    def test_the_same_trouble_is_told_again(self):
        stage = self.stage()
        first = stage.play(4)
        stage.play(3, 72, redo=True)
        stage.take("keep", 0, 0)
        stage.run(.5)
        stage.song.tracks[:] = [t for t in stage.song.tracks if t.name != "Third Hand kept"]
        for _ in range(2):
            stage.states.clear()
            stage.take("open", first)
            stage.run(1)
            told = [state[5] for state in stage.states]
            self.assertIn("in the take lanes of the track Keys", told[-1])
        self.assertEqual(told[0], "")  # The old sentence goes first, so the PC hears that it is said again.

    def test_names_and_the_list_stay_with_the_set(self):
        stage = self.stage()
        first = stage.play(4)
        stage.take("rename", first, "  Good\n one ")
        stage.run(.2)
        self.assertEqual(stage.takes[0]["name"], "Good one")
        stage.takes = []
        stage.live.ask("/stagerig/takes")
        stage.run(.1)
        self.assertEqual([(t["id"], t["name"]) for t in stage.takes], [(first, "Good one")])

    def test_what_is_no_take_in_the_list_of_the_set_is_passed_over(self):
        stage = self.stage()
        stage.play(2)
        stage.song.data["stagerig_book"] = json.dumps([7, None, {"id": 5}, "take"] + json.loads(stage.song.data["stagerig_book"]))
        stage.play(1, 72, redo=True)
        stage.run(1)
        self.assertEqual([take["name"] for take in stage.takes], ["Take 2", "Take 1"])
        self.assertTidy(stage)

    def test_a_long_list_arrives_whole_in_small_packets(self):
        stage = self.stage()
        stage.song.data["stagerig_book"] = json.dumps(
            [dict(id=n, group=n, at=1, song="", name="é" * 60, start=0.0, end=4.0, plan=[-1, -1, 2], clips=[])
             for n in range(1, 101)])
        with patch.object(stage, "receive", side_effect=stage.receive) as got:
            stage.live.receive = got
            stage.live.ask("/stagerig/takes")
            stage.run(.2)
        self.assertEqual([t["id"] for t in stage.takes], list(range(100, 40, -1)))
        self.assertLess(max(len(call.args[1][1].encode()) for call in got.call_args_list
                            if call.args[0] == "/stagerig/takes"), 8000)

    def test_an_empty_redo_says_so_when_live_had_no_room_for_a_copy(self):
        stage = self.stage(most_tracks=1)
        stage.play(6)
        stage.take("redo", 0)
        stage.live.played = []
        stage.until("recording").run(1)
        stage.take("stop")
        stage.run(3)
        self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("idle", "Nothing was recorded."))
        self.assertTidy(stage)

    def test_without_room_for_a_copy_the_lane_of_live_has_to_do(self):
        stage = self.stage(most_tracks=1)
        first = stage.play(6)
        stage.play(3, 72, redo=True)
        self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72])]})
        stage.take("open", first)
        stage.run(1)
        self.assertIn("in the take lanes of the track Keys", str(stage.answers[stage.number]))
        self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72])]})
        self.assertTidy(stage)

    def test_an_empty_redo_over_a_take_that_only_a_lane_of_live_has_does_not_say_that_it_is_back(self):
        stage = self.stage(most_tracks=1)
        stage.take("delete", self.kept(stage, 2, start=8.0))  # It lies behind the other one, and nobody would miss it.
        stage.run(.5)
        stage.play(3)
        stage.live.played = []
        stage.take("redo", 0)
        stage.until("recording").run(1)
        stage.take("stop")
        stage.run(2)
        self.assertEqual(stage.states[-1][1::4], ["idle", "Nothing was recorded."])
        self.assertTidy(stage)

    def test_the_copies_of_the_last_takes_stay_and_older_ones_go(self):
        """Two keyboards, and one redo after the other."""
        stage = self.stage()
        synth = stage.live.track("Synth", armed=True)
        stage.live.clip(stage.keys, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
        numbers, heard = [], []
        for pitch in range(60, 68):
            numbers.append(stage.play(2 + pitch % 3, pitch, redo=pitch > 60))
            stage.run(1)
            heard.append(stage.heard())
        kept = [t for t in stage.song.tracks if t.name == "Third Hand kept"]
        self.assertEqual(len(kept), 5)  # Four takes, whose notes are the same on both, and what the player had there.
        self.assertIn("mine", [c.name for c in stage.kept()])
        self.assertEqual([take["id"] for take in stage.takes], numbers[:-6:-1])
        for place in (-5, -2, -1):  # Each of them can be opened, also twice and in any order.
            stage.take("open", numbers[place])
            stage.until("playing").until("review", 60).run(1)
            self.assertEqual(stage.heard(), heard[place])
        self.assertEqual({t.name for t in stage.song.tracks if t.can_be_armed and t.arm}, {"Keys", synth.name})
        stage.take("open", numbers[0])
        stage.run(.1)
        self.assertIn("in the take lanes of the track Keys", str(stage.answers[stage.number]))
        self.assertTidy(stage)

    def test_a_take_that_was_edited_by_hand_comes_back_the_way_it_was_left(self):
        stage = self.stage()
        numbers = [stage.play(2)]
        for pitch in range(70, 76):
            (clip,) = stage.keys.arrangement_clips
            clip.notes = [(1.0, .5, pitch - 30)]
            stage.keys.name = "Piano %d" % pitch
            numbers.append(stage.play(2, pitch, redo=True))
        stage.run(1)
        self.assertEqual([t["id"] for t in stage.takes], numbers[:1:-1])
        self.assertEqual(sorted(n[2] for c in stage.kept() for n in c.notes), [42, 43, 44, 45])  # It doesn't pile up.
        stage.take("open", numbers[3])
        stage.until("playing").until("review").run(1)
        self.assertEqual(stage.heard(), {"Piano 75": [(0, 4, [43])]})
        stage.keys.arrangement_clips[0].notes = [(1.0, .5, 61)]
        stage.take("delete", numbers[3])
        stage.run(1)
        self.assertEqual(stage.heard(), {})
        stage.play(3, 80)
        stage.take("keep", 0, 0)
        stage.run(1)
        stage.take("undelete", numbers[3])
        stage.run(1)
        stage.take("open", numbers[3])
        stage.until("playing").until("review").run(1)
        self.assertEqual(stage.heard(), {"Piano 75": [(0, 4, [61])]})
        self.assertEqual([t["on"] for t in stage.takes if not t["gone"]].count(True), 1)
        self.assertTidy(stage)

    def test_two_keyboards_that_play_the_same_share_a_copy_until_both_have_no_use_for_it(self):
        stage = self.stage()
        pad = stage.live.track("Pad", armed=True)
        mine = notes(50)[:16]
        stage.live.clip(stage.keys, 0.0, 16.0, notes=mine), stage.live.clip(pad, 0.0, 16.0, notes=mine)
        stage.record(0.0, bars=2)
        stage.until("countIn").run(1)
        self.assertEqual(len(stage.kept()), 1)
        stage.live.song.tracks[1].arrangement_clips = []  # The player deletes one of them during the count-in.
        stage.take("stop")
        stage.run(3)
        self.assertEqual(len(stage.kept()), 1)
        self.assertTidy(stage)

    def test_a_deleted_take_can_come_back_until_newer_ones_need_the_room(self):
        stage = self.stage()
        first = self.kept(stage, 3)
        stage.take("delete", first)
        stage.run(1)
        for pitch in (70, 71, 72):
            stage.play(3, pitch, redo=pitch > 70)
        stage.take("undelete", first)
        stage.run(1)
        stage.take("open", first)
        stage.until("playing").until("review", 60).run(1)
        self.assertEqual(stage.heard(), {"Keys": [(0, 6, [60])]})

    def test_a_deleted_take_counts_as_one_of_the_last_that_can_come_back(self):
        stage = self.stage()
        numbers = [stage.play(2, pitch, redo=pitch > 60) for pitch in range(60, 65)]
        stage.run(1)
        self.assertEqual(sorted(c.notes[0][2] for c in stage.kept()), [60, 61, 62, 63])
        stage.take("delete", numbers[-1])
        stage.run(1)
        self.assertEqual(sorted(c.notes[0][2] for c in stage.kept()), [61, 62, 63])

    def test_in_a_full_set_the_oldest_take_makes_room_and_the_players_clips_never_do(self):
        stage = self.stage(most_tracks=3)
        stage.live.clip(stage.keys, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
        numbers = [stage.play(2, 60)]
        for pitch in (61, 62, 63):
            numbers.append(stage.play(2, pitch, redo=True))
            stage.run(1)
        self.assertEqual(sorted(c.name for c in stage.kept()), ["Keys", "mine"])
        self.assertEqual([take["id"] for take in stage.takes], numbers[:1:-1])
        stage.take("open", numbers[2])  # Its copy is the one that has to stay, so the other one can't be saved.
        stage.run(1)
        self.assertIn("Delete a track you don't need", stage.states[-1][5])
        self.assertEqual({p for c in stage.heard()["Keys"] for p in c[2]}, {63, 50})
        self.assertTidy(stage)

    def test_a_copy_on_a_track_of_the_other_kind_makes_room_too(self):
        """A clip with sound can't go to a track for notes. So the emptied track has to go before Live gives us another one."""
        stage = self.stage(most_tracks=3)
        voice = stage.live.track("Voice", audio=True)
        stage.live.clip(voice, 32.0, 40.0, "mine", file="mine.wav")
        first = stage.play(2)
        stage.play(2, 72, redo=True)
        self.assertEqual([copy.notes[0][2] for copy in stage.kept()], [60])
        stage.keys.arm, voice.arm = False, True
        stage.play(2, start=32.0)
        stage.run(1)
        self.assertEqual([copy.file for copy in stage.kept()], ["mine.wav"])
        self.assertNotIn(first, [take["id"] for take in stage.takes])
        self.assertTidy(stage)

    def test_a_muted_track_on_which_the_player_has_put_something_stays(self):
        stage = self.stage()
        stage.live.clip(stage.keys, 0.0, 16.0, "mine")
        stage.live.played = []
        stage.record(0.0)
        stage.until("recording").run(1)
        kept = stage.song.tracks[-1]
        kept.devices = [Device(stage.live, "Reverb")]
        stage.take("stop")
        stage.until("idle").run(1)
        self.assertEqual((stage.song.tracks, kept.arrangement_clips), ([stage.keys, kept], []))

    def test_a_track_that_is_deleted_right_after_an_empty_recording_costs_only_what_was_on_it(self):
        """The copy of what was on it may still be there, or not any more. The other track has its part, so nobody wants it."""
        for at in range(6):
            stage = self.stage()
            pad = stage.live.track("Pad", armed=True)
            for track, pitch in ((stage.keys, 50), (pad, 52)):
                stage.live.clip(track, 0.0, 16.0, "mine", notes=[(1.0, 1.0, pitch)])
            stage.live.played = []
            stage.record(0.0)
            stage.until("recording").run(2)
            stage.take("stop")
            stage.until("idle").run(at / 100)
            stage.song.delete_track(0)
            stage.run(1)
            left = [n[2] for copy in stage.kept() for n in copy.notes]
            self.assertIn(left, ([50], []))
            self.assertEqual(len(stage.song.tracks), 1 + len(left))
            self.assertEqual(stage.heard(), {"Pad": [(0, 16, [52])]})
            self.assertFalse(stage.live.errors)

    def test_a_deleted_take_does_not_make_room_for_the_recording_that_covers_it(self):
        """The set is full, and the copy of it was made a moment ago for this very recording."""
        stage = self.stage(most_tracks=3)
        synth = stage.live.track("Synth")
        stage.live.clip(synth, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
        first = stage.play(2)
        stage.take("delete", first)
        stage.run(1)
        synth.arm = True
        stage.record(0.0)
        stage.run(1)
        self.assertIn("Delete a track you don't need", stage.states[-1][5])
        stage.take("undelete", first)
        stage.run(1)
        self.assertEqual(stage.heard(), {"Keys": [(0, 4, [60])], "Synth": [(0, 16, [50])]})
        self.assertTidy(stage)

    def test_the_takes_of_other_songs_stay(self):
        stage = self.stage()
        self.kept(stage, 3)
        book = json.loads(stage.song.data["stagerig_book"])
        book[0]["song"] = "StageRig-0123456789ab.wav"  # The player went on to another song, which also begins at bar 1.
        stage.song.data["stagerig_book"] = json.dumps(book)
        stage.keys.arrangement_clips[0].muted = True
        for pitch in range(70, 77):
            stage.play(3, pitch, redo=pitch > 70)
            stage.run(1)
        self.assertIn({60}, [{n[2] for n in c.notes} for c in stage.kept()])
        self.assertEqual(len(stage.kept()), 5)

    def test_a_filmed_take_stays_in_the_list_for_its_video(self):
        stage = self.stage()
        stage.live.played = notes(60)
        film = stage.record(0.0, end=4.0, quiet=0.0, film=(1,))
        stage.until("review", 60).run(1)
        for pitch in range(70, 77):
            last = stage.play(2, pitch, redo=True)
            stage.run(1)
        self.assertEqual([take["id"] for take in stage.takes][-1], film)
        stage.take("open", film)
        stage.run(1)
        self.assertIn("take lanes", str(stage.answers[stage.number]))
        self.assertEqual(stage.states[-1][:2], [last, "review"])

    def test_a_take_of_another_song_is_refused(self):
        stage = self.stage()
        first = stage.play(4)
        book = json.loads(stage.song.data["stagerig_book"])
        book[0]["song"] = "StageRig-0123456789ab.wav"
        stage.song.data["stagerig_book"] = json.dumps(book)
        stage.take("keep", 0, 0)
        stage.run(.5)
        stage.take("open", first)
        stage.run(.2)
        self.assertEqual(stage.answers[stage.number], "Play the song of this take first.")

    def kept(self, stage, *args, **more):
        number = stage.play(*args, **more)
        stage.take("keep", 0, 0)
        stage.run(.5)
        return number

    def test_an_empty_recording_in_a_trimmed_clip_leaves_no_hole(self):
        stage = self.stage()
        stage.live.clip(stage.keys, 0.0, 64.0, "mine", notes=[(i + .5, .5, 50) for i in range(64)])
        self.kept(stage, 2, 72, start=0.0)
        before = stage.heard()
        stage.live.played = []
        stage.record(32.0)
        stage.until("recording").run(3)
        stage.take("stop")
        stage.until("idle").run(.5)
        self.assertEqual(stage.heard(), before)

    def test_a_step_clip_is_copied_every_time(self):
        """Nobody can tell whether its steps were changed since."""
        stage = self.stage()
        for pitch in (60, 72):  # The second time the player has taken the recording back in Live and changed the steps.
            stage.keys.arrangement_clips = []
            stage.live.clip(stage.keys, 0.0, 4.0, "mine").midi_clip_type = 1
            self.kept(stage, 3, pitch)
        self.assertEqual(sum(clip.midi_clip_type for clip in stage.kept()), 2)

    def test_an_empty_recording_over_a_silent_rest_leaves_what_the_player_put_beside_it(self):
        """The copy of the whole take is longer than this rest."""
        for mine, start, limit in (((4.0, 8.0), 0.0, 4.0), ((0.0, 4.0), 4.0, -1.0)):
            with self.subTest(mine=mine):
                stage = self.stage()
                first = stage.play(4)
                stage.play(2, 72, redo=True)
                stage.take("open", first)  # So the copy stays, although the take lies on its track again.
                stage.until("playing").until("review", 60).run(1)
                stage.take("delete", first)
                stage.run(1)
                stage.keys.cut(*mine)
                stage.live.clip(stage.keys, *mine, "mine", notes=[(1.0, 1.0, 50)])
                stage.live.played = []
                stage.record(start, limit=limit)
                stage.until("recording").run(1)
                stage.take("stop")
                stage.until("idle").run(1)
                self.assertEqual(stage.heard(), {"Keys": [(*mine, [50])]})

    def test_a_clip_that_was_trimmed_by_hand_comes_back_the_way_it_is_now(self):
        """A copy of the whole clip is still there. Only for a silent rest that one is enough."""
        for start, end, muted, copies in ((0, 12, False, 3), (4, 16, False, 3), (0, 20, False, 3), (0, 20, True, 3),
                                          (0, 12, True, 2), (4, 16, True, 2)):
            with self.subTest(start=start, end=end, muted=muted):
                stage = self.stage()
                first = stage.play(8)
                stage.play(4, 72, redo=True)
                stage.take("open", first)
                stage.until("playing").until("review", 60).run(1)
                self.assertEqual(len(stage.kept()), 2)
                (clip,) = stage.keys.arrangement_clips
                clip.notes = [note for note in clip.notes if start <= note[0] < end]
                clip.start_time, clip.end_time, clip.muted = float(start), float(end), muted
                before = stage.heard()
                stage.live.played = []
                stage.take("redo", 0)
                stage.until("recording")
                self.assertEqual(len(stage.kept()), copies)
                stage.run(2)
                stage.take("stop")
                stage.until("review").run(1)
                self.assertEqual(stage.heard(), before)
                if copies == 3:
                    self.assertEqual([(c.start_time, c.end_time, c.muted) for c in stage.keys.arrangement_clips],
                                     [(start, end, muted)])
                self.assertEqual(len(stage.kept()), 2)
                self.assertTidy(stage)

    def test_only_what_lies_in_the_way_of_a_recording_is_copied(self):
        for limit, copied in ((16.0, ["in it", "over its end"]), (-1.0, ["in it", "over its end", "behind"])):
            stage = self.stage()
            for start, end, name in ((0.0, 8.0, "before"), (8.0, 12.0, "in it"), (12.0, 20.0, "over its end"),
                                     (20.0, 24.0, "behind")):
                stage.live.clip(stage.keys, start, end, name)
            stage.record(8.0, end=16.0, limit=limit)
            stage.until("recording")
            self.assertEqual([clip.name for clip in stage.kept()], copied)

    def test_a_clip_comes_back_on_or_off_as_it_was_whatever_its_copy_is_like(self):
        for before, now in ((False, True), (True, False)):
            with self.subTest(before=before, now=now):
                stage = self.stage()
                pad = stage.live.track("Pad", armed=True)
                twin = stage.live.clip(pad, 0.0, 8.0, "mine", notes=[(1.0, 1.0, 50)])  # Both share the copy that is made first.
                clip = stage.live.clip(stage.keys, 0.0, 8.0, "mine", notes=[(1.0, 1.0, 50)])
                clip.muted, twin.muted, stage.live.played = before, now, []
                stage.record(0.0)
                stage.until("recording").run(2)
                stage.take("stop")
                stage.until("idle").run(1)
                self.assertEqual([[c.muted for c in track.arrangement_clips] for track in (stage.keys, pad)], [[before], [now]])
                self.assertTidy(stage)

    def test_an_empty_redo_of_a_part_brings_back_the_longer_take_around_it(self):
        stage = self.stage()
        self.kept(stage, 16)
        stage.play(1, 72, start=8.0)
        before = stage.heard()
        stage.play(4, 0, redo=True)
        self.assertEqual(stage.heard(), before)
        self.assertIn("is back", stage.states[-1][-1])

    def test_a_take_with_a_part_recorded_over_it_is_still_silenced_and_deleted_whole(self):
        stage = self.stage()
        self.kept(stage, 8)
        self.kept(stage, 1, 72, start=4.0)
        self.kept(stage, 1, 84, start=0.0)
        self.assertEqual({p for c in stage.heard()["Keys"] for p in c[2]}, {72, 84})
        stage = self.stage()
        first = self.kept(stage, 8)
        self.kept(stage, 1, 72, start=8.0)
        before = stage.heard()
        stage.take("delete", first)
        stage.run(.5)
        self.assertEqual({p for c in stage.heard()["Keys"] for p in c[2]}, {72})
        stage.take("undelete", first)
        stage.run(.5)
        self.assertEqual(stage.heard(), before)

    def test_undo_of_a_deleted_take_stays_silent_when_an_older_one_was_opened_meanwhile(self):
        for other in (False, True):
            stage = self.stage()
            synth = stage.live.track("Synth")
            first = stage.play(4)
            if other:
                stage.keys.arm, synth.arm = False, True
            second = stage.play(3, 72, redo=True)
            stage.take("delete", second)
            stage.run(.5)
            stage.take("open", first)
            stage.until("playing").until("review", 60)
            stage.run(.1)
            stage.take("undelete", second)
            stage.run(.5)
            self.assertEqual({p for clips in stage.heard().values() for c in clips for p in c[2]}, {60})
            self.assertEqual([t["id"] for t in stage.takes if t["on"]], [first])

    def test_a_copy_of_a_recorded_track_does_not_confuse_the_takes(self):
        stage = self.stage()
        self.kept(stage, 8)
        copy = stage.live.track("Keys")
        copy.data, copy.mute = dict(stage.keys.data), True
        for clip in stage.keys.arrangement_clips:
            copy.arrangement_clips.append(clip.copy(copy, clip.start_time, clip.end_time))
        stage.play(3, 72)
        self.assertEqual({p for c in stage.heard()["Keys"] for p in c[2]}, {72})
        self.assertEqual([t["name"] for t in stage.takes if t["on"]], ["Take 2"])

    def test_a_take_that_only_the_copy_of_its_track_still_has_is_found_there(self):
        stage = self.stage()
        number = self.kept(stage, 4)
        copy, (clip,) = stage.live.track("Keys"), stage.keys.arrangement_clips
        copy.data, copy.arrangement_clips = dict(stage.keys.data), [clip.copy(copy, clip.start_time, clip.end_time)]
        stage.keys.delete_clip(clip)
        stage.take("delete", number)
        stage.run(.5)
        self.assertEqual([clip.muted for clip in copy.arrangement_clips], [True])

    @patch("stagerig_take.log")
    def test_any_single_failure_during_a_redo_loses_no_music_and_no_silence(self, _log):
        """Two keyboards, of which only one is armed for the redo, and a clip that the player had there before."""
        def story(stage):
            synth = stage.live.track("Synth", armed=True)
            stage.live.clip(stage.keys, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
            stage.play(2, 60)
            stage.run(1)
            synth.arm, stage.live.played = False, notes(72)
            start = stage.live.touches
            stage.take("redo", 0)
            return start, stage.heard()

        def finish(stage):
            stage.run(2)
            stage.take("stop")
            stage.run(6)

        whole = self.stage()
        start, before = story(whole)
        finish(whole)
        self.assertEqual({p for c in whole.heard()["Keys"] for p in c[2]}, {50, 72})
        steps = list(range(start + 1, start + 250, 3)) + list(range(start + 250, whole.live.touches, 41))
        for late in (False, True):
            for at in steps:
                with self.subTest(at=at - start, late=late):
                    stage = self.stage()
                    story(stage)
                    stage.live.break_at, stage.live.break_late = at, late
                    finish(stage)
                    saved = {n[2] for t in stage.song.tracks for c in t.arrangement_clips for n in c.notes}
                    self.assertLessEqual({50, 60}, saved)
                    if 72 in saved:
                        heard = {p for clips in stage.heard().values() for c in clips for p in c[2]}
                        self.assertNotEqual(heard & {60, 72}, {60, 72}, stage.live.broke)
                    else:  # It ended before the first note.
                        self.assertEqual(stage.heard(), before, stage.live.broke)
                    self.assertIn(stage.states[-1][1], ("idle", "review"))
                    self.assertFalse(stage.song.running or stage.song.record_mode)
                    self.assertEqual([t.arm for t in stage.song.tracks[:2]], [True, False])

    @patch("stagerig_take.log")
    def test_any_single_failure_while_a_take_comes_back_loses_no_music(self, _log):
        def story(stage):
            first = stage.play(2, 60)
            stage.play(1, 72, redo=True)
            start = stage.live.touches
            stage.take("open", first)
            return start

        whole = self.stage()
        start = story(whole)
        whole.until("playing").until("review", 60)
        end = whole.live.touches
        for late in (False, True):
            for at in range(start + 1, end, 7):
                with self.subTest(at=at, late=late):
                    stage = self.stage()
                    story(stage)
                    stage.live.break_at, stage.live.break_late = at, late
                    stage.run(9)
                    saved = {n[2] for t in stage.song.tracks for c in t.arrangement_clips for n in c.notes}
                    self.assertLessEqual({60, 72}, saved)
                    pitches = [p for clips in stage.heard().values() for c in clips for p in c[2]]
                    self.assertLessEqual(len(set(pitches)), 1, stage.live.broke)
                    self.assertIn(stage.states[-1][1], ("idle", "review"))
                    self.assertFalse(stage.song.running or stage.song.record_mode)


if __name__ == "__main__":
    unittest.main()
