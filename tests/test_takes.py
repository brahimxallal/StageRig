"""Which take is heard, and how an older one comes back: stagerig_take.py and stagerig_takes.py in the fake Live."""

import json
import unittest
import unittest.mock

from test_bridge import Stage, StageCase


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
        return {t.name: [(round(c.start_time), round(c.end_time), c.file or sorted({n[2] for n in c.notes}))
                         for c in t.arrangement_clips if not c.muted and (c.file or c.notes)]
                for t in self.song.tracks if not t.mute and any(not c.muted for c in t.arrangement_clips)}

    def kept(self):
        return [c for t in self.song.tracks if t.name == "Third Hand kept" for c in t.arrangement_clips]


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
            self.assertIn("only in the take lanes", told[-1])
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

    def test_a_long_list_arrives_whole_in_small_packets(self):
        stage = self.stage()
        stage.song.data["stagerig_book"] = json.dumps(
            [dict(id=n, group=n, at=1, song="", name="é" * 60, start=0.0, end=4.0, plan=[-1, -1, 2], clips=[])
             for n in range(1, 101)])
        with unittest.mock.patch.object(stage, "receive", side_effect=stage.receive) as got:
            stage.live.receive = got
            stage.live.ask("/stagerig/takes")
            stage.run(.2)
        self.assertEqual([t["id"] for t in stage.takes], list(range(100, 40, -1)))
        self.assertLess(max(len(call.args[1][1].encode()) for call in got.call_args_list
                            if call.args[0] == "/stagerig/takes"), 8000)

    def test_without_room_for_a_copy_the_lane_of_live_has_to_do(self):
        stage = self.stage(most_tracks=1)
        first = stage.play(6)
        stage.play(3, 72, redo=True)
        self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72])]})
        stage.take("open", first)
        stage.run(1)
        self.assertIn("only in the take lanes of the track Keys", stage.states[-1][5])
        self.assertEqual(stage.heard(), {"Keys": [(0, 6, [72])]})
        self.assertTidy(stage)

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

    def test_any_single_failure_while_a_take_comes_back_loses_no_music(self):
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
