"""Takes in Live's Session: stagerig_take.py and stagerig_takes.py in the fake Live, while the player looks at the slots."""

import unittest
from unittest.mock import patch

import cover
from test_bridge import StageCase
from test_recapture import FilmStage
from test_takes import TakeStage, notes
from tests.fake_live import LIVE_11, Device, Loop, Slot

OLDER = tuple(name for name in LIVE_11 if name != "Song.start_time")  # Live 11.2 to 12.0


def grid(stage, name="Keys"):
    """What lies in the slots of a track: {row: pitches or file}, and an empty list for a clip that is off."""
    track = next(t for t in stage.song.tracks if t.name == name)
    return {row: [] if slot.clip.muted else slot.clip.file or sorted({n[2] for n in slot.clip.notes})
            for row, slot in enumerate(track.clip_slots) if slot.clip}


def kept(stage):
    return [slot.clip for t in stage.song.tracks if t.name == "Third Hand kept" for slot in t.clip_slots if slot.clip]


def saved(stage):
    """Every pitch that Live still has somewhere."""
    return {n[2] for t in stage.song.tracks for c in t.arrangement_clips + [s.clip for s in t.clip_slots if s.clip]
            for n in c.notes}


class SlotStage(TakeStage):
    def __init__(self, test, **options):
        super().__init__(test, **options)
        self.live.app.view.focused_document_view = "Session"
        self.keys.clip_slots = [Slot(self.live, self.keys) for _ in self.song.scenes]

    def put(self, track, row, pitch=50, beats=4.0):
        """A clip that the player has in a slot."""
        track.clip_slots[row].fill(Loop(self.live, track, beats, "mine", notes=[(0.0, 1.0, pitch)]))
        return track.clip_slots[row].clip

    def backing(self):
        """A song on a track of its own in the Arrangement, as far as a take needs it."""
        track = self.live.track("Song", audio=True)
        clip = self.live.clip(track, 0.0, 64.0, "song", file="song.wav")
        self.part.owns = lambda t: t.name == "Song"
        self.part.song_file = lambda: "song.wav"
        return track, clip


class SlotCase(StageCase):
    def stage(self, **options):
        return SlotStage(self, **options)

    def assertTidy(self, stage):
        super().assertTidy(stage)
        self.assertTrue(all(t.mute for t in stage.song.tracks if t.name == "Third Hand kept"))
        self.assertFalse(stage.song.back_to_arranger or stage.song.session_record)
        self.assertEqual(stage.song.clip_trigger_quantization, 4)


class SlotTests(SlotCase):
    def test_a_take_goes_into_free_slots_of_all_armed_tracks_while_the_song_plays_along(self):
        for options in (dict(), dict(delay=3), dict(count_in=2, plays_while_counting=False), dict(fire_starts=False),
                        dict(record_starts=False, count_in=1), dict(missing=OLDER), dict(missing=OLDER, delay=3)):
            with self.subTest(**options):
                stage = self.stage(**options)
                pad, drums = stage.live.track("Pad", armed=True), stage.live.track("Drums")
                song, clip = stage.backing()
                mine = [stage.put(stage.keys, 0), stage.put(pad, 1), stage.put(drums, 2)]
                stage.song.loop, stage.live.played = True, notes(60)
                number = stage.record(4.0, end=12.0, limit=12.0, quiet=0.0, bars=2)
                stage.until("review", 60).run(.1)
                self.assertEqual(stage.path(), ["idle", "countIn", "recording", "playing", "review"])
                self.assertEqual((stage.view, stage.states[-1][0]), ("session", number))
                self.assertEqual([grid(stage), grid(stage, "Pad"), grid(stage, "Drums")],
                                 [{0: [50], 2: [60]}, {1: [50], 2: [60]}, {2: [50]}])  # Side by side in one scene.
                new = [track.clip_slots[2].clip for track in (stage.keys, pad)]
                for recorded in new:
                    self.assertAlmostEqual(recorded.beats, 8, delta=.3)
                    self.assertAlmostEqual(recorded.notes[0][0], .25, delta=.1)
                self.assertEqual([c for c in stage.live.heard if c in mine], [])
                self.assertLessEqual({id(clip), *map(id, new)}, {id(c) for c in stage.live.heard})
                self.assertFalse(stage.keys.arrangement_clips + pad.arrangement_clips)
                self.assertEqual(stage.live.starts, [(4.0, False)] * 2)  # Never with Live's own Record button.
                self.assertTrue(stage.song.loop)
                self.assertEqual([(t["view"], t["on"], t["start"]) for t in stage.takes], [("session", True, 4.0)])
                self.assertTidy(stage)

    def test_the_view_of_live_decides_and_a_redo_stays_where_its_take_is(self):
        stage = self.stage()
        view = stage.live.app.view
        stage.play(2)
        view.focused_document_view = "Arranger"
        stage.play(2, 72, redo=True)
        self.assertEqual((grid(stage), stage.keys.arrangement_clips, stage.view), ({0: [72]}, [], "session"))
        stage.take("keep", 0, 0)
        stage.run(1)
        stage.play(2, 84)
        self.assertEqual((grid(stage), stage.heard(), stage.view), ({0: [72]}, {"Keys": [(0, 4, [84])]}, "arrangement"))
        view.focused_document_view = "Session"
        stage.play(2, 90, redo=True)
        self.assertEqual((grid(stage), stage.heard()), ({0: [72]}, {"Keys": [(0, 4, [90])]}))
        self.assertTidy(stage)

    def test_the_app_offers_the_session_only_where_live_has_a_place_to_start_a_slot(self):
        for missing, can in (((), {"stems", "session"}), (OLDER, {"stems", "session"}), (LIVE_11, {"stems"})):
            with self.subTest(missing=missing):
                self.assertEqual(set(self.stage(missing=missing).part.can()), can)

    def test_a_live_that_does_not_tell_its_view_or_cannot_place_a_slot_records_into_the_arrangement(self):
        for missing in ((), LIVE_11):
            with self.subTest(missing=missing):
                stage = self.stage(missing=missing)
                if not missing:
                    stage.live.module.Application = None
                stage.play(2)
                self.assertEqual((grid(stage), stage.heard()), ({}, {"Keys": [(0, 4, [60])]}))
                self.assertEqual(stage.view, "arrangement")
                self.assertTidy(stage)

    def test_a_take_in_the_session_leaves_one_in_the_arrangement_alone(self):
        stage = self.stage()
        view = stage.live.app.view
        view.focused_document_view = "Arranger"
        mine = stage.live.clip(stage.keys, 8.0, 12.0, notes=[(0.0, 1.0, 50)])
        stage.play(2, 84)
        stage.take("keep", 0, 0)
        stage.run(1)
        view.focused_document_view = "Session"
        for start in (0.0, 8.0):
            stage.play(1, 72, start=start)
            stage.take("keep", 0, 0)
            stage.run(1)
        self.assertEqual((grid(stage), stage.heard()), ({0: [72], 1: [72]}, {"Keys": [(0, 4, [84]), (8, 12, [50])]}))
        self.assertEqual([t["on"] for t in stage.takes], [True] * 3)
        stage.live.ask("/stagerig/clips")
        stage.run(1)
        flags = {row[1]: row[4] for row in stage.clips[-1]["clips"] if row[0] == 0}
        self.assertEqual(flags, {0.0: 1, mine.start_time: 0})  # Only the take is marked as one.
        self.assertTidy(stage)

    def test_a_take_begins_at_once_wherever_it_starts(self):
        stage = self.stage()
        stage.play(3, start=5.0)
        (clip,) = [slot.clip for slot in stage.keys.clip_slots if slot.clip]
        self.assertAlmostEqual(clip.beats, 6, delta=.2)  # Live's launch quantization of one bar would have made it wait.
        self.assertAlmostEqual(clip.notes[0][0], .25, delta=.05)
        self.assertTidy(stage)

    def test_the_first_free_scene_from_the_selected_one_on_is_taken_and_a_full_set_gets_one_more(self):
        stage = self.stage(most_scenes=9)
        for row in (3, 4, 6, 7):
            stage.put(stage.keys, row)
        stage.song.view.selected_scene = stage.song.scenes[3]
        for row in (5, 8):
            stage.play(1)
            self.assertEqual(max(n for n, p in grid(stage).items() if p == [60]), row)
            stage.take("keep", 0, 0)
            stage.run(1)
        self.assertEqual(len(stage.song.scenes), 9)
        stage.record()
        stage.run(1)
        self.assertEqual(stage.states[-1][1], "idle")
        self.assertIn("no room for another scene", stage.states[-1][5])
        self.assertTidy(stage)

    def test_a_redo_records_into_the_same_slots_and_touches_nothing_else(self):
        stage = self.stage()
        pad = stage.live.track("Pad", armed=True)
        for track in (stage.keys, pad):
            stage.put(track, 0), stage.put(track, 2)
        stage.play(3)
        self.assertEqual(grid(stage), {0: [50], 1: [60], 2: [50]})
        for pitch in (72, 74):
            stage.play(2, pitch, redo=True)
            for name in ("Keys", "Pad"):
                self.assertEqual(grid(stage, name), {0: [50], 1: [pitch], 2: [50]})
        stage.run(1)
        self.assertEqual([t["on"] for t in stage.takes], [True, False, False])
        self.assertEqual(sorted(c.notes[0][2] for c in kept(stage)), [60, 72])  # Both keyboards played the same.
        self.assertEqual([len(t.arrangement_clips) for t in stage.song.tracks], [0] * len(stage.song.tracks))
        self.assertTidy(stage)

    def test_a_redo_goes_into_the_slot_of_a_take_that_the_player_has_deleted_himself(self):
        stage = self.stage()
        stage.play(2)
        stage.keys.clip_slots[0].delete_clip()
        stage.song.view.selected_scene = stage.song.scenes[4]
        stage.play(2, 72, redo=True)
        self.assertEqual(grid(stage), {0: [72]})
        stage.keys.clip_slots[0].delete_clip()
        stage.put(stage.keys, 0)  # Now something else is in its place.
        stage.play(2, 84, redo=True)
        self.assertEqual(grid(stage), {0: [50], 4: [84]})
        self.assertTidy(stage)

    def test_a_take_that_was_moved_into_another_slot_is_found_there(self):
        stage = self.stage()
        number = stage.play(2)
        first, second = stage.keys.clip_slots[:2]
        first.duplicate_clip_to(second)
        first.delete_clip()
        stage.play(2, 72, redo=True)
        self.assertEqual(grid(stage), {1: [72]})
        stage.take("open", number)
        stage.until("playing").until("review").run(1)
        self.assertEqual((grid(stage), [take["on"] for take in stage.takes]), ({1: [60]}, [False, True]))
        self.assertTidy(stage)

    def test_a_clip_of_the_same_length_in_another_slot_is_never_taken_for_a_take(self):
        stage = self.stage()
        number = stage.play(2)
        take = stage.keys.clip_slots[0].clip
        stage.put(stage.keys, 1, beats=take.beats)
        stage.keys.clip_slots[0].delete_clip()
        stage.play(2, 72, redo=True)
        self.assertEqual(grid(stage), {0: [72], 1: [50]})
        stage.keys.clip_slots[0].delete_clip()
        stage.take("delete", stage.takes[0]["id"])
        stage.take("delete", number)
        stage.run(1)
        self.assertEqual(grid(stage), {1: [50]})
        self.assertTidy(stage)

    def test_a_redo_of_a_take_goes_on_without_the_track_that_was_deleted(self):
        stage = self.stage()
        stage.live.track("Pad", armed=True)
        stage.play(2)
        stage.song.delete_track(0)
        stage.play(2, 72, redo=True)
        self.assertEqual((grid(stage, "Pad"), [take["name"] for take in stage.takes if take["on"]]), ({0: [72]}, ["Take 2"]))
        self.assertTidy(stage)

    def test_a_clip_comes_back_into_its_own_row(self):
        stage = self.stage()
        pad = stage.live.track("Pad", armed=True)
        first = stage.play(2)
        pad.clip_slots[0].duplicate_clip_to(pad.clip_slots[3])  # The player has moved it.
        pad.clip_slots[0].delete_clip()
        pad.arm = False
        stage.play(2, 72, redo=True)
        self.assertEqual((grid(stage), grid(stage, "Pad")), ({0: [72]}, {}))
        stage.take("open", first)
        stage.until("playing").until("review").run(1)
        self.assertEqual((grid(stage), grid(stage, "Pad")), ({0: [60]}, {3: [60]}))
        self.assertTidy(stage)

    def test_a_recording_in_the_arrangement_leaves_a_take_in_the_session_alone(self):
        stage = self.stage()
        stage.play(2, start=4.0)
        stage.live.app.view.focused_document_view = "Arranger"
        stage.play(2, 72, start=4.0)
        self.assertEqual([(take.get("view"), take["on"]) for take in stage.takes], [(None, True), ("session", True)])
        self.assertEqual((grid(stage), stage.heard()), ({0: [60]}, {"Keys": [(4, 8, [72])]}))
        self.assertTidy(stage)

    def test_of_a_take_in_the_session_only_its_sound_file_is_shown_as_a_take_in_the_arrangement(self):
        stage = self.stage()
        voice = stage.live.track("Voice", audio=True, armed=True)
        stage.play(2, start=4.0)
        clip = stage.keys.clip_slots[0].clip
        stage.live.clip(stage.keys, clip.start_time, clip.start_time + 4.0, clip.name)  # The player's own, called like the track.
        stage.live.clip(voice, 20.0, 24.0, file=voice.clip_slots[0].clip.file)  # He has dragged the recording there.
        stage.live.ask("/stagerig/clips")
        stage.run(1)
        self.assertEqual([row[4] for row in stage.clips[-1]["clips"]], [0, 1])
        self.assertTidy(stage)

    def test_a_track_that_is_armed_for_the_redo_only_records_next_to_the_take(self):
        stage = self.stage()
        pad = stage.live.track("Pad")
        stage.song.view.selected_scene = stage.song.scenes[2]
        stage.play(2)
        stage.song.view.selected_scene, pad.arm = stage.song.scenes[5], True
        stage.play(2, 72, redo=True)
        self.assertEqual((grid(stage), grid(stage, "Pad")), ({2: [72]}, {2: [72]}))
        self.assertTidy(stage)

    def test_a_redo_during_the_playback_frees_the_tracks_of_the_take_before(self):
        for missing in ((), OLDER):
            with self.subTest(missing=missing):
                stage = self.stage(missing=missing)
                pad = stage.live.track("Pad")
                stage.live.played = notes(60)
                stage.record(0.0, end=8.0, quiet=0.0)
                stage.until("playing").run(1)
                self.assertTrue(stage.song.back_to_arranger)
                stage.keys.arm, pad.arm = False, True
                stage.take("redo", 0)
                stage.until("recording").run(1)
                self.assertFalse(getattr(stage.keys, "back_to_arranger", False))
                stage.take("stop")
                stage.until("review").run(.1)
                self.assertEqual((grid(stage), grid(stage, "Pad")), ({}, {0: [60]}))
                self.assertTidy(stage)

    def test_an_empty_or_cancelled_redo_brings_the_take_back_and_leaves_nothing_behind(self):
        for count_in in (0, 1):
            for name in ("empty", "silent bars", "count-in", "refused"):
                with self.subTest(name, count_in=count_in):
                    stage = self.stage(count_in=count_in)
                    stage.play(3)
                    before, tracks = grid(stage), len(stage.song.tracks)
                    stage.live.played = []
                    stage.take("redo", 2)
                    if name == "empty":
                        stage.until("recording").run(1)
                    elif name == "refused":
                        stage.live.run(.5)
                        stage.keys.arm = False
                    else:
                        stage.until("countIn").run(1 if name == "silent bars" else 3.5)
                    if name != "refused":
                        stage.take("stop")
                    stage.run(8)
                    self.assertEqual(stage.states[-1][1], "review")
                    self.assertEqual((grid(stage), len(stage.song.tracks), kept(stage)), (before, tracks, []))
                    self.assertEqual([(t["on"], t["gone"]) for t in stage.takes], [(True, False)])
                    stage.keys.arm = True
                    stage.play(1, 72, redo=True)  # And it can be redone all the same.
                    self.assertEqual(grid(stage), {0: [72]})
                    self.assertTidy(stage)

    def test_an_empty_recording_leaves_no_clip(self):
        stage = self.stage()
        stage.live.played = []
        stage.record()
        stage.until("recording").run(1)
        stage.take("stop")
        stage.until("idle").run(1)
        self.assertEqual((grid(stage), stage.takes, len(stage.song.tracks)), ({}, [], 1))
        self.assertEqual(stage.states[-1][5], "Nothing was recorded.")
        self.assertTidy(stage)

    def test_a_track_that_is_armed_but_not_played_gets_no_empty_clip(self):
        stage = self.stage()
        voice = stage.live.track("Voice", audio=True, armed=True)
        stage.live.track("Pad", armed=True)
        stage.live.played = []
        stage.record()
        stage.until("recording").run(2)
        stage.take("stop")
        stage.until("review", 60).run(.1)
        self.assertEqual((grid(stage), grid(stage, "Pad")), ({}, {}))
        self.assertTrue(voice.clip_slots[0].clip.file)
        self.assertTidy(stage)

    def test_a_redo_on_other_tracks_takes_the_old_part_out_of_its_slot(self):
        stage = self.stage()
        pad = stage.live.track("Pad")
        first = stage.play(2)
        stage.keys.arm, pad.arm = False, True
        stage.play(2, 72, redo=True)
        self.assertIn("Redo records on Pad now. The last take was on Keys.", [state[5] for state in stage.states])
        self.assertEqual((grid(stage), grid(stage, "Pad")), ({}, {0: [72]}))
        stage.take("open", first)
        stage.until("playing").until("review").run(.1)
        self.assertEqual((grid(stage), grid(stage, "Pad")), ({0: [60]}, {}))
        self.assertTidy(stage)

    def test_a_slot_that_was_filled_during_the_count_in_is_left_alone(self):
        stage = self.stage()
        stage.play(2)
        stage.live.played = notes(72)
        stage.take("redo", 2)
        stage.until("countIn").run(1)
        stage.keys.clip_slots[0].delete_clip()
        mine = stage.put(stage.keys, 0)
        stage.until("review").run(1)
        self.assertIn("isn't free any more", stage.states[-1][5])
        self.assertIs(stage.keys.clip_slots[0].clip, mine)
        self.assertLessEqual({50, 60}, saved(stage))

    def test_older_takes_open_go_and_come_back(self):
        stage = self.stage()
        first = stage.play(2)
        second = stage.play(2, 72, redo=True)
        stage.take("keep", 0, 0)
        stage.run(1)
        for number, pitch in ((first, 60), (second, 72), (first, 60)):
            stage.take("open", number)
            stage.until("playing").until("review").run(1)
            self.assertEqual((grid(stage), [t["id"] for t in stage.takes if t["on"]]), ({0: [pitch]}, [number]))
        stage.play(1, 0, redo=True)
        stage.run(1)
        self.assertEqual((grid(stage), len(kept(stage))), ({0: [60]}, 2))  # No copy is made twice.
        stage.take("delete", first)
        stage.run(1)
        self.assertEqual((grid(stage), stage.states[-1][1]), ({0: []}, "idle"))
        stage.take("undelete", first)
        stage.run(1)
        self.assertEqual(grid(stage), {0: [60]})
        stage.play(2, 80)  # A new one gets a slot of its own and replaces nothing.
        self.assertEqual((grid(stage), [t["on"] for t in stage.takes]), ({0: [60], 1: [80]}, [True, False, True]))
        self.assertTidy(stage)

    def test_undo_of_a_deleted_take_stays_silent_next_to_one_that_was_opened_meanwhile(self):
        stage = self.stage()
        first, second = stage.play(4), stage.play(3, 72, redo=True)
        stage.take("delete", second)
        stage.run(.5)
        stage.take("open", first)
        stage.until("playing").until("review").run(.1)
        stage.take("undelete", second)
        stage.run(.5)
        self.assertEqual(sorted(grid(stage).values()), [[], [60]])
        self.assertEqual([t["id"] for t in stage.takes if t["on"]], [first])

    def test_a_take_is_only_opened_with_its_song(self):
        stage = self.stage()
        track, _ = stage.backing()
        number = stage.play(3)
        stage.take("keep", 0, 0)
        stage.run(1)
        track.mute, stage.part.song_file = True, lambda: ""
        stage.take("open", number)
        stage.run(1)
        self.assertEqual((stage.answers[stage.number], stage.states[-1][1]), ("Play the song of this take first.", "idle"))

    def test_an_edited_take_is_still_known_by_its_slot(self):
        stage = self.stage()
        number = stage.play(2)
        stage.take("keep", 0, 0)
        stage.run(1)
        stage.keys.clip_slots[0].clip.notes = [(1.0, .5, 61)]
        stage.live.heard.clear()
        stage.take("open", number)
        stage.until("playing").until("review")
        self.assertEqual([c.notes for c in stage.live.heard], [[(1.0, .5, 61)]])
        stage.play(2, 72, redo=True)
        self.assertEqual((grid(stage), [t["on"] for t in stage.takes]), ({0: [72]}, [True, False]))
        self.assertIn(61, saved(stage))
        self.assertTidy(stage)

    def test_the_copies_of_the_last_takes_stay_and_older_ones_go(self):
        stage = self.stage()
        numbers = [stage.play(1, 60)] + [stage.play(1, 60 + n, redo=True) for n in range(1, 9)]
        stage.run(2)
        self.assertEqual((grid(stage), sorted(c.notes[0][2] for c in kept(stage))), ({0: [68]}, [64, 65, 66, 67]))
        self.assertEqual([t["id"] for t in stage.takes], numbers[:3:-1])
        self.assertEqual(sum(t.name == "Third Hand kept" for t in stage.song.tracks), 1)
        self.assertTidy(stage)

    def test_two_keyboards_that_play_the_same_share_a_copy_until_both_have_no_use_for_it(self):
        stage = self.stage()
        pad = stage.live.track("Pad", armed=True)
        stage.play(2)
        stage.take("redo", 2)
        stage.until("countIn").run(1)
        self.assertEqual(len(kept(stage)), 1)
        pad.clip_slots[0].delete_clip()  # The player deletes one of them in the silent bars.
        stage.take("stop")
        stage.until("review").run(1)
        self.assertEqual((grid(stage), len(kept(stage))), ({0: [60]}, 1))
        self.assertTidy(stage)

    def test_without_room_for_a_copy_nothing_is_recorded_over(self):
        stage = self.stage(most_tracks=1)
        stage.play(2)
        stage.take("redo", 0)
        stage.run(2)
        self.assertEqual(stage.states[-1][1], "review")
        self.assertIn("no room to keep the old clip on Keys", stage.states[-1][5])
        self.assertEqual(grid(stage), {0: [60]})
        self.assertTidy(stage)

    def test_a_step_clip_in_the_slot_of_a_take_is_copied_every_time(self):
        """Nobody can tell whether its steps were changed since."""
        stage = self.stage()
        first = stage.play(2)
        stage.keys.clip_slots[0].clip.midi_clip_type = 1
        stage.play(2, 72, redo=True)
        stage.take("open", first)
        stage.until("playing").until("review").run(1)
        stage.play(2, 84, redo=True)
        stage.run(1)
        self.assertEqual(sum(clip.midi_clip_type for clip in kept(stage)), 2)
        self.assertTidy(stage)

    def test_a_copy_that_is_not_like_the_clip_is_no_copy(self):
        twin = Loop.twin
        for name, change in (("no copy", None), ("a note less", lambda c: c.notes.pop()),
                             ("too short", lambda c: setattr(c, "beats", 2.0))):
            with self.subTest(name):
                stage = self.stage(copies="work" if change else "silent")
                stage.play(2)
                with patch.object(Loop, "twin", lambda *args: [clip := twin(*args), change(clip)][0]):
                    stage.take("redo", 0)
                    stage.run(2)
                self.assertEqual(stage.states[-1][1::4],
                                 ["review", "Couldn't keep a copy of the old clip on Keys. Nothing was recorded."])
                self.assertEqual((grid(stage), [take["on"] for take in stage.takes]), ({0: [60]}, [True]))

    def test_what_the_player_has_started_in_the_session_plays_along_and_the_song_comes_back(self):
        for missing in ((), OLDER):
            with self.subTest(missing=missing):
                stage = self.stage(missing=missing)
                song, clip = stage.backing()
                drums = stage.live.track("Drums")
                loop = stage.put(drums, 0)
                drums.playing, song.playing = drums.clip_slots[0], "stopped"
                stage.play(2)
                self.assertIn(clip, stage.live.heard)
                self.assertEqual((loop in stage.live.heard, drums.back_to_arranger), (not missing, not missing))
                self.assertFalse(song.back_to_arranger or stage.keys.back_to_arranger)
                self.assertFalse(stage.live.errors + stage.live.misuse)

    def test_live_keeps_playing_when_the_player_ends_the_recording_there(self):
        stage = self.stage()
        stage.live.played = notes(60)
        stage.record()
        stage.until("recording").run(2)
        stage.keys.clip_slots[0].end()  # A click on the clip. It is a loop now.
        stage.until("review").run(1)
        self.assertTrue(stage.song.running and stage.keys.playing is stage.keys.clip_slots[0])
        stage.song.stop()
        stage.run(1)
        stage.play(2, 72, redo=True)
        self.assertEqual(grid(stage), {0: [72]})
        self.assertTidy(stage)

    def test_a_stop_in_live_ends_the_take_or_its_count_in(self):
        for count_in, state in ((0, "recording"), (4, "countIn")):
            with self.subTest(state):
                stage = self.stage(count_in=count_in)
                stage.live.played = notes(60)
                stage.record()
                stage.until(state).run(2)
                stage.song.stop()
                stage.until("review" if state == "recording" else "idle").run(1)
                self.assertEqual((stage.states[-1][5], grid(stage)), ("", {0: [60]} if state == "recording" else {}))
                self.assertTidy(stage)

    def test_a_session_that_does_not_record_says_so(self):
        stage = self.stage()
        with patch.object(Slot, "begin", lambda self, beat: None):
            stage.record()
            stage.run(4)
        self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("idle", "Live didn't start recording."))
        self.assertTidy(stage)

    def test_the_session_record_button_is_off_for_a_take_and_never_comes_back_by_itself(self):
        stage = self.stage()
        stage.song.session_record = True
        stage.play(2)
        self.assertEqual(grid(stage), {0: [60]})
        self.assertTidy(stage)

    def test_keep_puts_the_playhead_back_and_play_goes_on_with_the_arrangement(self):
        stage = self.stage()
        song, clip = stage.backing()
        stage.play(2, start=4.0)
        stage.take("keep", 0, 0)
        stage.run(1)
        self.assertEqual((stage.states[-1][1], stage.song.position), ("idle", 4.0))
        stage.live.heard.clear()
        stage.tap("/stagerig/play", -1.0)
        stage.run(1)
        self.assertEqual((stage.song.running, stage.live.heard), (True, [clip]))
        stage.song.stop()
        self.assertTidy(stage)

    @patch("stagerig_take.log")
    def test_any_single_failure_during_a_redo_loses_no_music(self, _log):
        def story(stage):
            synth = stage.live.track("Synth", armed=True)
            stage.put(stage.keys, 1)
            stage.play(2, 60)
            stage.run(1)
            synth.arm, stage.live.played = False, notes(72)
            start = stage.live.touches
            stage.take("redo", 0)
            return start, (grid(stage), grid(stage, "Synth"))

        def finish(stage):
            stage.run(2)
            stage.take("stop")
            stage.run(6)

        whole = self.stage()
        start, before = story(whole)
        finish(whole)
        self.assertEqual((grid(whole), grid(whole, "Synth")), ({0: [72], 1: [50]}, {}))
        steps = list(range(start + 1, start + 250, 3)) + list(range(start + 250, whole.live.touches, 41))
        for late in (False, True):
            for at in steps:
                with self.subTest(at=at - start, late=late):
                    stage = self.stage()
                    story(stage)
                    stage.live.break_at, stage.live.break_late = at, late
                    finish(stage)
                    self.assertLessEqual({50, 60}, saved(stage), stage.live.broke)
                    if 72 not in saved(stage):  # It ended before the first note.
                        self.assertEqual((grid(stage), grid(stage, "Synth")), before, stage.live.broke)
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
                    self.assertLessEqual({60, 72}, saved(stage), stage.live.broke)
                    self.assertLessEqual(len(grid(stage)), 1, stage.live.broke)
                    self.assertIn(stage.states[-1][1], ("idle", "review"))
                    self.assertFalse(stage.song.running or stage.song.record_mode)


class FilmedSlotStage(FilmStage, SlotStage):
    pass


class FilmedSlotTests(SlotCase):
    """The video of a take in the Session gets the same sound as any other."""

    def stage(self, **options):
        stage = FilmedSlotStage(self, **options)
        stage.song.view.selected_scene = stage.song.scenes[2]
        return stage

    def test_the_mix_and_the_parts_are_recorded_into_slots_next_to_the_take(self):
        for options in (dict(), dict(delay=3), dict(count_in=1), dict(warps=False), dict(missing=OLDER)):
            with self.subTest(**options):
                stage = self.stage(**options)
                song, _ = stage.backing()
                stage.live.played = notes(60)
                number = stage.record(8.0, end=16.0, limit=16.0, quiet=0.0, film=(1,))
                stage.until("recording")
                began = stage.live.now
                self.assertEqual([t.name for t in stage.song.tracks if t.arm], ["Keys"] + ["Third Hand sound"] + [
                    "Third Hand part"] * 2)
                stage.until("review").run(.5)
                report, parts = stage.sound(number), stage.parts(number)
                self.assertEqual([(p["kind"], p["name"]) for p in parts], [("played", "Keys"), ("backing", "Song")])
                self.assertEqual(len({report["file"], *(p["file"] for p in parts)}), 3)
                for sound in [report] + parts:
                    self.assertAlmostEqual(sound["start"], 8, delta=.1)
                    self.assertAlmostEqual(sound["end"], 16, delta=.3)
                    self.assertEqual(sound["warped"], options.get("warps", True))
                at = cover.line_up(report)
                self.assertAlmostEqual(at["began"], began, delta=.03)
                self.assertEqual([round(n[0]) for n in at["notes"][:3]], [0, 1, 1])
                stage.live.ask("/stagerig/sound", number, 1)
                stage.run(2)
                self.assertEqual([t.name for t in stage.song.tracks], ["Keys", "Song"])
                self.assertEqual([t["view"] for t in stage.takes], ["session"])
                self.assertTidy(stage)

    def test_the_sound_begins_with_the_take_whatever_live_says_about_the_clip(self):
        with patch.object(Loop, "start_time", property(lambda self: 0.0, lambda self, beat: None), create=True):
            stage = self.stage()
            stage.live.played = notes(60)
            number = stage.record(8.0, end=12.0, limit=12.0, quiet=0.0, film=(1,))
            stage.until("recording").until("review")
            report = stage.sound(number)
        self.assertAlmostEqual(report["start"], 8, delta=.1)
        self.assertAlmostEqual(cover.line_up(report)["notes"][0][0], .125, delta=.05)

    def test_a_loop_of_the_session_is_a_part_and_a_stopped_track_is_none(self):
        stage = self.stage()
        shaker, _, bass = tracks = [stage.live.track(name) for name in ("Shaker", "Drums", "Bass")]
        for track in tracks:
            track.devices = [Device(stage.live, "Kit")]
            stage.put(track, 0)
            track.playing = track.clip_slots[0]
        bass.playing = "stopped"
        stage.live.clip(bass, 0.0, 64.0)  # What the Arrangement has for the bass isn't heard then.
        group = stage.live.track("Band", group=True)
        group.playing_slot_index, shaker.group_track, shaker.mute = 0, group, True  # All that plays in it is off.
        stage.live.played = notes(60)
        number = stage.record(8.0, end=10.0, limit=10.0, quiet=0.0, film=(1,))
        stage.until("recording").until("review").run(.5)
        self.assertEqual([(p["kind"], p["name"]) for p in stage.parts(number)], [("played", "Keys"), ("backing", "Drums")])

    def test_a_clip_that_was_deleted_or_replaced_in_its_slot_marks_the_take(self):
        for other in (False, True):
            with self.subTest(other=other):
                stage = self.stage()
                number = stage.film()
                stage.keys.clip_slots[2].delete_clip()
                if other:
                    stage.put(stage.keys, 2)
                stage.run(1)
                self.assertTrue(stage.edited(number))

    def test_an_edit_marks_the_take_and_its_video_gets_a_new_sound(self):
        stage = self.stage()
        number = stage.film()
        clip = stage.keys.clip_slots[2].clip
        self.assertFalse(stage.edited(number))
        clip.notes = clip.notes[1:]
        clip.changed("notes")
        stage.run(2)
        self.assertTrue(stage.edited(number))
        stage.live.heard.clear()
        stage.again(number)
        again = stage.sound(number)
        self.assertNotEqual(again["file"], stage.first["file"])
        self.assertAlmostEqual(cover.line_up(again)["began"], cover.line_up(stage.first)["began"], delta=.03)
        self.assertFalse(stage.edited(number))
        self.assertIs(stage.keys.clip_slots[2].clip, clip)
        self.assertEqual((stage.keys.arm, stage.live.heard, grid(stage)), (True, [clip], {2: [60]}))
        stage.live.ask("/stagerig/sound", number, 1)
        stage.run(2)
        self.assertEqual([t.name for t in stage.song.tracks], ["Keys"])
        self.assertTidy(stage)


if __name__ == "__main__":
    unittest.main()
