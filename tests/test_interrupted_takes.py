"""What can come in the middle of a take, in both views: Live restarts the script when a MIDI device comes or goes, somebody
taps Panic, or the player deletes a track in Live."""

import collections
import itertools
import unittest
from unittest.mock import patch

import cover
from test_bridge import StageCase
from test_recapture import FilmStage
from test_session_takes import SlotStage, grid, kept, saved
from test_takes import TakeStage, notes
from tests.fake_live import LIVE_11, Device, Slot, Song, Track


def heard(stage):
    """Every pitch that is on, in both views."""
    return {n[2] for t in stage.song.tracks if not t.mute for c in t.arrangement_clips + [s.clip for s in t.clip_slots if s.clip]
            if not c.muted for n in c.notes}


def copies(stage):
    """How many clips lie on each muted track of ours, in both views."""
    return [len(t.arrangement_clips) + sum(slot.has_clip for slot in t.clip_slots)
            for t in stage.song.tracks if t.name == "Third Hand kept"]


class ArrangementStage(FilmStage, TakeStage):
    def music(self):
        """What is heard of the takes, whichever view they are in."""
        return self.heard()


class SessionStage(FilmStage, SlotStage):
    def music(self):
        return {track.name: grid(self, track.name) for track in self.song.tracks if not track.mute and grid(self, track.name)}


class BothViews(StageCase):
    def both(self, test, **options):
        """Run a test in both views."""
        for kind in (ArrangementStage, SessionStage):
            with self.subTest(kind.__name__, **options):
                test(self.stage(kind, **options))

    def stage(self, kind, **options):
        stage = kind(self, **options)
        stage.song.loop = stage.song.session_automation_record = True
        return stage

    def assertTidy(self, stage):
        super().assertTidy(stage)
        self.assertEqual((stage.song.loop, stage.song.session_automation_record), (True, True))
        self.assertFalse(stage.song.back_to_arranger)
        self.assertFalse(stage.song.data.get("stagerig_held"))
        self.assertFalse(stage.part.busy())


class LiveTests(BothViews):
    """What Live does later than it says, or not at all, and what the player does there meanwhile."""

    def test_a_clip_that_live_still_writes_after_the_stop_is_waited_for(self):
        def test(stage):
            stage.live.played = notes(60)
            number = stage.record(0.0)
            stage.until("recording").run(2)
            slot = stage.keys.clip_slots[0]
            late = (slot.clip, slot, "end") if slot.clip else (stage.keys.writing, stage.keys, "record_ends")
            stage.finish_late(*late, notes=[])
            stage.take("stop")
            stage.until("review").run(1)
            self.assertEqual(([(t["id"], t["on"]) for t in stage.takes], heard(stage)), ([(number, True)], {60}))
            self.assertTidy(stage)
        self.both(test)

    def test_a_take_ends_where_its_clip_ends(self):
        def test(stage):
            stage.play(2, start=4.0)
            (clip,) = stage.keys.arrangement_clips or [stage.keys.clip_slots[0].clip]
            self.assertAlmostEqual(stage.takes[0]["end"], 4.0 + clip.beats, places=3)
        self.both(test, delay=5)  # Live goes on for a moment after the tap.

    def test_a_live_that_does_not_start_says_so(self):
        def test(stage):
            stage.song.begin = lambda beat: None
            stage.record(0.0)
            stage.run(6)
            self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("idle", "Live didn't start recording."))
            self.assertTidy(stage)
        self.both(test)

    def test_a_playback_that_does_not_begin_leaves_the_take_in_the_list_once(self):
        def test(stage):
            stage.live.played = notes(60)
            number = stage.record(4.0)
            stage.until("recording").run(2)
            stage.song.seek = lambda beat: None
            stage.take("stop")
            stage.run(4)
            self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("review", "Live didn't move to the start. Try again."))
            self.assertEqual(([(t["id"], t["on"]) for t in stage.takes], heard(stage)), ([(number, True)], {60}))
            self.assertTidy(stage)
        self.both(test)

    def test_opening_a_take_without_a_copy_of_the_other_one_changes_nothing(self):
        for how in ("raise", "silent"):
            def test(stage):
                first = stage.play(3)
                stage.play(2, 72, redo=True)
                before, copied, stage.live.copies = stage.music(), copies(stage), how
                stage.take("open", first)
                stage.run(2)
                self.assertEqual(stage.states[-1][5], "Couldn't keep a copy of the old clip on Keys. Nothing was changed.")
                self.assertEqual((stage.music(), [take["on"] for take in stage.takes]), (before, [True, False]))
                self.assertEqual(copies(stage), copied)
                self.assertTidy(stage)
            with self.subTest(how):
                self.both(test)

    @patch("stagerig_take.log")
    def test_when_one_copy_fails_while_a_take_of_two_tracks_comes_back_the_other_one_is_back_on_both(self, _log):
        def test(stage):
            def copying(copy):
                def call(*args):
                    stage.live.asked = getattr(stage.live, "asked", 0) + 1
                    if stage.live.asked == at:
                        raise RuntimeError("Live could not copy the clip.")
                    return copy(*args)
                return call

            stage.live.track("Voice", audio=True, armed=True)
            first = stage.play(5)
            stage.keys.arm = both
            stage.play(2, 72, redo=True)
            if both:  # The player has put something into the silent rest of the first take and switched it off.
                stage.keys.cut(8.0, 9.0)
                stage.live.clip(stage.keys, 8.0, 9.0, "mine", notes=[(0.0, .5, 50)]).muted = True
            stage.run(1)
            before, copied = stage.music(), copies(stage)
            with patch.object(Track, "duplicate_clip_to_arrangement", copying(Track.duplicate_clip_to_arrangement)), \
                    patch.object(Slot, "duplicate_clip_to", copying(Slot.duplicate_clip_to)):
                stage.take("open", first)
                stage.run(2)
            if stage.live.asked >= at:
                failed[type(stage).__name__, both] += 1
                self.assertEqual((stage.music(), [take["on"] for take in stage.takes]), (before, [True, False]))
                self.assertIn(stage.states[-1][5].split(".")[0], (
                    "Couldn't keep a copy of the old clip on Keys", "Couldn't keep a copy of the old clip on Voice",
                    "Live couldn't finish that"))
                self.assertEqual(copies(stage), copied)
                stage.take("open", first)
            stage.until("playing").until("review").run(1)
            self.assertEqual([take["on"] for take in stage.takes], [False, True])
            self.assertTidy(stage)

        failed = collections.Counter()
        for both, at in itertools.product((True, False), range(1, 7)):
            with self.subTest(both=both, at=at):
                self.both(test)
        self.assertEqual(failed, {("ArrangementStage", True): 5, ("SessionStage", True): 4,
                                  ("ArrangementStage", False): 2, ("SessionStage", False): 3})  # That many copies there were.

    def test_a_take_that_live_does_not_bring_back_is_safe_and_the_other_one_stays(self):
        def test(stage):
            first, second = stage.play(3), stage.play(2, 72, redo=True)
            for number in (first, second):  # Now there is a copy of both.
                stage.take("open", number)
                stage.until("playing").until("review").run(1)
            before, stage.live.copies = stage.music(), "silent"
            stage.take("open", first)
            stage.run(2)
            self.assertEqual(stage.states[-1][5], "Live couldn't bring the take back. It is safe on the track Third Hand kept.")
            self.assertEqual((stage.music(), [take["on"] for take in stage.takes]), (before, [True, False]))
            stage.live.copies = "work"
            stage.take("open", first)
            stage.until("playing").until("review").run(1)
            self.assertEqual((heard(stage), [take["on"] for take in stage.takes]), ({60}, [False, True]))
            self.assertTidy(stage)
        self.both(test)

    def test_a_take_that_was_renamed_while_copies_were_tidied_up_has_the_new_name(self):
        for at in range(1, 9):
            def test(stage):
                stage.live.track("Pad", armed=True)
                number = stage.play(2)
                stage.live.played = notes(72)
                stage.take("redo", 0)
                stage.until("recording").run(2)
                stage.take("stop")
                stage.until("review").run(at / 100)
                stage.take("rename", number, "The good one")
                stage.run(2)
                self.assertEqual([take["name"] for take in stage.takes], ["Take 2", "The good one"])
                self.assertTidy(stage)
            with self.subTest(at=at):
                self.both(test)

    def test_keep_during_a_second_playback_puts_the_playhead_back_too(self):
        def test(stage):
            stage.play(2, start=4.0)
            stage.take("replay")
            stage.until("playing").run(.5)
            stage.take("keep", 0, 0)
            stage.run(1)
            self.assertEqual((stage.states[-1][1], stage.song.position, stage.song.running), ("idle", 4.0, False))
            self.assertTidy(stage)
        self.both(test)

    def test_an_opened_take_is_played(self):
        def test(stage):
            first = stage.play(3)
            stage.play(2, 72, redo=True)
            stage.states.clear()
            stage.live.heard.clear()
            stage.take("open", first)
            stage.until("review").run(.1)
            self.assertEqual([state[1::4] for state in stage.states], [["playing", ""], ["review", ""]])
            self.assertEqual({note[2] for clip in stage.live.heard for note in clip.notes}, {60})
            self.assertTidy(stage)
        self.both(test)

    def test_a_tap_while_a_failed_playback_is_cleaned_up_counts_and_the_message_is_not_lost(self):
        why = "Live didn't start. Check Live and try again."
        for action in ("keep", "redo"):
            def test(stage):
                stage.play(2)
                begin, stage.song.begin = stage.song.begin, lambda beat: None
                stage.take("replay")
                self.assertTrue(stage.run(5, stage.part.busy))  # Live didn't start, and what was borrowed goes back.
                stage.song.begin, stage.live.played = begin, notes(72)
                number = stage.take("keep", 0, 0) if action == "keep" else stage.take("redo", 0)
                stage.run(1)
                if action == "keep":
                    self.assertEqual(stage.states[-1][1::4], ["idle", why])
                else:
                    stage.run(1)
                    stage.take("stop")
                    stage.until("review").run(1)
                    self.assertEqual([state[1] for state in stage.states if state[0] == number],
                                     ["countIn", "recording", "playing", "review"])
                    self.assertEqual(heard(stage), {72})
                self.assertTidy(stage)
            with self.subTest(action):
                self.both(test, delay=2)

    def test_a_stop_while_live_counts_in_stops_it_at_once(self):
        def test(stage):
            stage.record(0.0, bars=1)
            stage.until("countIn").run(1)
            self.assertTrue(stage.song.is_counting_in)
            stage.take("stop")
            stage.run(.1)
            self.assertFalse(stage.song.is_counting_in or stage.song.running)
            stage.run(1)
            self.assertTidy(stage)
        for plays in (True, False):
            self.both(test, count_in=1, plays_while_counting=plays)

    def test_a_count_in_that_ends_a_moment_before_live_runs_is_not_the_player(self):
        def test(stage):
            with patch("stagerig_take._counting",
                       lambda song: song.is_counting_in and stage.song.count_to - stage.song.position > .1):
                stage.play(2)
            self.assertEqual((stage.path(), heard(stage)), (["idle", "countIn", "recording", "playing", "review"], {60}))
            self.assertTidy(stage)
        self.both(test, count_in=1, plays_while_counting=False)

    def test_a_take_that_was_ended_in_live_can_be_deleted_while_the_song_plays_on(self):
        stage = self.stage(ArrangementStage)
        stage.live.played = notes(60)
        number = stage.record(0.0)
        stage.until("recording").run(2)
        stage.song.record(False)
        stage.run(.5)
        self.assertTrue(stage.song.running)
        stage.take("delete", number)
        stage.run(.1)
        self.assertEqual((stage.answers[stage.number], heard(stage)), (1, set()))
        stage.song.stop()
        stage.run(1)
        self.assertTidy(stage)

    def test_a_song_track_that_is_armed_during_the_recording_is_no_part_of_the_take(self):
        stage = self.stage(ArrangementStage)
        song, _ = SlotStage.backing(stage)
        stage.live.played = notes(60)
        number = stage.record(0.0)
        stage.until("recording").run(1)
        song.arm = True
        stage.run(1)
        stage.take("stop")
        stage.until("review").run(.5)
        self.assertEqual([clip.file == "song.wav" for clip in song.arrangement_clips], [True, False, True])
        song.arm = False
        stage.take("delete", number)
        stage.run(.5)
        self.assertEqual((heard(stage), any(clip.muted for clip in song.arrangement_clips)), (set(), False))

    def test_a_track_that_is_deleted_while_its_monitoring_is_borrowed_does_not_end_the_playback(self):
        for at in range(12):
            def test(stage):
                pad = stage.live.track("Pad", armed=True)
                stage.keys.current_monitoring_state = pad.current_monitoring_state = 0
                stage.live.played = notes(60)
                stage.record(0.0)
                stage.until("recording").run(2)
                stage.take("stop")
                stage.run(at / 100)
                stage.song.delete_track(1)
                stage.until("review").run(1)
                self.assertEqual([state[5] for state in stage.states if state[5]], [])
                self.assertEqual((stage.keys.current_monitoring_state, heard(stage)), (0, {60}))
                self.assertTidy(stage)
            with self.subTest(at=at):
                self.both(test)

    def test_auto_write_can_still_be_tapped_after_a_track_was_deleted_in_mid_take(self):
        def test(stage):
            stage.live.track("Pad", armed=True)
            stage.song.session_automation_record, stage.live.played = False, notes(60)
            stage.record(0.0)
            stage.until("recording").run(1)
            stage.song.delete_track(1)
            stage.take("auto", 1)
            stage.run(1)
            self.assertTrue(stage.song.session_automation_record)
            stage.take("stop")
            stage.until("review").run(1)
            self.assertEqual((stage.song.session_automation_record, heard(stage)), (False, {60}))
            stage.song.session_automation_record = True
            self.assertTidy(stage)
        self.both(test)

    def test_a_take_is_known_again_when_an_edit_on_one_of_two_layered_keyboards_was_taken_back(self):
        """Both play the same. So the clip that is as before looks like the one that the other keyboard has in this take."""
        def test(stage):
            pad = stage.live.track("Pad", armed=True)
            number = stage.play(2)
            clip = stage.keys.arrangement_clips[0] if stage.keys.arrangement_clips else stage.keys.clip_slots[0].clip
            before = clip.notes
            for played in (before[1:], before):
                clip.notes = played
                for tap, pitches in (("delete", set()), ("undelete", {60})):
                    stage.take(tap, number)
                    stage.run(.5)
                    self.assertEqual((stage.answers[stage.number], heard(stage)), (1, pitches))
                self.assertFalse(clip.muted or pad.mute)
        self.both(test)

    def test_the_player_deletes_the_newer_take_while_the_older_one_comes_back(self):
        for name, at in [("Keys", at) for at in range(3)] + [("Pad", at) for at in range(4)]:
            with self.subTest(name, at=at):
                stage = self.stage(SessionStage)
                first, track = stage.play(3), stage.keys if name == "Keys" else stage.live.track(name)
                stage.keys.arm, track.arm = False, True
                stage.play(2, 72, redo=True)
                slot = track.clip_slots[0]
                newer = slot.clip
                stage.take("open", first)
                stage.run(at / 100)
                self.assertIs(slot.clip, newer)
                slot.delete_clip()
                stage.run(4)
                message, sounds = "", {60}
                if at == 1:  # In this moment it is being copied, and one more tap brings the older one.
                    message, sounds = "Couldn't keep a copy of the old clip on %s. Nothing was changed." % name, set()
                self.assertEqual((stage.states[-1][5], heard(stage)), (message, sounds))
                stage.take("open", first)
                stage.run(4)
                self.assertEqual((stage.states[-1][1::4], heard(stage)), (["review", ""], {60}))
                self.assertTidy(stage)

    def test_what_goes_wrong_beside_a_take_is_written_down_and_the_take_goes_on(self):
        error = RuntimeError("Live said no.")

        def fail(*_):
            raise error

        def refuse(stage, key, *values):
            put, refused = stage.song.set_data, []

            def set_data(name, value):
                if name == key and value in (values or (value,)) and not refused:
                    refused.append(value)
                    fail()
                put(name, value)
            stage.song.set_data = set_data

        def unplayed(stage):
            stage.live.track("Voice", audio=True, armed=True)
            stage.live.clip(stage.keys, 0.0, 16.0, "mine")
            stage.live.played, stage.part.kept.lay = [], fail

        for line, kind, prepare in (
                ("look for changes in the takes", ArrangementStage, lambda s: setattr(s.part.book, "follow", fail)),
                ("write a take down", ArrangementStage, lambda s: setattr(s.part.book, "add", fail)),
                ("write down the song of a take", ArrangementStage, lambda s: setattr(s.part, "save_takes", fail)),
                ("write down which clips are takes", ArrangementStage, lambda s: refuse(s, "stagerig_takes")),
                ("take back its note of a take", ArrangementStage, lambda s: refuse(s, "stagerig_held", "")),
                ("bring back what lies under an empty clip", ArrangementStage, unplayed),
                ("look after its takes", ArrangementStage, lambda s: setattr(s.part.kept, "tidy", fail)),
                ("bring a track back to the Arrangement", SessionStage,
                 lambda s: setattr(s.part, "_to_arrangement", lambda tracks: tracks and fail()))):
            with self.subTest(line), patch("stagerig_take.log") as log:
                stage = self.stage(kind)
                stage.live.played = notes(60)
                stage.part.song_file = lambda: "song.wav"
                prepare(stage)
                stage.record(0.0)
                stage.until("recording").run(2)
                stage.take("stop")
                stage.until("review").run(1)
                self.assertEqual(stage.states[-1][5], "")
                self.assertIn((("Third Hand couldn't %s: %%s" % line, error),), log.warning.call_args_list)

    def test_a_stop_at_any_moment_of_the_start_stops_live(self):
        """Also when Live was asked to start a moment ago, and hasn't done it yet."""
        for count_in in (0, 1):
            for at in range(1, 13):
                def test(stage):
                    stage.live.played = []
                    stage.record(4.0)
                    stage.run(at / 100)
                    stage.take("stop")
                    stage.run(1)
                    starts = len(stage.live.starts)
                    stage.run(3)
                    self.assertEqual((stage.states[-1][1], len(stage.live.starts)), ("idle", starts))
                    self.assertEqual([c for t in stage.song.tracks for c in t.arrangement_clips + kept(stage)], [])
                    self.assertTidy(stage)
                with self.subTest(at=at, count_in=count_in):
                    self.both(test, delay=3, count_in=count_in)

    def test_a_redo_that_the_player_stops_in_live_while_it_counts_in_gives_the_take_back(self):
        def test(stage):
            first = stage.play(2)
            stage.run(1)
            before = stage.music()
            stage.states.clear()
            second = stage.take("redo", 1)
            stage.until("countIn").run(1)
            self.assertTrue(stage.song.is_counting_in)
            stage.song.stop()
            stage.run(2)
            self.assertEqual([state[:2] for state in stage.states], [[second, "countIn"], [first, "review"]])
            self.assertEqual((stage.states[-1][5], stage.music()), ("", before))
            self.assertTidy(stage)
        self.both(test, count_in=1)

    def test_an_error_that_comes_with_keep_is_still_told(self):
        def test(stage):
            stage.live.played = notes(60)
            stage.record(4.0, end=12.0, quiet=0.0)
            stage.until("playing").run(1)
            stage.live.break_at = stage.live.touches + 1
            while not stage.live.broke:
                stage.live.run(.01)
            stage.take("keep", 0, 0)
            stage.run(2)
            self.assertEqual(stage.states[-1][1::4], ["idle", "Live couldn't finish that. Check the take in Live."])
            self.assertTidy(stage)
        with patch("stagerig_take.log"):
            self.both(test, delay=3)

    @staticmethod
    def end_in_live(stage):
        """The player ends the recording in Live, and the song goes on."""
        slot = stage.keys.clip_slots[0]
        slot.end() if slot.clip else stage.song.record(False)

    def test_what_an_empty_recording_covers_comes_back_once_the_song_has_stopped(self):
        def test(stage):
            number = stage.play(3)
            stage.run(1)
            before = stage.music()
            stage.live.played = []
            stage.take("redo", 0)
            stage.until("recording").run(1)
            self.end_in_live(stage)
            covered = stage.music()
            stage.run(2)
            self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("idle", "Nothing was recorded."))
            self.assertEqual((stage.song.running, stage.music()), (True, covered))  # Nothing is changed under a running song.
            self.assertFalse(stage.part.busy())
            stage.take("delete", number)  # It lies under the empty clip, so there is nothing to switch off yet.
            stage.run(1)
            self.assertEqual(stage.answers[stage.number], "Stop playback first.")
            stage.song.stop()
            stage.run(1)
            self.assertEqual((stage.music(), [t["on"] for t in stage.takes]), (before, [True]))
            self.assertEqual([t.name for t in stage.song.tracks], ["Keys"])
            self.assertFalse(stage.live.errors + stage.live.misuse)
        self.both(test)

    def test_a_keyboard_that_was_not_played_gets_its_part_back_when_the_take_is_ended_in_live(self):
        for again in (False, True):  # A redo of a take in which it was played
            with self.subTest(again=again):
                stage = self.stage(ArrangementStage, audio=True)
                keys = next(t for t in stage.song.tracks if t.name == "Keys")
                keys.arm = True
                stage.live.clip(keys, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
                if again:
                    stage.play(4, 72)
                stage.live.played = []
                stage.take("redo", 0) if again else stage.record(0.0)
                stage.until("recording").run(2)
                stage.song.record(False)
                stage.run(1)
                self.assertNotEqual(stage.heard()["Keys"], [(0, 16, [50])])
                stage.song.stop()
                stage.run(1)
                self.assertEqual(stage.heard()["Keys"], [(0, 16, [50])])
                self.assertTidy(stage)

    def test_a_pass_with_nothing_but_the_pedal_leaves_its_clip_only_where_nothing_was(self):
        for redo in (False, True):
            def test(stage):
                if redo:
                    stage.play(3)
                    stage.run(1)
                before = stage.music()
                stage.live.played = []
                stage.take("redo", 0) if redo else stage.record(0.0)
                stage.until("recording").run(1)
                pedal = stage.keys.clip_slots[0].clip or stage.keys.writing
                pedal.has_envelopes = True
                stage.take("stop")
                stage.until("review" if redo else "idle").run(1)
                self.assertEqual(stage.states[-1][5], "Nothing was recorded." + " The take before is back." * redo)
                if redo:
                    self.assertEqual(stage.music(), before)
                else:
                    self.assertIn(pedal, stage.keys.arrangement_clips + [s.clip for s in stage.keys.clip_slots])
                self.assertTidy(stage)
            with self.subTest(redo=redo):
                self.both(test)

    def test_what_was_changed_there_meanwhile_stays(self):
        """The next recording in Live, or a note that the player corrects, counts more than the way it was."""
        for change in ("record", "edit", "delete", "delete the copies"):
            with self.subTest(change):
                stage = self.stage(ArrangementStage)
                stage.live.clip(stage.keys, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
                stage.live.played = []
                stage.record(0.0)
                stage.until("recording").run(2)
                stage.song.record(False)
                stage.run(.5)
                if change == "record":
                    stage.live.played = notes(72)
                    stage.song.seek(0.0)
                    stage.song.record(True)
                elif change == "edit":
                    stage.keys.arrangement_clips[-1].notes = [(6.0, 1.0, 72)]
                else:
                    stage.song.delete_track(0 if change == "delete" else 1)
                stage.run(1)
                stage.song.stop()
                stage.run(2)
                self.assertEqual(heard(stage), {"record": {50, 72}, "edit": {72}, "delete": set()}.get(change, {50}))
                self.assertEqual((stage.states[-1][5], stage.live.errors + stage.live.misuse),
                                 ("" if change == "record" else "Nothing was recorded.", []))

    def test_what_an_empty_recording_covers_comes_back_before_the_next_tap_counts(self):
        """The tap comes in the same moment as the stop."""
        for tap in ("record", "open"):
            with self.subTest(tap):
                stage = self.stage(ArrangementStage)
                stage.live.clip(stage.keys, 0.0, 16.0, "mine", notes=[(i + .5, .5, 50) for i in range(16)])
                first = stage.play(2)
                stage.live.played = []
                stage.take("redo", 0)
                stage.until("recording").run(3)
                stage.song.record(False)
                stage.run(1)
                stage.song.stop()
                if tap == "open":
                    stage.take("open", first)
                    stage.until("playing").until("review").run(1)
                else:
                    stage.play(1, 72, start=8.0)
                self.assertEqual(stage.heard()["Keys"], [(0, 4, [60]), (4, 16, [50])] if tap == "open" else
                                 [(0, 4, [60]), (4, 8, [50]), (8, 10, [72]), (10, 16, [50])])
                self.assertTidy(stage)

    def test_a_set_that_was_closed_in_mid_take_is_let_go_of(self):
        """The next one is none of our business before the player taps something."""
        for when in ("recording", "playing"):
            def test(stage):
                stage.live.played = notes(60)
                stage.record(0.0)
                stage.until("recording").run(1)
                if when == "playing":
                    stage.take("stop")
                    stage.until("playing").run(.2)
                    stage.take("keep", 1, 0)  # with the sync guide
                    stage.run(.01)
                stage.live.close_set()
                with self.assertLogs("abletonosc", "WARNING"):
                    stage.run(.5)
                stage.live.song = stage.song = Song(stage.live)
                stage.live.track("Keys", armed=True)
                stage.song.begin(0.0)
                stage.run(2)
                stage.song.stop()
                stage.run(1)  # Now would be the time for the guide.
                self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("idle", ""))
                stage.song.begin(0.0)
                stage.record(0.0)
                stage.run(.5)
                self.assertEqual(stage.answers[stage.number], "Stop playback first.")
                stage.song.stop()
                stage.run(2)
                self.assertEqual(([track.name for track in stage.song.tracks], stage.live.errors), (["Keys"], []))
            with self.subTest(when=when):
                self.both(test)

    def test_nothing_is_tidied_up_while_live_counts_in_for_the_player(self):
        stage = self.stage(ArrangementStage, count_in=1, plays_while_counting=False)
        stage.play(3)
        stage.run(1)
        stage.live.played = []
        stage.take("redo", 0)
        stage.until("recording").run(1)
        stage.take("stop")
        stage.until("review")
        stage.song.record(True)
        stage.run(1)
        self.assertEqual((stage.song.is_counting_in, [t.name for t in stage.song.tracks]), (True, ["Keys", "Third Hand kept"]))
        stage.song.stop()
        stage.song.record(False)
        stage.run(2)
        self.assertEqual([t.name for t in stage.song.tracks], ["Keys"])

    def test_another_song_in_the_silent_bars_ends_the_take(self):
        def test(stage, other="b.wav"):
            song = ["a.wav"]
            stage.part.song_file = lambda: song[0]
            stage.record(0.0, bars=2)
            stage.until("countIn").run(1)
            song[0] = other
            stage.run(5)
            self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("idle", "The song changed. Tap Record again."))
            self.assertEqual(saved(stage), set())
            self.assertTidy(stage)
        self.both(test)
        test(self.stage(ArrangementStage), other="")

    def test_the_record_button_that_is_on_already_records_nothing_else(self):
        """It can be on while Live stands still, if the player has switched off Start Playback with Record."""
        def test(stage):
            stage.song.record_mode = True
            stage.play(2)
            before = stage.music()
            self.assertEqual(len(stage.keys.arrangement_clips), stage.view == "arrangement")
            stage.song.record_mode, stage.live.played = True, notes(72)
            stage.take("replay")
            stage.until("playing").until("review").run(1)
            self.assertEqual((stage.music(), saved(stage)), (before, {60}))
            self.assertTidy(stage)
        self.both(test, record_starts=False)


class RestartTests(BothViews):
    def test_after_a_restart_the_phone_knows_at_once_what_goes_on(self):
        for when in ("countIn", "recording"):
            def test(stage):
                stage.record(0.0, bars=1)
                stage.until(when).run(.5)
                stage.states.clear()
                stage.restart(.05)
                self.assertEqual([state[1] for state in stage.states], [when])
            with self.subTest(when):
                self.both(test, count_in=1)

    def test_a_restart_during_the_playback_from_a_slot_brings_the_arrangement_back(self):
        """Also when nothing else was borrowed, so that only the tracks are in the note."""
        stage = self.stage(SessionStage)
        stage.song.loop = False
        stage.play(3)
        stage.take("replay")
        stage.until("playing").run(1)
        self.assertTrue(stage.song.back_to_arranger)
        stage.restart()
        self.assertFalse(stage.song.running or stage.song.back_to_arranger or stage.song.data.get("stagerig_held"))

    def test_a_take_goes_on_under_its_number_and_ends_like_any_other(self):
        for options in (dict(), dict(count_in=2), dict(delay=3, count_in=1, plays_while_counting=False),
                        dict(missing=LIVE_11, seek_moves_resume=True, record_starts=False)):
            for when in ("countIn", "recording")[not options.get("count_in"):]:
                def test(stage):
                    stage.live.played = notes(60)
                    number = stage.record(8.0, end=16.0, quiet=0.0, bars=1)
                    stage.part.song_file = lambda: "song.wav"
                    stage.until(when).run(.5)
                    stage.restart()
                    self.assertTrue(stage.part.busy())
                    now, wait = stage.live.now, stage.part._report()[5]
                    self.assertEqual((stage.part.state, wait > 0), (when, when == "countIn"))
                    stage.until("recording")
                    self.assertAlmostEqual(stage.live.now, now + wait, delta=.06)  # The phone counts the same bars.
                    stage.until("review", 60).run(1)
                    # The phone never hears of another take, and never that this one is over.
                    self.assertEqual({state[0] for state in stage.states[1:]}, {number})
                    self.assertEqual(stage.path(), ["idle", "countIn", "recording", "playing", "review"])
                    self.assertEqual([(t["id"], t["on"], t["start"], round(t["end"]), t["song"]) for t in stage.takes],
                                     [(number, True, 8.0, 16, "song.wav")])
                    self.assertEqual([note["song"] for note in stage.part.takes()], ["song.wav"])
                    self.assertEqual(heard(stage), {60})
                    self.assertTidy(stage)
                self.both(test, **options)

    def test_a_restart_in_the_moment_when_live_was_asked_to_record(self):
        """Either the take goes on, or Live stands still. It never records without anybody who ends it."""
        for count_in in (0, 1):
            went_on = []

            def test(stage):
                for at in range(1, 13):
                    stage = self.stage(type(stage), delay=5, count_in=count_in)
                    stage.live.played = notes(60)
                    number = stage.record(4.0, bars=count_in)
                    stage.run(at / 100)
                    asked = stage.part.moved
                    stage.restart()
                    stage.run(4)
                    self.assertEqual(stage.song.running, stage.states[-1][:2] == [number, "recording"], (at, stage.states))
                    if asked:
                        self.assertEqual(stage.path(), ["idle", "countIn", "recording"])
                        went_on.append(at)
                    stage.take("stop")
                    stage.run(6)
                    self.assertEqual((len(stage.takes), heard(stage)), (1, {60}) if asked else (0, set()))
                    self.assertTidy(stage)
            with self.subTest(count_in=count_in):
                self.both(test)
                self.assertGreater(len(went_on), 5)

    def test_an_empty_redo_brings_the_take_back_also_after_a_restart(self):
        for when in ("silent", "recording"):
            def test(stage):
                pad, mine = stage.live.track("Pad", armed=True), stage.live.clip(stage.keys, 40.0, 44.0)
                stage.play(3)
                stage.run(1)
                before = stage.music()
                pad.arm, stage.live.played = False, []
                stage.take("redo", 2 if when == "silent" else 0)
                stage.until("countIn" if when == "silent" else "recording").run(.5)
                self.assertNotEqual(kept(stage) + stage.kept(), [])
                stage.restart()
                stage.take("stop")
                stage.run(3)
                self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("idle", "Nothing was recorded."))
                self.assertEqual((stage.music(), kept(stage) + stage.kept()), (before, []))
                self.assertIn(mine, stage.keys.arrangement_clips)
                self.assertEqual([(t["on"], t["gone"]) for t in stage.takes], [(True, False)])
                self.assertTidy(stage)
            self.both(test)

    def test_a_redo_after_a_restart_replaces_the_take_before(self):
        def test(stage):
            stage.live.track("Pad", armed=True)
            other, first = stage.play(2, 48, start=32.0), stage.play(4)
            stage.live.played = notes(72)
            second = stage.take("redo", 0)
            stage.until("recording").run(1)
            stage.restart()
            stage.take("stop")
            stage.until("review").run(1)
            self.assertEqual({t["id"]: t["on"] for t in stage.takes}, {second: True, first: False, other: True})
            self.assertEqual(heard(stage), {48, 72})  # The rest of the longer one is silent, too.
            stage.take("open", first)
            stage.until("playing").until("review").run(1)
            self.assertEqual({t["id"]: t["on"] for t in stage.takes}, {second: False, first: True, other: True})
            self.assertEqual(heard(stage), {48, 60})
            self.assertTidy(stage)
        self.both(test)

    def test_a_recording_that_was_started_in_live_goes_on_as_one(self):
        stage = self.stage(ArrangementStage)
        stage.live.played = notes(60)
        stage.song.marker = 4.0
        stage.song.record(True)
        stage.run(3)
        stage.restart()
        self.assertEqual(stage.states[-1][:3], [0, "recording", 4.0])
        stage.take("stop")
        stage.until("review").run(1)
        self.assertEqual([(t["start"], t["on"]) for t in stage.takes], [(4.0, True)])
        self.assertTidy(stage)

    def test_a_recording_that_was_started_in_live_has_nothing_of_what_was_there_before(self):
        for restart in (False, True):
            stage = self.stage(ArrangementStage)
            stage.live.clip(stage.keys, 1.0, 3.0, "mine", notes=[(0.0, .5, 50)])
            stage.live.played, stage.song.marker = notes(60), 4.0
            stage.song.record(True)
            stage.until("recording").run(2)
            if restart:
                stage.restart()
            self.assertEqual(stage.states[-1][2], 4.0)
            stage.take("stop")
            stage.until("review").run(1)
            stage.take("delete", stage.takes[0]["id"])
            stage.run(1)
            self.assertEqual((stage.heard(), stage.takes[0]["start"]), ({"Keys": [(1, 3, [50])]}, 4.0))

    def test_a_recording_that_ended_meanwhile_is_not_lost(self):
        for ends in ("stop", "record", "clip"):
            def test(stage):
                stage.play(3)
                stage.live.played = notes(72)
                number = stage.take("redo", 0)
                stage.until("recording").run(1)
                stage.live.manager.disconnect()
                if ends == "stop":
                    stage.song.stop()
                elif ends == "record":
                    stage.song.record(False)
                elif stage.view == "session":
                    stage.keys.clip_slots[0].end()  # A click on the clip. It is a loop now.
                stage.restart()
                stage.take("stop")
                stage.run(3)
                # Nobody but the player stops what goes on playing after his recording.
                self.assertEqual(stage.song.running, ends == ("clip" if stage.part.tape.view == "session" else "record"))
                self.assertEqual(stage.states[-1][:2], [number, "review"])
                self.assertEqual([t["on"] for t in stage.takes], [True, False])
                self.assertEqual(heard(stage), {72})
                self.assertFalse(stage.live.errors + stage.live.misuse)
            self.both(test)

    def test_a_recording_over_an_empty_clip_is_told_from_it(self):
        def test(stage):
            stage.live.clip(stage.keys, 8.0, 24.0, notes=())
            stage.live.played = notes(60)
            number = stage.record(8.0, end=16.0, quiet=0.0)
            stage.until("recording").run(.1)
            stage.restart()
            stage.until("review").run(1)
            self.assertEqual(([t["id"] for t in stage.takes], heard(stage)), ([number], {60}))
            self.assertTidy(stage)
        self.both(test)

    def test_a_take_that_is_in_the_list_already_comes_there_only_once(self):
        def test(stage):
            stage.live.played = notes(60)
            number = stage.record(8.0, end=16.0, quiet=0.0)
            stage.until("recording")
            self.assertTrue(stage.live.run(20, lambda: number in [take["id"] for take in stage.part.book.read()]))
            self.assertFalse(stage.song.running)  # Its playback is only being prepared.
            stage.restart()
            stage.run(2)
            self.assertEqual((stage.states[-1][1], [t["id"] for t in stage.takes]), ("idle", [number]))
            self.assertEqual(heard(stage), {60})
            self.assertTidy(stage)
        self.both(test)

    def test_a_playback_in_the_session_that_only_starts_after_the_restart_is_stopped(self):
        for at in range(1, 9):
            with self.subTest(at=at):
                stage = self.stage(SessionStage, delay=3)
                stage.play(2)
                stage.take("replay")
                stage.run(at / 100)
                stage.restart()
                self.assertEqual((stage.states[-1][1], heard(stage)), ("idle", {60}))
                self.assertTidy(stage)

    def test_a_tap_in_the_first_moment_of_the_new_script_costs_nothing(self):
        def test(stage):
            stage.play(3)
            stage.live.played = notes(72)
            number = stage.take("redo", 0)
            stage.until("recording").run(1)
            with patch.object(stage, "run"):
                stage.restart()
            stage.take("stop")
            stage.run(1)
            stage.take("stop")
            stage.until("review").run(1)
            self.assertEqual((stage.states[-1][0], [t["on"] for t in stage.takes], heard(stage)), (number, [True, False], {72}))
            self.assertTidy(stage)
        self.both(test)

    def test_a_second_restart_changes_nothing_either(self):
        """Also when Auto Write is tapped between them, whichever way the player has set Automation Arm."""
        for writes in (True, False):
            def test(stage):
                stage.song.session_automation_record, stage.live.played = writes, notes(60)
                number = stage.record(8.0, end=16.0, quiet=0.0)
                stage.until("recording").run(.3)
                stage.restart()
                stage.take("auto", 1)
                stage.run(.3)
                self.assertTrue(stage.song.session_automation_record)
                stage.restart()
                held = [row[2:] for row in stage.part.held if row[1] == "session_automation_record"]
                self.assertEqual(held, [(writes, True)])
                stage.until("review").run(1)
                self.assertEqual(([t["id"] for t in stage.takes], {state[0] for state in stage.states[1:]}),
                                 ([number], {number}))
                self.assertEqual(stage.song.session_automation_record, writes)
                stage.song.session_automation_record = True
                self.assertTidy(stage)
            with self.subTest(automation_arm=writes):
                self.both(test)

    def test_a_filmed_take_keeps_the_sound_for_its_video(self):
        def test(stage):
            synth = stage.live.track("Synth", armed=True)
            synth.devices.append(Device(stage.live, "Wavetable"))
            stage.live.played, places = notes(60), []
            for restarts, end in enumerate((44.0, 20.0, 12.0)):  # The tracks are used again, with a longer sound on them.
                number = stage.record(8.0, end=end, limit=end, quiet=0.0, film=(1,))
                stage.until("recording")
                began = stage.live.now
                for _ in range(restarts):
                    stage.run(.3)
                    stage.restart()
                stage.until("review", 60).run(.5)
                report, parts = stage.sound(number), stage.parts(number)
                self.assertNotIn("why", report, report)
                places.append(cover.line_up(report)["began"] - began)
                self.assertAlmostEqual(places[-1], places[0], delta=.02)
                self.assertAlmostEqual(report["start"], 8, delta=.1)
                self.assertAlmostEqual(report["end"], end, delta=.3)
                self.assertEqual(sorted((p["kind"], p["name"]) for p in parts), [("played", "Keys"), ("played", "Synth")])
                self.assertEqual(len({report["file"], *(p["file"] for p in parts)}), 3)
            stage.live.ask("/stagerig/sound", number, 1)
            stage.run(2)
            self.assertEqual([t.name for t in stage.song.tracks if t.name != "Third Hand kept"], ["Keys", "Synth"])
            self.assertTrue(stage.edited(number) is False and stage.keys.arm and synth.arm)
            self.assertTidy(stage)
        self.both(test, delay=2)

    def test_the_playback_of_a_take_ends_with_everything_given_back(self):
        for again in (False, True):
            def test(stage):
                stage.keys.current_monitoring_state = 0
                number = stage.film()
                before = stage.music()
                stage.states.clear()
                stage.take("recapture" if again else "open", number)
                stage.until("playing").run(1)
                self.assertEqual(stage.keys.current_monitoring_state, 1)
                goes_on = not again and stage.view == "arrangement"
                stage.restart()
                self.assertEqual(stage.song.running, goes_on)
                if stage.song.running:
                    stage.song.stop()
                stage.run(2)
                self.assertEqual((stage.keys.current_monitoring_state, stage.keys.arm), (0, True))
                self.assertEqual((stage.states[-1][1], stage.music()), ("idle", before))
                self.assertEqual([t.name for t in stage.song.tracks], ["Keys"])
                self.assertTidy(stage)
            self.both(test)

    @patch("stagerig_take.log")
    def test_a_restart_at_any_moment_of_a_redo_loses_no_music(self, _log):
        for kind in (ArrangementStage, SessionStage):
            for at in range(1, 700, 13):
                stage = self.stage(kind, count_in=1)
                pad = stage.live.track("Pad", armed=True)
                stage.play(2)
                stage.run(1)
                before = stage.music()
                pad.arm, stage.live.played = False, notes(72)
                number = stage.take("redo", 1)
                for _ in range(at):
                    stage.live.run(.01)
                    if stage.live.song.position > 3 and stage.states[-1][1] == "recording" and not stage.part.ending:
                        stage.take("stop")
                recorded = stage.states[-1][0] == number and stage.states[-1][1] in ("playing", "review")
                with self.subTest(kind.__name__, at=at, state=stage.states[-1][1]):
                    stage.restart()
                    stage.run(3)
                    if stage.states[-1][1] == "recording":
                        stage.take("stop")
                    stage.run(6)
                    self.assertIn(60, saved(stage))
                    if recorded:
                        self.assertIn(72, saved(stage))
                    if 72 not in saved(stage):
                        self.assertEqual((stage.music(), [t["on"] for t in stage.takes]), (before, [True]))
                    self.assertIn(stage.states[-1][1], ("idle", "review"))
                    if stage.song.running:
                        stage.song.stop()
                        stage.run(1)
                    self.assertTidy(stage)


class PanicTests(BothViews):
    def test_what_was_played_is_a_take_and_what_was_not_leaves_no_trace(self):
        for when, again in (("silent", 0), ("countIn", 0), ("recording", 0), ("recording", .01), ("recording", .03), ("stop", 0),
                            ("stop", .01), ("stop", .03), ("playing", 0), ("playing", .01), ("playing", .03)):
            def test(stage):
                pad = stage.live.track("Pad", armed=True)
                first = stage.play(3)
                stage.run(1)
                before = stage.music()
                pad.arm, stage.live.played = False, notes(72)
                second = stage.take("redo", 2 if when == "silent" else 1)
                stage.until("countIn" if when in ("silent", "countIn") else "recording").run(1)
                if when == "countIn":
                    self.assertTrue(stage.song.is_counting_in)
                elif when == "stop":
                    stage.take("stop")
                    stage.run(.02)
                elif when == "playing":
                    stage.take("stop")
                    stage.until("playing").run(.3)
                stage.live.ask("/stagerig/panic", 1)
                if again:  # Nobody taps Panic only once.
                    stage.run(again)
                    stage.live.ask("/stagerig/panic", 1)
                stage.run(4)
                self.assertEqual(stage.states[-1][1], "idle")
                if when in ("silent", "countIn"):
                    self.assertEqual((stage.music(), [(t["id"], t["on"]) for t in stage.takes]), (before, [(first, True)]))
                else:
                    self.assertEqual([(t["id"], t["on"]) for t in stage.takes], [(second, True), (first, False)])
                    self.assertEqual(heard(stage), {72})
                self.assertTidy(stage)
            with self.subTest(when, again=again):
                self.both(test, count_in=1, delay=2)

    def test_a_panic_shortly_after_another_tap_counts(self):
        """Live may still be stopping the playback, or what comes next is only being prepared."""
        for action in ("record", "redo", "open", "recapture"):
            for at in range(0, 13, 2):
                def test(stage):
                    stage.live.played = notes(60)
                    first = stage.record(4.0, end=12.0, quiet=0.0, film=(1,))
                    stage.until("playing").run(1)
                    stage.live.played = []
                    stage.record(20.0) if action == "record" else stage.take(action, 0 if action == "redo" else first)
                    stage.run(at / 100)
                    stage.live.ask("/stagerig/panic", 1)
                    stage.run(.35)
                    self.assertFalse(stage.song.running)
                    starts = len(stage.live.starts)
                    stage.run(4)
                    self.assertEqual((stage.states[-1][1], len(stage.live.starts)), ("idle", starts))
                    self.assertEqual([(t["id"], t["on"]) for t in stage.takes], [(first, True)])
                    self.assertTidy(stage)
                with self.subTest(action, at=at):
                    self.both(test, delay=2)

    def test_a_panic_right_after_play_is_not_lost_while_live_starts(self):
        for at in range(7):
            stage = self.stage(ArrangementStage, delay=3)
            stage.tap("/stagerig/play", 4.0)
            stage.run(at / 100)
            self.assertFalse(stage.song.running)
            stage.live.ask("/stagerig/panic", 1)
            stage.run(2)
            self.assertFalse(stage.song.running, at)
            self.assertTidy(stage)

    def test_record_or_redo_right_after_a_panic_counts(self):
        """Both arrive together when Live didn't answer for a moment."""
        for action in ("record", "redo"):
            def test(stage):
                stage.live.played = notes(60)
                first = stage.record(4.0, end=12.0, quiet=0.0)
                stage.until("playing").run(1)
                stage.live.played = []
                stage.live.ask("/stagerig/panic", 1)
                number = stage.record(20.0) if action == "record" else stage.take("redo", 0)
                stage.until("recording").run(1)
                self.assertEqual([state[1] for state in stage.states if state[0] == number], ["countIn", "recording"])
                stage.take("stop")
                stage.run(2)
                self.assertEqual(stage.states[-1][:2], [number, "idle"] if action == "record" else [first, "review"])
                self.assertEqual(([(t["id"], t["on"]) for t in stage.takes], heard(stage)), ([(first, True)], {60}))
                self.assertTidy(stage)
            with self.subTest(action):
                self.both(test, delay=2)

    def test_a_panic_at_any_moment_after_the_stop_leaves_the_players_part_on_a_keyboard_that_was_not_played(self):
        for at in range(1, 26):
            stage = self.stage(ArrangementStage)
            stage.live.track("Voice", audio=True, armed=True)
            stage.live.clip(stage.keys, 0.0, 16.0, "mine", notes=[(1.0, 1.0, 50)])
            stage.live.played = []
            number = stage.record(0.0)
            stage.until("recording").run(1)
            stage.take("stop")
            stage.run(at / 100)
            stage.live.ask("/stagerig/panic", 1)
            stage.run(4)
            self.assertEqual((heard(stage), [take["id"] for take in stage.takes]), ({50}, [number]), at)
            self.assertTidy(stage)

    def test_a_panic_while_a_take_of_two_tracks_comes_back_never_leaves_it_on_one_of_them(self):
        came = set()

        def test(stage):
            stage.live.track("Voice", audio=True, armed=True)
            first = stage.play(3)
            older = stage.music()
            stage.play(2, 72, redo=True)
            newer = stage.music()
            stage.take("open", first)
            stage.run(at / 100)
            stage.live.ask("/stagerig/panic", 1)
            stage.run(4)
            came.add(stage.takes[-1]["on"])
            self.assertEqual((stage.music(), stage.states[-1][1]), (older if stage.takes[-1]["on"] else newer, "idle"))
            self.assertTidy(stage)
        for at in range(12):
            with self.subTest(at=at):
                self.both(test)
        self.assertEqual(came, {True, False})

    def test_a_tap_in_the_moment_when_the_song_stops_leaves_what_an_empty_recording_covers(self):
        for tap, at in itertools.product(("panic", "stop"), range(6)):
            with self.subTest(tap, at=at):
                stage = self.stage(ArrangementStage)
                stage.live.clip(stage.keys, 0.0, 8.0, "mine", notes=[(1.0, 1.0, 50)])
                stage.live.played = []
                stage.record(0.0)
                stage.until("recording").run(1)
                stage.song.record_mode = False
                stage.run(1)
                self.assertEqual(heard(stage), set())
                stage.song.stop_playing()
                stage.run(at / 100)
                if tap == "panic":
                    stage.live.ask("/stagerig/panic", 1)
                else:
                    stage.record(0.0)
                    stage.take("stop")
                stage.run(2)
                self.assertEqual((heard(stage), stage.states[-1][1]), ({50}, "idle"))
                self.assertTidy(stage)

    def test_a_panic_at_any_moment_after_the_stop_leaves_the_take_once(self):
        for at in range(1, 26):
            def test(stage):
                stage.live.played = notes(60)
                number = stage.record(0.0)
                stage.until("recording").run(1)
                stage.take("stop")
                stage.run(at / 100)
                stage.live.ask("/stagerig/panic", 1)
                stage.run(.3)
                self.assertFalse(stage.song.running)
                starts = len(stage.live.starts)
                stage.run(4)
                self.assertEqual(len(stage.live.starts), starts)
                self.assertEqual((stage.states[-1][1], [(t["id"], t["on"]) for t in stage.takes]), ("idle", [(number, True)]))
                self.assertEqual(heard(stage), {60})
                self.assertTidy(stage)
            with self.subTest(at=at):
                self.both(test, delay=2)


class TapsTests(BothViews):
    """Taps that come together or shortly after each other, because Live didn't answer for a moment."""

    def test_the_last_of_two_taps_is_what_happens(self):
        for one in ("open", "replay", "recapture"):
            for two in ("redo", "record", "keep"):
                for at in (0, 1, 2, 4, 6, 9):
                    def test(stage):
                        first = stage.film(4.0, 12.0)
                        stage.live.played = []
                        stage.take(one, *[first] * (one != "replay"))
                        stage.run(at / 100)
                        stage.states.clear()
                        number = stage.record(20.0) if two == "record" else stage.take(two, 0, 0)
                        stage.run(1)
                        if two != "keep":
                            self.assertEqual([state[:2] for state in stage.states if state[0] == number],
                                             [[number, "countIn"], [number, "recording"]])
                            stage.take("stop")
                            stage.run(2)
                        self.assertEqual(stage.states[-1][1], "review" if two == "redo" else "idle")
                        self.assertEqual(([(t["id"], t["on"]) for t in stage.takes], heard(stage)), ([(first, True)], {60}))
                        self.assertTidy(stage)
                    with self.subTest(one=one, two=two, at=at):
                        self.both(test, delay=2)

    def test_auto_write_touches_live_only_while_a_take_of_ours_is_recorded(self):
        def test(stage):
            def tapped():
                stage.take("auto", 0)
                stage.run(.1)
                self.assertTrue(stage.song.session_automation_record, stage.states[-1])
            tapped()
            stage.play(2)
            tapped()
            stage.take("replay")
            stage.until("playing").run(.1)
            tapped()
            stage.take("keep", 0, 0)
            stage.until("idle").run(1)
            stage.song.record(True)  # Whoever starts his recording in Live has set Live up for it himself.
            stage.until("recording").run(.1)
            tapped()
            stage.take("stop")
            stage.until("review").run(1)
            self.assertTidy(stage)
        self.both(test)

    def test_a_switch_of_auto_write_that_live_refuses_costs_the_player_nothing(self):
        for arm in (True, False):
            def test(stage):
                stage.song.session_automation_record, stage.live.played = arm, notes(60)
                stage.record(4.0, film=(0, int(not arm)))
                stage.until("recording").run(.3)
                with patch.object(stage.song, "put", side_effect=RuntimeError("Live says no")):
                    number = stage.take("auto", int(arm))
                    stage.run(.01)
                self.assertEqual(stage.answers[number], "Live couldn't complete that action. Check the track and try again.")
                stage.take("stop")
                stage.until("review").run(1)
                self.assertEqual(stage.song.session_automation_record, arm)
                stage.song.session_automation_record = True
                self.assertTidy(stage)
            with self.subTest(automation_arm=arm):
                self.both(test)

    def test_auto_write_after_the_stop_is_only_for_the_next_take(self):
        for at in range(0, 9):
            def test(stage):
                stage.live.played = notes(60)
                stage.record(4.0)
                stage.until("recording").run(1)
                stage.take("stop")
                stage.run(at / 100)
                stage.take("auto", 1)
                stage.until("review", 60).run(1)
                self.assertTidy(stage)
                stage.take("redo", 0)
                stage.until("recording").run(.1)
                self.assertTrue(stage.song.session_automation_record)
            with self.subTest(at=at):
                self.both(test, delay=2)


class DeletedTests(BothViews):
    @patch("stagerig_take.log")
    def test_a_track_that_the_player_deletes_takes_nothing_else_along(self, log):
        for when in ("silent", "recording", "playing", "review"):
            for redo in (False, True):
                def test(stage):
                    pad = stage.live.track("Pad", armed=True)
                    for track in (stage.keys, pad):
                        track.current_monitoring_state = 0
                    if redo:
                        stage.play(3, 50)
                    stage.live.played = notes(60)
                    number = stage.take("redo", 2) if redo else stage.record(0.0, bars=2)
                    if when == "silent":
                        stage.until("countIn").run(.5)
                    else:
                        stage.until("recording").run(1)
                    if when in ("playing", "review"):
                        stage.take("stop")
                        stage.until(when).run(.3)
                    stage.song.delete_track([t.name for t in stage.song.tracks].index("Pad"))
                    stage.run(.3)
                    if when in ("silent", "recording"):
                        stage.until("recording").run(1)
                        stage.take("stop")
                    stage.until("review").run(1)
                    self.assertEqual([(t["id"], t["on"]) for t in stage.takes][:1], [(number, True)])
                    self.assertEqual((heard(stage), stage.keys.current_monitoring_state), ({60}, 0))
                    self.assertTidy(stage)
                    if when == "review":
                        stage.take("replay")
                        stage.until("playing").until("review").run(1)
                        self.assertEqual(stage.states[-1][5], "")
                    stage.live.played = notes(72)
                    stage.take("redo", 0)
                    stage.until("recording").run(1)
                    stage.take("stop")
                    stage.until("review").run(1)
                    # A take with a part on the deleted track can't come back whole, so it leaves the list.
                    self.assertEqual([t["on"] for t in stage.takes], [True] + [False] * (when in ("silent", "recording")))
                    self.assertEqual(heard(stage), {72})
                    self.assertTidy(stage)
                    log.warning.assert_not_called()
                with self.subTest(when, redo=redo):
                    self.both(test)

    def test_a_stop_in_the_silent_bars_brings_back_what_is_left(self):
        def test(stage):
            pad = stage.live.track("Pad", armed=True)
            stage.play(3)
            stage.run(1)
            pad.arm = False
            stage.take("redo", 2)
            stage.until("countIn").run(.5)
            stage.song.delete_track(stage.song.tracks.index(pad))
            stage.run(.3)
            stage.take("stop")
            stage.until("review").run(1)
            self.assertEqual((stage.states[-1][5], heard(stage)), ("", {60}))
            self.assertTidy(stage)
        self.both(test)

    def test_a_scene_that_the_player_deletes_costs_only_what_was_in_it(self):
        for when in ("silent", "recording", "playing", "review"):
            for redo in (False, True):
                with self.subTest(when, redo=redo):
                    stage = self.stage(SessionStage)
                    if redo:
                        stage.play(3, 50)
                    stage.live.played = notes(60)
                    stage.take("redo", 2) if redo else stage.record(0.0, bars=2)
                    stage.until("countIn" if when == "silent" else "recording").run(1)
                    if when in ("playing", "review"):
                        stage.take("stop")
                        stage.until(when).run(.3)
                    stage.song.delete_scene(0)
                    stage.run(20)
                    if when == "silent":
                        self.assertEqual((stage.states[-1][1], stage.states[-1][5]),
                                         ("review" if redo else "idle", "Live didn't start recording."))
                    elif when == "recording":
                        self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("idle", "Nothing was recorded."))
                        self.assertFalse(stage.song.back_to_arranger)
                        stage.song.stop()  # The song played on, because the player only wanted to be rid of the clip.
                        stage.run(1)
                    self.assertTidy(stage)
                    if redo and when in ("silent", "recording"):
                        stage.take("open", stage.takes[0]["id"])  # Its copy is in another scene and comes into a slot.
                        stage.until("playing").until("review").run(1)
                        self.assertEqual((heard(stage), stage.part.busy()), ({50}, False))
                    stage.live.played = notes(72)
                    number = stage.record(0.0)
                    stage.until("recording").run(1)
                    stage.take("stop")
                    stage.until("review").run(1)
                    self.assertEqual((stage.takes[0]["id"], stage.takes[0]["on"]), (number, True))
                    self.assertIn(72, heard(stage))
                    self.assertTidy(stage)

    def test_without_the_track_with_the_copies_nothing_else_is_lost(self):
        for played, restart in ((72, False), (0, False), (0, True)):
            def test(stage):
                stage.play(3)
                stage.live.played = notes(played) if played else []
                stage.take("redo", 0)
                stage.until("recording").run(.5)
                stage.song.delete_track([t.name for t in stage.song.tracks].index("Third Hand kept"))
                stage.restart() if restart else stage.run(.5)
                stage.take("stop")
                stage.run(4)
                self.assertEqual((stage.states[-1][1], stage.states[-1][5]),
                                 ("review", "") if played else ("idle", "Nothing was recorded."))
                if played:
                    self.assertEqual([t["on"] for t in stage.takes], [True])  # The take before is nowhere any more.
                    self.assertEqual(heard(stage), {72})
                self.assertTidy(stage)
            with self.subTest(played=played, restart=restart):
                self.both(test)


if __name__ == "__main__":
    unittest.main()
