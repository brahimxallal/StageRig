"""A filmed take that was changed in Live afterwards, and the new sound for its video."""

import itertools
import time
import unittest
from unittest.mock import patch

import cover
from test_bridge import StageCase
from test_takes import TakeStage, notes
from tests.fake_live import LIVE_11, Device, Mixer


class FilmStage(TakeStage):
    def __init__(self, test, **options):
        self.day = 1.7e9
        clock = patch.object(time, "time", lambda: self.day + self.live.now)
        clock.start()
        test.addCleanup(clock.stop)
        super().__init__(test, **options)
        self.keys.mixer_device = Mixer(self.live, 2)
        self.keys.devices = [Device(self.live, "Piano", controls=10)]

    def film(self, start=8.0, end=16.0, pitch=60, redo=False):
        """A filmed take from the first note to the review, and Third Hand has its sound."""
        self.live.played = notes(pitch)
        number = self.take("redo", 0, 1) if redo else self.record(start, end=end, limit=end, quiet=0.0, film=(1,))
        self.until("recording").until("review", 60).run(1)
        self.first = self.sound(number)
        self.live.ask("/stagerig/sound", number, 1)
        self.run(2)
        return number

    def edited(self, number):
        return next(bool(t.get("edited")) for t in self.takes if t["id"] == number)

    def again(self, number, until="review"):
        self.states.clear()
        self.take("recapture", number)
        self.until("playing", 20)
        return self.until(until, 60).run(.1) and self


class FilmCase(StageCase):
    def stage(self, **options):
        stage = FilmStage(self, **options)
        stage.song.return_tracks = [stage.live.track(name, audio=True) for name in ("Reverb", "Delay")]
        for track in stage.song.return_tracks:
            track.mixer_device = Mixer(stage.live, 2)
        stage.song.tracks = [stage.keys]
        return stage


def turn(control, value):
    control.put("value", value)


class EditedTests(FilmCase):
    def test_what_the_player_changes_marks_a_filmed_take_until_it_is_as_before(self):
        def set_notes(clip, played):
            clip.notes = played
            clip.changed("notes")

        def trim(clip, end):
            clip.end_time = end
            clip.track.changed("arrangement_clips")

        def mute(clip, off):
            clip.muted = off
            clip.changed("muted")

        for name, change, back in (
                ("notes", lambda s, c: set_notes(c, c.notes[1:]), lambda s, c, old: set_notes(c, old[0])),
                ("length", lambda s, c: trim(c, 12.0), lambda s, c, old: trim(c, old[1])),
                ("off", lambda s, c: mute(c, True), lambda s, c, old: mute(c, False)),
                ("volume", lambda s, c: turn(s.keys.mixer_device.volume, .4),
                 lambda s, c, old: turn(s.keys.mixer_device.volume, .85)),
                ("send", lambda s, c: turn(s.keys.mixer_device.sends[1], .4),
                 lambda s, c, old: turn(s.keys.mixer_device.sends[1], 0.0)),
                ("macro", lambda s, c: turn(s.keys.devices[0].parameters[8], 64),
                 lambda s, c, old: turn(s.keys.devices[0].parameters[8], 0))):
            with self.subTest(name):
                stage = self.stage()
                stage.run(5)
                idle = stage.live.reads
                stage.run(5)
                idle = stage.live.reads - idle
                number = stage.film()
                stage.take("keep", 0, 0)
                stage.run(2)
                clip, reads = stage.keys.arrangement_clips[0], stage.live.reads
                old = list(clip.notes), clip.end_time
                stage.run(5)
                self.assertLess(stage.live.reads - reads, idle * 1.1)  # Nobody asks again and again.
                self.assertFalse(stage.edited(number))
                change(stage, clip)
                stage.run(.3)
                self.assertFalse(stage.edited(number))  # The player may still be at it.
                stage.run(1)
                self.assertTrue(stage.edited(number))
                back(stage, clip, old)
                stage.run(1)
                self.assertFalse(stage.edited(number))
                self.assertTidy(stage)

    def test_only_the_controls_that_a_phone_shows_count(self):
        """Those of the instrument, without one those of a rack, else those of the first device that isn't ours."""
        class Rack(Device):
            READ, visible_macro_count = Device.READ + ("visible_macro_count",), 4

        pitch, arp, echo, piano = ("Third Hand Pitch", 4), ("Arp", 4), ("Echo", 2), ("Piano", 1)
        for devices, shown in ((((*pitch, 0), (*arp, 0), ("Rack", 2, 1), (*piano, 0)),
                                [("Piano", 1), ("Piano", 5), ("Piano", 8)]),
                               (((*pitch, 0), (*echo, 0), ("Rack", 2, 1)), [("Rack", 1)]),
                               (((*pitch, 0), ("StageRig Pitch", 4, 0), (*echo, 0), (*arp, 0)),
                                [("Echo", 1), ("Echo", 5), ("Echo", 8)]),
                               (((*pitch, 0),), [])):
            with self.subTest(shown=shown):
                stage = self.stage()
                stage.keys.devices = [(Rack if chains else Device)(stage.live, name, 10, kind, bool(chains))
                                      for name, kind, chains in devices]
                number, marked = stage.film(), []
                for device in stage.keys.devices:
                    for place in (1, 5, 8, 9):
                        turn(device.parameters[place], 64)
                        stage.run(1)
                        marked += [(device.name, place)] * stage.edited(number)
                        turn(device.parameters[place], 0)
                        stage.run(1)
                self.assertEqual(marked, shown)

    def test_a_clip_that_was_deleted_or_moved_marks_its_take(self):
        for move in (False, True):
            with self.subTest(move=move):
                stage = self.stage()
                number = stage.film()
                clip = stage.keys.arrangement_clips[0]
                if move:
                    clip.start_time, clip.end_time = 40.0, 48.0
                    stage.keys.changed("arrangement_clips")
                else:
                    stage.keys.delete_clip(clip)
                stage.run(1)
                self.assertTrue(stage.edited(number))
                self.assertTidy(stage)
                stage.film(pitch=72)  # The next one is recorded in its place all the same.
                self.assertEqual((stage.states[-1][5], stage.takes[0]["name"]), ("", "Take 2"))

    def test_the_song_belongs_to_the_take(self):
        stage = self.stage()
        song, off = stage.live.track("Song", audio=True), stage.live.track("Song", audio=True)
        off.mute = True
        stage.part.owns, stage.part.song_file = lambda track: track.name == "Song", lambda: "a.wav"
        number = stage.film()
        turn(off.mixer_device.volume, .5)
        stage.run(1)
        self.assertFalse(stage.edited(number))
        turn(song.mixer_device.volume, .5)
        stage.run(1)
        self.assertTrue(stage.edited(number))

    def test_what_third_hand_does_itself_is_no_edit(self):
        stage, song = self.stage(), ["a.wav"]
        stage.part.song_file = lambda: song[0]
        first = stage.film()
        second = stage.film(pitch=72, redo=True)
        for step in (lambda: stage.take("replay"), lambda: stage.take("open", first), lambda: stage.take("open", second),
                     lambda: stage.take("delete", second), lambda: stage.take("undelete", second),
                     lambda: stage.take("keep", 0, 0),
                     lambda: stage.part.show("b.wav") or song.__setitem__(0, "b.wav"),
                     lambda: stage.part.show("a.wav") or song.__setitem__(0, "a.wav"),
                     lambda: stage.record(12.0, end=14.0, limit=14.0, quiet=0.0),   # over a part of it
                     lambda: stage.take("keep", 0, 0)):
            step()
            stage.run(8)
            self.assertEqual(stage.answers.get(stage.number, 1), 1)
            self.assertFalse(stage.edited(first) or stage.edited(second), stage.path())
        self.assertTidy(stage)

    def test_each_filmed_take_is_compared_with_its_own_video(self):
        for change in ("first", "second", "part"):  # part: a later recording covers a piece of the first one
            with self.subTest(change):
                stage = self.stage()
                pad, first = stage.live.track("Pad"), stage.film()
                pad.mixer_device = Mixer(stage.live, 2)
                stage.keys.arm, pad.arm = False, True
                second = stage.film(start=32.0, end=40.0)
                if change == "part":
                    stage.keys.arm, pad.arm = True, False
                    stage.record(10.0, end=12.0, limit=12.0, quiet=0.0)
                    stage.until("recording").until("review", 60).run(1)
                turn((stage.keys if change == "first" else pad).mixer_device.volume, .5)
                stage.run(1)
                self.assertEqual((stage.edited(first), stage.edited(second)), (change == "first", change != "first"))

    @patch("stagerig_take.log")
    def test_a_verse_and_a_chorus_on_the_same_track_are_both_watched(self, log):
        stage = self.stage()
        first, second = stage.film(), stage.film(start=32.0, end=40.0)
        self.assertFalse(stage.edited(first) or stage.edited(second))
        turn(stage.keys.mixer_device.volume, .5)
        stage.run(1)
        self.assertEqual((stage.edited(first), stage.edited(second)), (True, True))
        log.warning.assert_not_called()  # Live refuses a second listener of the same kind.

    @patch("stagerig_take.log")
    def test_a_take_is_not_called_edited_because_live_did_not_answer(self, log):
        stage = self.stage()
        number = stage.film()
        for at in range(110):
            turn(stage.keys.mixer_device.volume, .85)  # As it was.
            stage.run(.45)
            stage.live.break_at = stage.live.touches + at
            stage.run(1)
            self.assertFalse(stage.edited(number), stage.live.broke)
        self.assertIn("Third Hand can't tell what a take sounds like: %s", [call.args[0] for call in log.warning.call_args_list])

    def test_a_take_without_a_video_is_never_called_edited(self):
        stage = self.stage()
        number = stage.play(4)
        stage.run(1)
        (clip,) = stage.keys.arrangement_clips
        self.assertFalse([what for what, ears in clip.watchers.items() if ears])  # Nobody listens to it either.
        turn(stage.keys.mixer_device.volume, .3)
        stage.run(2)
        self.assertFalse(stage.edited(number))

    def test_a_change_during_playback_is_told_once_live_stands_still(self):
        stage = self.stage()
        number = stage.film()
        stage.take("keep", 0, 0)
        stage.tap("/stagerig/play", 0.0)
        stage.run(1)
        turn(stage.keys.mixer_device.volume, .3)
        stage.run(2)
        self.assertTrue(stage.song.running)
        self.assertFalse(stage.edited(number))  # Reading many notes could take Live a moment.
        stage.song.stop()
        stage.run(1)
        self.assertTrue(stage.edited(number))

    def test_a_change_right_before_the_next_tap_is_not_forgotten(self):
        stage = self.stage()
        number = stage.film()
        turn(stage.keys.mixer_device.volume, .3)
        stage.run(.05)
        stage.take("replay")
        stage.until("playing").until("review").run(1)
        self.assertTrue(stage.edited(number))

    def test_automation_of_the_take_is_no_change(self):
        stage = self.stage()
        volume = stage.keys.mixer_device.volume
        volume.automation_state = 1
        number = stage.film()
        volume.value = .2  # The lane goes on playing.
        volume.changed("value")
        stage.run(1)
        self.assertFalse(stage.edited(number))
        volume.put("value", .3)  # The player takes it over, and Live's button Re-Enable Automation lights up.
        stage.run(1)
        self.assertTrue(stage.edited(number))
        volume.re_enable_automation()
        stage.run(1)
        self.assertFalse(stage.edited(number))

    def test_a_look_at_a_take_that_is_as_before_writes_nothing_into_the_set(self):
        stage = self.stage()
        stage.film()
        stage.run(2)
        volume, before = stage.keys.mixer_device.volume, stage.live.calls
        with patch.object(stage.song, "set_data") as write:
            turn(volume, .3)
            stage.run(.1)
            turn(volume, .85)
            stage.run(2)
        self.assertGreater(stage.live.calls, before)  # It did look.
        write.assert_not_called()

    def test_nobody_listens_to_the_takes_while_live_records_or_when_the_script_was_dropped(self):
        stage = self.stage()
        stage.film()
        stage.take("keep", 0, 0)
        stage.run(2)
        (clip,) = stage.keys.arrangement_clips

        def listening():
            return [what for what, ears in clip.watchers.items() if ears]
        self.assertIn("notes", listening())
        stage.record(40.0)
        stage.until("recording").run(1)
        self.assertEqual(listening(), [])
        stage.take("stop")
        stage.until("review").run(2)
        self.assertIn("notes", listening())
        file, stage.part.song_file = stage.part.song_file, lambda: "another.wav"
        stage.run(1)
        self.assertEqual(listening(), [])
        stage.part.song_file = file
        stage.run(1)
        self.assertIn("notes", listening())
        stage.live.manager.disconnect()
        self.assertEqual(listening(), [])

    def test_an_edited_take_is_still_found_also_after_a_restart(self):
        for filmed in (True, False):
            for restart in (True, False):
                with self.subTest(filmed=filmed, restart=restart):
                    stage = self.stage()
                    number = stage.film() if filmed else stage.play(4)
                    clip = stage.keys.arrangement_clips[0]
                    stage.take("keep", 0, 0)
                    stage.run(1)
                    if restart:
                        stage.live.manager.disconnect()
                    clip.notes = edited = [(clip.start_time + 1, .5, 40)]
                    clip.changed("notes")
                    if restart:
                        stage.restart()
                    stage.run(2)
                    self.assertEqual(stage.edited(number), filmed)
                    stage.states.clear()
                    stage.take("open", number)
                    stage.until("playing").until("review").run(.1)
                    self.assertEqual([c.notes for c in stage.keys.arrangement_clips], [edited])
                    stage.take("delete", number)
                    stage.run(.5)
                    self.assertTrue(clip.muted)
                    stage.take("undelete", number)
                    stage.run(1)
                    self.assertFalse(clip.muted)
                    self.assertTidy(stage)


class RecaptureTests(FilmCase):
    def test_the_take_is_played_once_from_start_to_end_and_only_our_tracks_record(self):
        for options in (dict(), dict(count_in=2), dict(delay=3, arms_new=False, record_starts=False),
                        dict(missing=LIVE_11, seek_moves_resume=True, record_starts=False, count_in=1), dict(link=True),
                        dict(warps=False)):
            with self.subTest(**options):
                stage = self.stage(**options)
                voice = stage.live.track("Voice", audio=True, armed=True)
                stage.keys.current_monitoring_state = 0
                number = stage.film()
                first, before = stage.first, stage.heard()
                turn(stage.keys.mixer_device.volume, .5)
                stage.run(1)
                self.assertTrue(stage.edited(number))
                starts, free = len(stage.live.starts), []
                stage.states.clear()
                stage.take("recapture", number)
                self.assertTrue(stage.run(20, lambda: free.append(not stage.keys.arm and not stage.part.busy())
                                          or stage.song.running and not stage.song.is_counting_in))
                self.assertFalse(any(free))  # Nobody else changes the tracks while those of the player are disarmed.
                self.assertEqual((stage.states[-1][1], [t.name for t in stage.song.tracks if t.arm]),
                                 ("playing", ["Third Hand sound"] + ["Third Hand part"] * 2))
                self.assertTrue(stage.part.busy())
                self.assertFalse(stage.song.session_automation_record)  # Nothing is written into the lanes of the player.
                stage.until("review", 60).run(.05)
                self.assertFalse(stage.part.busy())
                self.assertEqual(stage.live.starts[starts:], [(8.0, True)])
                self.assertEqual(stage.heard(), before)
                self.assertEqual((stage.keys.arm, voice.arm, stage.song.session_automation_record), (True, True, True))
                again = stage.sound(number)
                self.assertNotEqual(again["file"], first["file"])
                self.assertAlmostEqual(again["start"], 8, delta=.1)
                self.assertAlmostEqual(again["end"], 16, delta=.1)
                self.assertEqual([p["name"] for p in stage.parts(number)], ["Keys", "Voice"])
                # The camera filmed the first pass, so the new sound lies where the first one lay.
                old, new = cover.line_up(first), cover.line_up(again)
                self.assertAlmostEqual(old["began"], new["began"], delta=.02)
                self.assertFalse(stage.edited(number))
                stage.live.ask("/stagerig/sound", number, 1)
                stage.run(1)
                self.assertEqual([t.name for t in stage.song.tracks], ["Keys", "Voice"])
                self.assertTidy(stage)

    def test_a_recapture_that_ends_early_leaves_the_old_sound_and_says_why(self):
        for stop, how in ((True, "take"), (False, "live"), (False, "record"), (False, "keep"), (False, "delete")):
            with self.subTest(how):
                stage = self.stage()
                number = stage.film()
                turn(stage.keys.mixer_device.volume, .5)
                stage.run(1)
                stage.states.clear()
                stage.take("recapture", number)
                stage.until("playing", 20).run(1.5)
                if how == "take":
                    stage.take("stop")
                elif how == "live":
                    stage.song.stop()
                elif how == "keep":
                    stage.take("keep", 0, 0)
                elif how == "delete":
                    stage.keys.delete_clip(stage.keys.arrangement_clips[0])  # In Live, and it plays on.
                else:
                    stage.song.record(False)  # Live plays on.
                stage.run(5)
                self.assertEqual(stage.sound(number).get("why"), "The take was stopped before its end.")
                self.assertEqual([state[5] for state in stage.states if state[5]], [])
                self.assertTrue(stage.edited(number))
                self.assertFalse(stage.part.busy())
                stage.song.stop() if stage.song.running else None
                stage.run(1)
                self.assertTrue(stage.keys.arm)
                self.assertEqual([t.name for t in stage.song.tracks], ["Keys"])
                self.assertTidy(stage)

    def test_the_new_file_is_read_when_live_has_finished_it(self):
        stage = self.stage()
        number = stage.film()
        stage.again(number, until="playing")
        (track,) = stage.ours()
        stage.finish_late(track.writing, track, "record_ends", end_time=9.0)
        busy = set()
        stage.run(60, lambda: stage.states[-1][1] == "review" or busy.add(stage.part.busy()))
        self.assertEqual(busy, {True})  # Until then nobody else may change the set.
        stage.run(.1)
        self.assertAlmostEqual(stage.sound(number)["end"], 16, delta=.1)

    def test_without_room_for_our_track_nothing_is_played(self):
        stage = self.stage(most_tracks=2)
        number = stage.film()
        stage.live.track("Pad")
        starts = len(stage.live.starts)
        stage.states.clear()
        stage.take("recapture", number)
        stage.until("review")
        self.assertEqual(stage.sound(number), {"now": stage.sounds[number]["now"], "why": "Live has no room for another track."})
        self.assertEqual(len(stage.live.starts), starts)
        self.assertTrue(stage.keys.arm)

    def test_a_track_that_push_has_armed_does_not_record_over_the_take(self):
        stage = self.stage()
        number = stage.film()
        stage.keys.arm, stage.keys.implicit_arm = False, True
        before = stage.heard()
        stage.again(number)
        self.assertEqual(stage.heard(), before)
        self.assertEqual((stage.keys.arm, stage.keys.implicit_arm), (False, True))
        self.assertIn("file", stage.sound(number))
        other = stage.record(24.0, end=28.0, quiet=0.0, film=(1,))
        stage.until("recording").until("review")
        before, file = stage.heard(), stage.sound(other)["file"]
        put = stage.keys.put
        stage.keys.put = lambda name, value: None if name == "implicit_arm" else put(name, value)  # Push arms it again.
        starts = len(stage.live.starts)
        stage.states.clear()
        stage.take("recapture", number)
        stage.until("review")
        self.assertEqual(stage.sound(number)["why"], "Disarm the tracks in Live, then try again.")
        self.assertEqual((len(stage.live.starts), stage.heard()), (starts, before))
        self.assertEqual(stage.sound(other)["file"], file)  # Third Hand hasn't fetched that one yet.

    def test_the_sound_fits_the_video_also_after_the_pc_was_restarted(self):
        stage = self.stage()
        number = stage.film()
        filmed = stage.day + cover.line_up(stage.first)["began"]
        stage.live.now, stage.day = 50.0, stage.day + stage.live.now + 5000  # The clock starts anew with the PC.
        stage.asked = stage.live.now - 2
        stage.restart()
        stage.again(number)
        self.assertAlmostEqual(stage.day + cover.line_up(stage.sound(number))["began"], filmed, delta=.02)

    def test_a_time_of_day_that_was_only_put_right_changes_nothing(self):
        stage = self.stage()
        number = stage.film()
        stage.day += 3
        stage.again(number)
        times = stage.sound(number)["times"]
        self.assertTrue(times)
        self.assertEqual([row for row in times if row not in stage.first["times"]], [])

    def test_the_sound_of_the_first_pass_is_not_taken_for_the_new_one(self):
        """Third Hand was closed before it had the first one, so the script still has the report about it."""
        stage = self.stage()
        stage.live.played = notes(60)
        number = stage.record(8.0, end=16.0, limit=16.0, quiet=0.0, film=(1,))
        stage.until("review", 60)
        first = stage.sound(number)["file"]
        stage.states.clear()
        stage.take("recapture", number)
        answers = []
        while not stage.states or stage.states[-1][1] != "review":
            answers.append(stage.sound(number))
        self.assertEqual([answer for answer in answers if answer], [])
        self.assertNotEqual(stage.sound(number)["file"], first)

    def test_an_armed_track_that_is_no_part_of_the_take_may_be_deleted_while_it_is_prepared(self):
        for armed in ("arm", "implicit_arm"):  # By the player, or by a Push that has it selected
            for at in (.01, .1, .2):
                with self.subTest(armed, at=at):
                    stage = self.stage()
                    number, pad = stage.film(), stage.live.track("Pad")
                    setattr(pad, armed, True)
                    stage.take("recapture", number)
                    stage.run(at)
                    stage.song.delete_track(1)
                    stage.until("playing", 20).until("review").run(.1)
                    self.assertEqual((stage.states[-1][5], stage.keys.arm), ("", True))
                    self.assertNotIn(stage.sound(number).get("file"), (None, stage.first["file"]))

    def test_a_take_that_was_never_filmed_is_refused(self):
        stage = self.stage()
        number = stage.take("recapture", stage.play(2))
        stage.run(.1)
        self.assertIn("no place for a new sound", str(stage.answers[number]))

    def test_a_restart_of_the_script_gives_back_what_was_armed(self):
        for writes in (True, False):
            with self.subTest(automation_arm=writes):
                stage = self.stage()
                stage.song.session_automation_record = writes
                number = stage.film()
                before = stage.heard()
                stage.states.clear()
                stage.take("recapture", number)
                stage.until("playing", 20).run(1)
                stage.restart()
                stage.run(3)
                self.assertEqual((stage.song.running, stage.song.record_mode, stage.keys.arm), (False, False, True))
                self.assertEqual(stage.song.session_automation_record, writes)
                self.assertEqual([t.name for t in stage.song.tracks], ["Keys"])
                self.assertEqual(stage.heard(), before)
                self.assertEqual(stage.states[-1][1], "idle")
                self.assertFalse(stage.song.data.get("stagerig_held"))

    def test_a_restart_while_a_recapture_is_prepared_leaves_no_track_behind(self):
        for at, writes in itertools.product(range(1, 24), (True, False)):
            with self.subTest(at=at, automation_arm=writes):
                stage = self.stage()
                stage.song.session_automation_record = writes
                stage.take("recapture", stage.film())
                stage.run(at / 100)
                stage.restart()
                stage.run(1)
                self.assertEqual([(t.name, t.arm) for t in stage.song.tracks], [("Keys", True)])
                self.assertFalse(stage.song.running or stage.song.data.get("stagerig_held"))

    @patch("stagerig_take.log")
    def test_any_single_failure_leaves_the_take_as_it_was(self, _log):
        def story(stage):
            number = stage.film()
            start = stage.live.touches
            stage.take("recapture", number)
            return number, start

        whole = self.stage()
        _, start = story(whole)
        before = whole.heard()
        whole.run(14)
        self.assertEqual(whole.states[-1][1], "review")
        steps = list(range(start + 1, start + 300, 3)) + list(range(start + 300, whole.live.touches, 47))
        for late in (False, True):
            for at in steps:
                with self.subTest(at=at - start, late=late):
                    stage = self.stage()
                    story(stage)
                    stage.live.break_at, stage.live.break_late = at, late
                    stage.run(15)
                    heard = stage.heard()
                    if stage.live.broke[1] == "mute":  # Live refused to silence a track of ours. It goes with its file.
                        heard = {name: clips for name, clips in heard.items() if not name.startswith("Third Hand ")}
                    self.assertEqual(heard, before, stage.live.broke)
                    self.assertFalse(stage.song.running or stage.song.record_mode)
                    self.assertTrue(stage.keys.arm, stage.live.broke)
                    self.assertFalse(stage.part.busy())
                    self.assertIn(stage.states[-1][1], ("idle", "review"))


if __name__ == "__main__":
    unittest.main()
