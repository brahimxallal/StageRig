"""What happens inside Live, played through on a stand-in for Live with a clock of its own."""

import itertools
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import cover
from server import osc_decode
import stagerig_bridge
import stagerig_songs
from tests.fake_live import LIVE_11, FakeLive

PLAYED = [(b, 0.5, 60) for b in range(0, 400)]  # The player plays on every beat.


class Stage:
    """Live with the bridge in it, and Third Hand, which asks for the state once a second."""

    LIVE = FakeLive

    def __init__(self, test, notes=PLAYED, **options):
        self.live = live = self.LIVE(**options)
        self.states, self.answers, self.clips, self.number = [], {}, [], 0
        self.sounds = {}
        live.played = list(notes)
        clock = patch.object(time, "perf_counter", lambda: live.now)
        network = patch.object(stagerig_bridge.socket, "socket", lambda *_: self)
        for patcher in (clock, network, patch.dict(sys.modules, Live=live.module)):
            patcher.start()
            test.addCleanup(patcher.stop)
        live.receive = self.receive
        self.keys = live.track("Keys", armed=True)
        self.song = live.song
        stagerig_bridge.attach(live.manager)
        self.asked = live.now - 2
        self.run(.03)

    def setblocking(self, on):
        pass

    def close(self):
        pass

    def sendto(self, data, to):
        assert to == ("127.0.0.1", 11001), to
        self.receive(*osc_decode(data), "push")

    def receive(self, address, args, way):
        args = list(args)
        if address == "/stagerig/stat_take":
            # Repeated reports differ in the time to wait only.
            if not self.states or self.states[-1][:4] + self.states[-1][5:] != args[1:5] + args[6:]:
                self.states.append(args[1:])
        elif address == "/stagerig/clips":
            self.clips.append(json.loads(args[1]))
        elif address == "/stagerig/sound":
            self.sounds[args[1]] = args[2] and json.loads(args[2])
        elif address in ("/stagerig/take", "/stagerig/locate", "/stagerig/play"):
            self.answers[args[1]] = args[0] or args[2]

    def tap(self, address, *args):
        self.number += 1
        self.live.ask(address, self.number, *args)
        return self.number

    def record(self, start=0.0, end=-1.0, limit=-1.0, quiet=2.0, bars=0, film=()):
        return self.tap("/stagerig/take", "record", start, end, limit, quiet, bars, *film)

    def sound(self, number):
        """What Third Hand hears about the sound of a take."""
        self.live.ask("/stagerig/sound", number)
        self.run(.05)
        return self.sounds.get(number)

    def ours(self):
        return [t for t in self.song.tracks if t.name == "Third Hand sound"]

    def take(self, action, *args):
        return self.tap("/stagerig/take", action, *args)

    def run(self, seconds=30.0, until=None):
        for _ in range(int(round(seconds * 100))):
            if self.live.now - self.asked >= 1:
                self.asked = self.live.now
                self.live.ask("/stagerig/stat*")
            self.live.run(.01)
            if until and until():
                return True
        return until is None

    def until(self, state, seconds=30.0):
        found = self.run(seconds, lambda: self.states and self.states[-1][1] == state)
        assert found, "%s never came: %s" % (state, self.states)
        return self

    def path(self):
        return [state[1] for state in self.states]


class StageCase(unittest.TestCase):
    def stage(self, **options):
        return Stage(self, **options)

    def assertTidy(self, stage):
        self.assertEqual(stage.live.errors, [])
        self.assertEqual(stage.live.misuse, [])
        self.assertFalse(stage.song.record_mode)
        self.assertFalse(stage.song.running)


class SoundTests(StageCase):
    """A filmed take also records what Live plays."""

    def filmed(self, stage, **more):
        return stage.record(64.0, end=72.0, quiet=0.0, bars=2, film=(1,), **more)

    def test_the_sound_of_a_filmed_take_is_found_and_its_track_goes_away(self):
        for options in (dict(), dict(delay=3, arms_new=False), dict(record_starts=False, count_in=1),
                        dict(resampling=("Ausgang",)), dict(warps=False),
                        dict(missing=LIVE_11, seek_moves_resume=True, record_starts=False)):
            with self.subTest(**options):
                stage = self.stage(**options)
                drums = stage.live.track("Drums", armed=True)
                number = self.filmed(stage)
                stage.until("recording", 40)
                sound, began = stage.ours()[0], stage.live.now
                self.assertEqual((sound.arm, sound.mute, sound.current_monitoring_state), (True, False, 2))
                self.assertEqual(sound.input_routing_type.category, "resampling")
                self.assertTrue(stage.keys.arm and drums.arm)
                stage.until("playing")
                self.assertEqual((sound.arm, sound.mute), (False, True))
                report = stage.sound(number)
                self.assertTrue(report["file"].startswith("C:/Set/Samples/Recorded/Third Hand sound"))
                self.assertAlmostEqual(report["start"], 64, delta=.1)
                self.assertEqual((report["tempo"], report["warped"]), (120, options.get("warps", True)))
                at = cover.line_up(report)
                # Beat 64 lies a little after the start of the file.
                self.assertAlmostEqual(at["began"] + .125, began, delta=.03)
                self.assertLess(at["unsure"], .002)
                self.assertEqual(len(stage.ours()), 1)  # Until Third Hand has the file.
                stage.until("review")
                self.assertNotIn(sound.arrangement_clips[-1], stage.live.heard)
                stage.live.ask("/stagerig/sound", number, 1)
                stage.run(.3)
                self.assertEqual((stage.ours(), stage.sound(number)), ([], ""))
                self.assertTrue(stage.keys.arm and drums.arm)
                self.assertTidy(stage)

    def test_the_played_notes_come_along_in_a_file_that_goes_away(self):
        stage = self.stage()
        number = self.filmed(stage)
        stage.until("playing", 40)
        report = stage.sound(number)
        path = Path(report["notes"])
        self.assertTrue(path.name.startswith("stagerig-notes-"))
        clip = stage.keys.arrangement_clips[0]
        played = [[clip.start_time + n.start_time, n.pitch] for n in clip.get_notes_extended(0, 128, 0, 999)]
        self.assertTrue(played)
        self.assertEqual([row[:2] for row in json.loads(path.read_text())], played)
        self.assertEqual(report["bar"], 4)
        facts = cover.line_up(report)
        # In seconds of the sound, which begins a little before beat 64. Two beats are one second.
        self.assertEqual([n[0] for n in facts["notes"]], [round((beat - report["start"]) / 2 + facts["notes"][0][0]
                         - (played[0][0] - report["start"]) / 2, 3) for beat, _ in played])
        self.assertEqual(facts["bars"][1] - facts["bars"][0], 2)
        stage.until("review")
        stage.live.ask("/stagerig/sound", number, 1)
        stage.run(.3)
        self.assertFalse(path.exists())

    def test_a_take_without_a_place_for_its_notes_still_has_its_sound(self):
        stage = self.stage()
        with patch("stagerig_sound.tempfile.mkstemp", side_effect=OSError):
            number = self.filmed(stage)
            stage.until("playing", 40)
        report = stage.sound(number)
        self.assertEqual((report["notes"], bool(report["file"])), ("", True))
        self.assertEqual(cover.line_up(report)["notes"], [])

    def test_a_take_that_is_not_filmed_leaves_the_set_alone(self):
        stage = self.stage()
        number = stage.record(64.0, end=72.0, quiet=0.0)
        stage.until("review", 40)
        self.assertEqual((len(stage.song.tracks), stage.sound(number)), (1, ""))
        stage.live.ask("/stagerig/soun*")
        stage.run(.05)
        self.assertEqual(stage.sounds[0], "")  # That is how Third Hand learns that this bridge can do it.

    def test_a_take_goes_on_without_sound(self):
        for options, why in ((dict(most_tracks=1), "Live has no room for another track."),
                             (dict(one_arm=True), "Live arms only one track at a time."),
                             (dict(resampling=()), "Live can't record its own output."),
                             (dict(missing=("Track.available_input_routing_types",)), "Live can't record its own output.")):
            with self.subTest(why=why, **options):
                stage = self.stage(**options)
                number = self.filmed(stage)
                stage.until("review", 40)
                self.assertEqual(stage.path(), ["idle", "countIn", "recording", "playing", "review"])
                self.assertEqual(stage.sound(number)["why"], why)
                self.assertEqual(len(stage.keys.arrangement_clips), 1)
                self.assertTrue(stage.keys.arm)
                stage.run(.3)
                self.assertEqual(stage.ours(), [])
                self.assertTidy(stage)

    def test_a_cancelled_count_in_and_an_empty_take_leave_no_track(self):
        stage = self.stage()
        self.filmed(stage)
        stage.until("countIn").run(1)
        self.assertEqual(len(stage.ours()), 1)
        stage.take("stop")
        stage.until("idle").run(.3)
        self.assertEqual((stage.ours(), stage.keys.arm), ([], True))
        stage = self.stage(notes=[])
        self.filmed(stage)
        stage.until("recording", 40).until("idle").run(.3)
        self.assertEqual(stage.states[-1][5], "Nothing was recorded.")
        self.assertEqual(stage.ours(), [])

    def test_a_redo_uses_the_track_again_and_the_first_sound_is_not_lost(self):
        stage = self.stage()
        first = self.filmed(stage)
        stage.until("review", 40)
        second = stage.take("redo", 2, 1)
        stage.until("recording", 40).until("review", 40)
        one, two = stage.sound(first), stage.sound(second)
        self.assertNotEqual(one["file"], two["file"])
        stage.live.ask("/stagerig/sound", first, 1)
        stage.run(.3)
        self.assertEqual(len(stage.ours()), 1)  # The second one still needs it.
        stage.live.ask("/stagerig/sound", second, 1)
        stage.run(.3)
        self.assertEqual(stage.ours(), [])

    def test_panic_during_a_filmed_take_keeps_its_sound(self):
        stage = self.stage()
        number = self.filmed(stage)
        stage.until("recording", 40).run(2)
        stage.live.ask("/stagerig/panic", 1)
        stage.until("idle").run(.3)
        self.assertIn("file", stage.sound(number))
        self.assertFalse(stage.ours()[0].arm)

    def test_what_the_player_puts_on_the_track_stays(self):
        stage = self.stage()
        number = self.filmed(stage)
        stage.until("review", 40)
        stage.live.clip(stage.ours()[0], 200.0, 208.0, "Guitar", "C:/Mine/guitar.wav")
        stage.live.ask("/stagerig/sound", number, 1)
        stage.run(.3)
        self.assertEqual(len(stage.ours()[0].arrangement_clips), 2)
        self.filmed(stage)  # So it is the player's now, and the next take makes one of its own.
        stage.until("recording", 40)
        self.assertEqual([t.arm for t in stage.ours()], [False, True])

    def test_the_tempo_may_change_and_long_takes_fit_into_one_packet(self):
        stage = self.stage()
        stage.song.tempos[40.0] = 90.0
        number = stage.record(0.0, end=60.0, quiet=0.0, film=(1,))
        stage.until("review", 80)
        self.assertEqual(stage.sound(number)["tempo"], -1)
        stage = self.stage()
        number = stage.record(0.0, end=1400.0, quiet=0.0, film=(1,))
        stage.until("recording").run(705)
        report = stage.sound(number)
        self.assertGreater(len(report["times"]), 80)
        self.assertLess(len(json.dumps(report)), 7800)


class BridgeTests(StageCase):
    def test_a_take_starts_at_its_place_whatever_live_is_set_to(self):
        """Also if Live stood somewhere else before, and its start marker at a third place."""
        options = itertools.product(range(4), (True, False), (0, 1, 2, 4), (True, False), (True, False))
        for delay, starts, count, plays, ends in options:
            with self.subTest(delay=delay, starts=starts, count=count, plays=plays, ends=ends):
                stage = self.stage(delay=delay, record_starts=starts, count_in=count, plays_while_counting=plays,
                                   stop_ends_record=ends)
                stage.song.place(28.0)
                stage.song.marker = 8.0
                stage.record(64.0, end=72.0, quiet=0.0, bars=2)
                stage.until("review", 40)
                self.assertEqual(stage.path(), ["idle", "countIn", "recording", "playing", "review"])
                clip = stage.keys.arrangement_clips[-1]
                self.assertAlmostEqual(clip.start_time, 64.0, delta=.1)
                self.assertAlmostEqual(clip.end_time, 72.0, delta=.2)
                self.assertIn(clip, stage.live.heard)
                counted = stage.states[1][4]
                self.assertAlmostEqual(counted, max(2, count) * 2.0, delta=.02)
                stage.take("keep", 0, 0)
                stage.until("idle").run(.3)
                self.assertAlmostEqual(stage.song.position, 64.0, places=3)
                self.assertAlmostEqual(stage.song.marker, 64.0, places=3)
                self.assertTidy(stage)

    def test_a_take_ends_when_the_player_is_done(self):
        for played, expected in ((range(0, 8), 10), (range(0, 14), 16), (range(0, 60), 24)):
            with self.subTest(played=played):
                stage = self.stage(notes=[(b, .5, 60) for b in played])
                stage.record(0.0, end=8.0, limit=24.0, quiet=1.0)
                stage.until("review", 60)
                # The meter holds the last note for a second, then comes the second of silence.
                self.assertAlmostEqual(stage.keys.arrangement_clips[-1].end_time, expected + 2 * (expected < 24), delta=1)
                self.assertLessEqual(stage.keys.arrangement_clips[-1].end_time, 24.0)

    def test_stop_plays_back_and_redo_keeps_the_first_take(self):
        stage = self.stage()
        stage.run(.1)
        stage.song.position = 16.0
        first = stage.record(-1.0, bars=1)
        stage.until("recording").run(3)
        stage.take("stop")
        stage.until("playing").run(.5)
        second = stage.take("redo", 1)
        stage.until("recording").run(2)
        self.assertEqual([s[0] for s in stage.states if s[1] == "recording"], [first, second])
        stage.take("stop")
        stage.until("review")
        self.assertEqual(stage.keys.arrangement_clips[0].start_time, 16.0)
        self.assertEqual(len(stage.keys.take_lanes), 2)
        self.assertTidy(stage)

    def test_redo_keeps_midi_even_when_lane_is_missing_or_has_different_notes(self):
        for missing in (True, False):
            with self.subTest(missing=missing):
                stage = self.stage()
                stage.record(0.0, end=8.0, quiet=0.0)
                stage.until("review")
                clip = stage.keys.arrangement_clips[0]
                clip.notes = [(1.0, .25, 70)]
                if missing:
                    stage.keys.take_lanes = []
                else:
                    stage.keys.take_lanes[0].arrangement_clips[0].notes = [(1.0, .25, 71)]
                stage.take("redo", 0)
                stage.until("recording").until("review")
                saved = [c for t in stage.song.tracks if t.name == "Third Hand kept" and t.mute
                         for c in t.arrangement_clips]
                self.assertEqual([c.notes for c in saved], [[(1.0, .25, 70)]])

    def test_a_cancelled_take_leaves_no_trace(self):
        for count, wait in itertools.product((0, 2), (0, .02, .5, 1.5)):
            with self.subTest(count=count, wait=wait):
                stage = self.stage(count_in=count)
                stage.song.position, stage.song.marker, stage.song.loop = 40.0, 32.0, True
                number = stage.record(0.0, bars=2)
                stage.run(wait or .01)
                stage.take("stop")
                stage.run(1)
                self.assertEqual(stage.states[-1][:2], [number, "idle"])
                self.assertEqual((stage.song.position, stage.song.marker), (40.0, 32.0))
                self.assertEqual(stage.keys.arrangement_clips, [])
                self.assertTrue(stage.song.loop)
                self.assertTidy(stage)

    def test_a_cancelled_redo_goes_back_to_the_first_take(self):
        for wait in (0, .05, 1.0):
            with self.subTest(wait=wait):
                stage = self.stage()
                first = stage.record(0.0)
                stage.until("recording").run(2)
                stage.take("stop")
                stage.until("review")
                again = stage.take("redo", 2)
                stage.run(wait or .01)
                stage.take("stop")
                stage.until("review").run(.5)
                self.assertEqual([s[:2] for s in stage.states[-2:]], [[again, "countIn"], [first, "review"]])
                stage.take("replay")
                stage.until("playing").until("review")
                self.assertEqual(len(stage.keys.arrangement_clips), 1)
                self.assertTidy(stage)

    def test_a_refused_take_says_why_and_changes_nothing(self):
        stage = self.stage()
        stage.keys.arm = False
        number = stage.record()
        stage.run(.1)
        self.assertEqual(stage.answers[number], "Arm a track before recording.")
        stage.keys.arm = True
        stage.song.begin(4.0)
        number = stage.record()
        stage.run(.5)
        self.assertEqual(stage.answers[number], "Stop playback first.")
        self.assertTrue(stage.song.running)
        self.assertEqual(stage.path(), ["idle"])

    def test_two_taps_in_one_moment_are_one_take(self):
        stage = self.stage()
        first, second = stage.record(bars=1), stage.record(bars=1)
        stage.until("recording").run(1)
        self.assertEqual(stage.answers[first], 1)
        self.assertEqual(stage.answers[second], "Third Hand is already recording.")
        stage.take("stop"), stage.take("stop")
        stage.until("review").run(1)
        self.assertEqual(stage.path(), ["idle", "countIn", "recording", "playing", "review"])

    def test_what_the_player_does_in_live_counts(self):
        def stop(song):
            song.stop()

        def record_off(song):
            song.record(False)

        for act, playing in ((stop, False), (record_off, True)):
            with self.subTest(act=act.__name__, when="recording"):
                stage = self.stage()
                stage.record(0.0)
                stage.until("recording").run(3)
                act(stage.song)
                stage.until("review").run(1)
                self.assertNotIn("playing", stage.path())  # Never start sound that nobody asked for.
                self.assertEqual(stage.song.running, playing)
                self.assertFalse(stage.song.record_mode)
            with self.subTest(act=act.__name__, when="counting in"):
                stage = self.stage(count_in=2)
                stage.record(0.0, bars=2)
                stage.until("countIn").run(1)
                act(stage.song)
                stage.until("idle").run(1)
                self.assertFalse(stage.song.record_mode)
        with self.subTest("a jump back while recording"):
            stage = self.stage()
            stage.record(0.0, end=8.0, quiet=0.0)
            stage.until("recording").run(2)
            stage.song.seek(0.0)
            stage.run(8)
            self.assertEqual((stage.states[-1][1], stage.states[-1][3]), ("recording", -1.0))

    def test_a_recording_started_in_live_is_followed(self):
        for before in ("idle", "review", "playing"):
            with self.subTest(before=before):
                stage = self.stage()
                if before != "idle":
                    stage.record(0.0)
                    stage.until("recording").run(4)
                    stage.take("stop")
                    stage.until(before).run(.2)
                stage.song.marker = 100.0
                stage.song.record(True)
                stage.run(2)
                self.assertEqual(stage.states[-1][:2], [0, "recording"])
                stage.take("stop")
                stage.until("review").run(1)
                self.assertEqual(stage.states[-1][:2], [0, "review"])
                self.assertFalse(stage.song.running)
                self.assertTidy(stage)

    def test_older_clips_are_copied_before_they_are_replaced(self):
        for audio in (False, True):
            with self.subTest(audio=audio):
                stage = self.stage()
                stage.keys.arm = not audio
                track = stage.live.track("Voice", audio=True, armed=True) if audio else stage.keys
                other = stage.live.track("Bass", armed=True)
                other.arm = False
                stage.live.clip(track, 0.0, 16.0, "old", "C:/old.wav")
                stage.live.clip(track, 32.0, 48.0, "later", "C:/later.wav")
                stage.record(4.0, end=8.0, limit=20.0, quiet=0.0)
                stage.until("review")
                stage.take("redo", 0)
                stage.until("recording").until("review").run(.5)
                kept = [t for t in stage.song.tracks if t.name == "Third Hand kept"]
                end = kept[1].arrangement_clips[0].end_time
                self.assertEqual([[(c.name, c.start_time, c.end_time) for c in t.arrangement_clips] for t in kept],
                                 [[("old", 0.0, 16.0)],  # Once, whole, and not what lies behind the take.
                                  # The first take, and the heard rest of the old clip, so that it can come back alone.
                                  [(track.name, 4.0, end), ("old", end, 16.0)]])
                self.assertTrue(kept[0].mute)
                self.assertEqual([t.name for t in stage.song.tracks if t.can_be_armed and t.arm], [track.name])
                self.assertTidy(stage)

    def test_copies_from_version_2_0_are_used_again(self):
        stage = self.stage()
        kept = stage.live.track("StageRig kept", armed=True)
        kept.arm = False
        stage.live.clip(stage.keys, 0.0, 16.0, "old")
        stage.record(4.0, end=8.0, quiet=0.0)
        stage.until("review").run(.5)
        self.assertEqual([c.name for c in kept.arrangement_clips], ["old"])
        self.assertEqual([t.name for t in stage.song.tracks], [stage.keys.name, "StageRig kept"])
        self.assertTidy(stage)

    def test_nothing_is_recorded_if_an_old_clip_cannot_be_kept(self):
        for options in ({"copies": "raise"}, {"copies": "silent"}, {"most_tracks": 1}):
            with self.subTest(**options):
                stage = self.stage(**options)
                old = stage.live.clip(stage.keys, 0.0, 16.0, "old")
                stage.record(0.0)
                stage.run(1)
                self.assertEqual(stage.states[-1][1:2] + stage.states[-1][5:],
                                 ["idle", "Couldn't keep a copy of the old clip on Keys. Nothing was recorded."])
                self.assertEqual(stage.keys.arrangement_clips, [old])
                self.assertEqual(len(stage.song.tracks), 1)
                self.assertTrue(stage.keys.arm)
                self.assertTidy(stage)

    def test_settings_come_back(self):
        stage = self.stage()
        stage.keys.current_monitoring_state = 0
        for name in ("loop", "punch_in", "arrangement_overdub"):
            setattr(stage.song, name, True)
        stage.record(0.0)
        stage.until("recording").run(20)
        self.assertGreater(stage.song.position, 17)  # The loop would have ended at 16.
        stage.take("stop")
        stage.until("playing").run(1)
        self.assertIn(stage.keys.arrangement_clips[-1], stage.live.heard)
        stage.until("review", 40)
        self.assertEqual([getattr(stage.song, n) for n in ("loop", "punch_in", "arrangement_overdub", "punch_out")],
                         [True, True, True, False])
        self.assertEqual(stage.keys.current_monitoring_state, 0)

    def test_nothing_played_is_no_take(self):
        stage = self.stage(notes=[])
        stage.record(8.0, end=12.0, quiet=0.0)
        stage.run(8)
        self.assertEqual(stage.states[-1][1], "idle")
        self.assertEqual(stage.states[-1][5], "Nothing was recorded.")
        self.assertEqual(stage.song.position, 8.0)

    def test_keep_goes_to_the_start_or_the_end_unless_the_player_moved(self):
        for after, moved, expected in ((0, None, 4.0), (1, None, 12.0), (1, 50.0, 50.0)):
            with self.subTest(after=after, moved=moved):
                stage = self.stage()
                stage.record(4.0, end=12.0, quiet=0.0)
                stage.until("review").run(.5)
                if moved:
                    stage.song.place(moved)
                stage.take("keep", 0, after)
                stage.until("idle").run(.3)
                self.assertAlmostEqual(stage.song.position, expected, delta=.2)

    def test_the_sync_guide_goes_to_the_start_of_the_take(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
            for there in (False, True):
                with self.subTest(there=there):
                    stage = self.stage()
                    stage.live.track("Voice", audio=True)
                    if there:
                        path = Path(folder) / "Music/Third Hand/StageRig-sync-48k.wav"
                        path.parent.mkdir(parents=True)
                        path.touch()
                    stage.record(4.0, end=8.0, quiet=0.0)
                    stage.until("playing").run(.2)
                    stage.take("keep", 1, 0)
                    stage.until("idle").run(1)
                    guides = [c.start_time for t in stage.song.tracks if t.name == "Third Hand sync"
                              for c in t.arrangement_clips]
                    self.assertEqual(guides, [4.0] * there)
                    self.assertEqual("sync guide" in stage.states[-1][5], not there)
                    self.assertTrue(stage.keys.arm)

    def test_rehearsal_obeys_end_and_restores_the_arrangement_loop(self):
        for repeat in (False, True):
            for delay in (1, 3):
                with self.subTest(repeat=repeat, delay=delay):
                    stage = self.stage(delay=delay)
                    song = stage.song
                    song.loop, song.loop_start, song.loop_end = True, 40., 48.
                    stage.tap("/stagerig/play", 8., 10., int(repeat), "")
                    stage.run(2)
                    self.assertEqual(song.running, repeat)
                    if repeat:
                        self.assertTrue(8 <= song.position < 10.1)
                        song.stop_playing()
                        stage.run(.3)
                    else:
                        self.assertAlmostEqual(song.position, 10, delta=.15)
                    self.assertEqual((song.loop, song.loop_start, song.loop_length), (True, 40., 8.))

    def test_rehearsal_respects_manual_changes(self):
        stage = self.stage()
        stage.tap("/stagerig/play", 8., 10., 1, "")
        stage.run(.4)
        stage.song.loop_length = 12
        stage.run(.5)
        stage.song.stop_playing()
        stage.run(.3)
        self.assertEqual(stage.song.loop_length, 12)

    def test_play_and_locate_agree_with_the_phone(self):
        for delay in range(4):
            with self.subTest(delay=delay):
                stage = self.stage(delay=delay)
                stage.song.place(28.0)
                stage.tap("/stagerig/locate", 64.0)
                stage.tap("/stagerig/play", -1.0)
                stage.run(1)
                self.assertAlmostEqual(stage.live.starts[-1][0], 64.0, places=3)
                self.assertFalse(stage.live.starts[-1][1])
                stage.tap("/stagerig/locate", 8.0)  # While Live plays, it plays on from there.
                stage.run(.5)
                self.assertLess(stage.song.position, 12)
                self.assertEqual(len(stage.live.starts), 1)

    def test_play_or_locate_after_a_take_keeps_it(self):
        for ask in (("/stagerig/locate", 100.0), ("/stagerig/play", 100.0)):
            for state in ("playing", "review"):
                with self.subTest(ask=ask, state=state):
                    stage = self.stage()
                    stage.record(4.0, end=12.0, quiet=0.0)
                    stage.until(state).run(.1)
                    number = stage.tap(*ask)
                    stage.run(1)
                    self.assertEqual(stage.answers[number], 1)
                    if state == "review" or ask[0].endswith("locate"):
                        self.assertEqual(stage.states[-1][1], "idle")
                        self.assertGreaterEqual(stage.song.position, 100.0)
        stage = self.stage()
        stage.record(0.0)
        stage.until("recording")
        number = stage.tap("/stagerig/locate", 100.0)
        stage.run(.5)
        self.assertEqual(stage.answers[number], "Stop the recording first.")

    def test_panic_ends_everything(self):
        for state in ("countIn", "recording", "playing", "review"):
            with self.subTest(state=state):
                stage = self.stage()
                stage.record(0.0, end=8.0, quiet=0.0, bars=1)
                stage.until(state).run(.3)
                stage.live.ask("/stagerig/panic", 1)
                stage.run(1)
                self.assertEqual(stage.states[-1][1], "idle")
                self.assertEqual(len(stage.live.manager.midi), 32)
                self.assertTidy(stage)

    def test_live_11_without_the_newer_functions(self):
        stage = self.stage(missing=LIVE_11, seek_moves_resume=True, record_starts=False)
        stage.song.place(28.0)
        stage.record(64.0, end=68.0, quiet=0.0)
        stage.until("review")
        self.assertAlmostEqual(stage.keys.arrangement_clips[-1].start_time, 64.0, delta=.1)
        self.assertTidy(stage)

    def test_a_wrong_start_is_stopped_at_once(self):
        # Live 11 can start somewhere else, and nothing tells us before.
        stage = self.stage(missing=LIVE_11, record_starts=False)
        stage.song.place(28.0)
        stage.record(64.0)
        stage.run(2)
        self.assertEqual(stage.states[-1][1], "idle")
        self.assertIn("another place", stage.states[-1][5])
        self.assertTidy(stage)

    def test_any_single_failure_inside_live_ends_tidy(self):
        """Whatever Live refuses, and whenever: recording ends up off, settings are back, and the take is not lost."""
        def play_through(stage):
            stage.live.clip(stage.keys, 0.0, 16.0, "old")
            stage.song.loop, stage.keys.current_monitoring_state = True, 0
            stage.run(.05)
            stage.live.touches = 0
            stage.record(0.0, end=4.0, quiet=0.0)
            stage.run(6.5)
            stage.take("keep", 0, 0)
            stage.run(1.5)

        stage = self.stage()
        play_through(stage)
        touches = stage.live.touches
        self.assertEqual(stage.path(), ["idle", "countIn", "recording", "playing", "review", "idle"])
        for late in (False, True):
            for at in list(range(1, 200)) + list(range(200, touches, 23)):
                stage = self.stage()
                stage.live.break_at, stage.live.break_late = at, late
                play_through(stage)
                with self.subTest(at=at, late=late, broke=stage.live.broke, path=stage.path()):
                    self.assertTidy(stage)
                    self.assertEqual(stage.states[-1][1], "idle")
                    self.assertTrue(stage.song.loop)
                    self.assertEqual(stage.keys.current_monitoring_state, 0)
                    self.assertTrue(stage.keys.arm)
                    if stage.live.broke[1] != "remove_tracks_listener" and "recording" in stage.path():
                        names = [c.name for t in stage.song.tracks for c in t.arrangement_clips]
                        self.assertIn("old", names)

    def test_another_set_ends_it_quietly(self):
        stage = self.stage()
        stage.record(0.0)
        stage.until("recording").run(1)
        stage.live.close_set()
        stage.run(3)
        self.assertEqual(stage.live.errors, [])
        self.assertEqual(stage.states[-1][1], "idle")

    def test_the_script_is_dropped_without_a_change_in_live(self):
        stage = self.stage()
        stage.live.ask("/stagerig/clips")
        stage.record(0.0)
        stage.until("recording").run(1)
        writes, calls = stage.live.writes, stage.live.calls
        stage.live.manager.disconnect()
        stage.run(1)
        self.assertEqual(stage.live.writes, writes)
        self.assertTrue(stage.song.running)
        watched = [w for thing in [stage.song] + stage.song.tracks for w in thing.watchers.values() if w]
        self.assertEqual(watched, [])
        self.assertGreater(stage.live.calls, calls)  # Only listeners were taken back.

    def test_clips_tell_songs_and_takes_apart(self):
        # Only a track that Third Hand brought in itself is a prepared song. A name proves nothing.
        owned = patch.object(stagerig_songs.Songs, "owns", lambda part, track: track.name == "Song")
        owned.start()
        self.addCleanup(owned.stop)
        stage = self.stage()
        backing = stage.live.track("Backing", audio=True)
        prepared = stage.live.track("Song", audio=True)
        stage.live.track("Third Hand song 1", audio=True)
        stage.live.track("Group", group=True)
        stage.live.clip(backing, 0.0, 64.0, "a", "C:/a.wav")
        stage.live.clip(backing, 64.0, 128.0, "b", "C:/b.wav").muted = True
        stage.live.clip(prepared, 0.0, 32.0, "c", "C:/c.wav")
        stage.live.ask("/stagerig/clips")
        stage.run(.5)
        self.assertEqual([[r[0], r[1], r[2], r[4]] for r in stage.clips[-1]["clips"]],
                         [[1, 0.0, 64.0, 0], [1, 64.0, 128.0, 2], [2, 0.0, 32.0, 4]])
        stage.record(200.0, end=204.0, quiet=0.0)
        stage.until("review").run(1)
        self.assertEqual([r[4] for r in stage.clips[-1]["clips"] if r[0] == 0], [1])
        self.assertTrue(json.loads(stage.song.data["stagerig_takes"]))
        count = len(stage.clips)
        stage.live.clip(backing, 300.0, 310.0, "d", "C:/d.wav")
        stage.run(1)
        self.assertEqual(len(stage.clips), count + 1)

    def test_a_big_set_stays_light(self):
        stage = self.stage()
        for number in range(39):
            track = stage.live.track("Track %d" % number, audio=True)
            for beat in range(26):
                stage.live.clip(track, beat * 8.0, beat * 8.0 + 8, "x" * 40, "C:/%d-%d.wav" % (number, beat))
        stage.live.ask("/stagerig/clips")
        stage.run(3)
        parts = [c for c in stage.clips if c["key"] == stage.clips[-1]["key"]]
        self.assertEqual(sum(len(p["clips"]) for p in parts), 39 * 26)
        self.assertEqual([p["part"] for p in parts], list(range(1, parts[0]["parts"] + 1)))
        self.assertLess(max(len(json.dumps(p)) for p in parts), 11000)
        stage.live.reads = 0
        stage.live.run(1)
        self.assertLess(stage.live.reads, 700)  # Waiting costs a handful of reads per step.

    def test_a_tap_is_heard_within_two_steps_and_strangers_are_not(self):
        stage = self.stage()
        self.assertEqual(stage.live.manager.osc_server.options[stagerig_bridge.socket.SO_RCVBUF], 1 << 20)
        number = stage.tap("/stagerig/locate", 4.0)
        stage.live.run(.02)
        self.assertIn(number, stage.answers)
        stage.live.ask("/stagerig/take", 99, "record", 0.0, -1.0, -1.0, 2.0, 0, sender="192.0.2.7")
        stage.run(1)
        self.assertNotIn(99, stage.answers)
        self.assertEqual(stage.path(), ["idle"])

    def test_without_a_timer_the_ticks_of_live_do_the_work(self):
        def no_timer(*_args, **_options):
            raise RuntimeError("no timer")

        with patch.object(FakeLive, "__init__", autospec=True, side_effect=FakeLive.__init__) as made:
            def init(live, **options):
                made.temp_original(live, **options)
                live.module.Base.Timer = no_timer
            made.temp_original = made.side_effect
            made.side_effect = init
            stage = self.stage()
        stage.record(0.0, end=4.0, quiet=0.0)
        stage.until("review", 60)
        self.assertAlmostEqual(stage.keys.arrangement_clips[-1].start_time, 0.0, delta=.1)


if __name__ == "__main__":
    unittest.main()
