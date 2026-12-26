"""What Live's API asks for: Automation Arm, touch, overridden lanes, Undo, deleting, inputs, Live 13, restarts."""
import json
import os
import unittest
from unittest.mock import patch

from tests import fake_live
from tests.fake_live import Clip, Device
from tests.test_bridge import Stage
from tests.test_follow import Set
from tests.test_songs_in_live import Switching


class Phone(Stage):
    """A stage that also has the picture of the mixer, as Third Hand sees it."""

    faults = Set.faults

    def __init__(self, test, **options):
        self.all, self.wishes = [], 100
        super().__init__(test, **options)
        test.addCleanup(lambda: test.assertEqual(self.faults()[0], 0, self.faults()[1]))
        self.look()

    def receive(self, address, args, way):
        self.all.append((address, tuple(args)))
        super().receive(address, args, way)

    def look(self):
        self.live.ask("/stagerig/set")
        self.run(.3)

    def picture(self):
        packets = [json.loads(args[1]) for address, args in self.all if address == "/stagerig/set"]
        newest = [p for p in packets if p["key"] == packets[-1]["key"]]
        self.instance = newest[-1]["i"]
        return [track for part in newest for track in part["tracks"]]

    def control(self, name, what="volume", nth=0):
        return [t["c"][what][0] for t in self.picture() if t["name"] == name][nth]

    def wish(self, address, **content):
        self.wishes += 1
        self.picture()
        self.live.ask(address, self.wishes, json.dumps({"i": self.instance, **content}))
        self.run(.02)
        return self.reply(address)

    def reply(self, address):
        return next((a for where, a in reversed(self.all) if where == address and a[1] == self.wishes), None)

    def put(self, control, *values, touch=None):
        """A finger on a fader. touch: True lands with the first value, False leaves with the last one."""
        for value in values or (None,):
            more = {} if touch is None else {"t": {str(control): int(touch)}}
            self.wish("/stagerig/put", v=[] if value is None else [[control, value]], **more)

    def facts(self):
        return [args for address, args in self.all if address == "/stagerig/stat_follow"][-1]


class ApiCase(unittest.TestCase):
    def phone(self, **options):
        return Phone(self, **options)

    def recording(self, stage, *film):
        stage.record(0.0, quiet=2.0, film=film)
        stage.until("recording", 20)


class AutomationTests(ApiCase):
    def test_a_static_mix_leaves_no_lane(self):
        for arm in (True, False):
            with self.subTest(arm=arm):
                stage = self.phone()
                stage.song.session_automation_record = arm
                volume = stage.keys.mixer_device.volume
                self.recording(stage)
                stage.put(stage.control("Keys"), .5, .4)
                stage.run(.5)
                self.assertEqual((volume.value, volume.lane, volume.automation_state), (.4, [], 0))
                stage.take("stop")
                stage.run(6)
                self.assertEqual(stage.song.session_automation_record, arm)
                self.assertEqual(stage.live.errors, [])

    def test_auto_write_records_the_moves_also_when_the_button_was_off(self):
        stage = self.phone()
        stage.song.session_automation_record = False
        volume = stage.keys.mixer_device.volume
        self.recording(stage, 0, 1)
        stage.put(stage.control("Keys"), .5, .4)
        self.assertEqual([value for _, value in volume.lane], [.5, .4])
        stage.take("stop")
        stage.run(6)
        self.assertFalse(stage.song.session_automation_record)

    def test_auto_write_switched_in_mid_take(self):
        for arm in (True, False):
            with self.subTest(arm=arm):
                stage = self.phone()
                stage.song.session_automation_record = arm
                volume = stage.keys.mixer_device.volume
                self.recording(stage)
                for number, (on, value) in enumerate(((0, .7), (1, .6), (0, .5), (1, .4))):
                    stage.take("auto", on)
                    stage.run(.1)
                    # Whoever guards the mix reads here what the player has set, and whether a take holds that off now.
                    held = [row[2:] for row in stage.part.held if row[1] == "session_automation_record"]
                    self.assertEqual(held, [(arm, on == 1)] if arm or number else [])
                    stage.put(stage.control("Keys"), value)
                    stage.run(.1)
                self.assertEqual([value for _, value in volume.lane], [.6, .4])
                stage.take("stop")
                stage.run(6)
                self.assertEqual(stage.song.session_automation_record, arm)

    def test_a_request_that_says_nothing_about_auto_write_leaves_it_as_it_is(self):
        stage = self.phone()
        volume = stage.keys.mixer_device.volume
        stage.take("auto", 1)
        for film, written in ((), 1), ((0, 0), 0):
            with self.subTest(film=film):
                volume.lane = []
                self.recording(stage, *film)
                stage.put(stage.control("Keys"), .4 + written / 10)
                stage.run(.1)
                self.assertEqual(len(volume.lane), written)
                stage.take("stop")
                stage.run(6)

    def test_a_take_does_not_start_while_live_ignores_the_button(self):
        stage = self.phone()
        song = stage.song
        put = song.put
        song.put = lambda name, value: None if name == "session_automation_record" else put(name, value)
        stage.record(0.0)
        stage.run(3)
        self.assertEqual(stage.states[-1][1], "idle")
        self.assertIn("Automation Arm", stage.states[-1][-1])
        self.assertEqual(stage.keys.arrangement_clips, [])

    def test_a_move_switches_a_lane_off_and_a_tap_brings_it_back(self):
        stage = self.phone()
        volume = stage.keys.mixer_device.volume
        volume.automation_state = 1
        control = stage.control("Keys")
        stage.put(control, .85)               # The value it already has
        stage.run(.2)
        self.assertEqual((volume.automation_state, stage.facts()[12]), (1, 0))
        stage.put(control, .5)
        stage.run(.1)
        self.assertEqual((volume.automation_state, stage.facts()[12]), (2, 1))
        self.assertEqual(stage.wish("/stagerig/reenable")[0], 1)
        stage.run(.1)
        self.assertEqual((volume.automation_state, stage.facts()[12]), (1, 0))

    def test_what_one_move_did_is_told_also_when_others_came_with_it(self):
        stage = self.phone()
        stage.keys.mixer_device.volume.automation_state = 1
        moves = [[stage.control("Keys"), .5], [stage.control("Keys", "mute"), 1]]
        self.assertEqual(stage.wish("/stagerig/put", v=moves), (1, stage.wishes, "lane"))


class TouchTests(ApiCase):
    def test_a_touch_begins_before_the_first_value_and_ends_after_the_last(self):
        stage = self.phone()
        stage.take("auto", 1)
        volume, control = stage.keys.mixer_device.volume, stage.control("Keys")
        order, put = [], volume.put
        volume.put = lambda name, value: (order.append(value), put(name, value))
        volume.begin_gesture, volume.end_gesture = (lambda: order.append("down")), (lambda: order.append("up"))
        stage.put(control, .5, touch=True)
        stage.put(control, .4)
        stage.put(control, .3, touch=False)
        self.assertEqual(order, ["down", .5, .4, .3, "up"])

    def test_a_tap_that_comes_in_one_piece_is_a_whole_touch(self):
        """The finger had left again before Third Hand could send anything, so only its end is told."""
        stage = self.phone()
        stage.take("auto", 1)
        volume = stage.keys.mixer_device.volume
        stage.put(stage.control("Keys"), .5, touch=False)
        self.assertEqual((volume.value, volume.gestures), (.5, [True, False]))

    def test_a_lost_finger_lets_go_and_a_still_one_holds(self):
        stage = self.phone()
        stage.take("auto", 1)
        volume, control = stage.keys.mixer_device.volume, stage.control("Keys")
        stage.put(control, .5, touch=True)
        for _ in range(5):
            stage.run(1)
            stage.put(control, touch=True)    # The phone repeats that the finger is still there.
        self.assertEqual(volume.gestures, [True])
        stage.run(3)
        self.assertEqual(volume.gestures, [True, False])

    def test_every_other_end_also_lets_go(self):
        for end, wait in ("script", 0), ("track", 0), ("track", 2.47):  # The last one is lost just as its track goes.
            with self.subTest(end=end, wait=wait):
                stage = self.phone()
                stage.take("auto", 1)
                bass = stage.live.track("Bass")
                stage.song.changed("tracks")
                stage.look()
                volume = bass.mixer_device.volume
                stage.put(stage.control("Bass"), .5, touch=True)
                stage.run(wait)
                if end == "script":
                    stage.live.manager.disconnect()
                    self.assertEqual(volume.gestures, [True, False])
                else:
                    stage.song.delete_track(1)
                    stage.run(4)
                self.assertEqual(stage.live.errors, [])

    def test_a_switch_and_a_grey_control_have_no_touch(self):
        stage = self.phone()
        stage.take("auto", 1)
        volume = stage.keys.mixer_device.volume
        volume.is_enabled = False
        stage.put(stage.control("Keys"), touch=True)
        stage.put(stage.control("Keys", "mute"), 1, touch=True)
        stage.put(stage.control("Keys", "mute"), touch=False)
        self.assertEqual((volume.gestures, stage.keys.mute), ([], True))
        self.assertEqual(stage.live.errors, [])


class UndoTests(ApiCase):
    def test_every_move_of_a_fader_is_one_step(self):
        stage = self.phone()
        control = stage.control("Keys")
        stage.run(1)
        stage.song.undo, stage.song.step_open = (), False
        stage.put(control, .5, .4, .3)
        stage.run(1)
        stage.put(control, .4, .5)
        stage.run(1)
        self.assertEqual(stage.song.undo, (3, 2))

    def test_a_deleted_track_is_a_step_of_its_own(self):
        stage = self.phone()
        stage.live.track("Bass")
        stage.song.changed("tracks")
        stage.look()
        stage.song.undo, stage.song.step_open = (), False
        stage.put(stage.control("Keys"), .5)
        stage.wish("/stagerig/remove", id=stage.control("Bass"), name="Bass")
        stage.put(stage.control("Keys"), .6)
        self.assertEqual(stage.song.undo, (1, 1, 1))

    @patch.object(fake_live, "COUNTED", fake_live.COUNTED | {("writes", "loop"), ("writes", "current_monitoring_state")})
    def test_every_step_that_comes_without_a_tap_is_told(self):
        """The phone offers to undo a deleted track only while nothing else lies on top of it in Live's Undo. No track can
        be deleted while a take is busy, so only what comes after that counts."""
        for theirs in (True, False):
            stage, told, unasked, numbers = self.phone(), [], [], []
            stage.part.stepped = lambda: told.append(stage.song.undo)
            stage.song.loop, stage.keys.current_monitoring_state = theirs, 0 if theirs else 1

            def look():
                """Which steps came in this moment, although the take wasn't busy when it began?"""
                if stage.song.undo != look.undo and not look.busy:
                    unasked.append(stage.song.undo)
                look.undo, look.busy = stage.song.undo, stage.part.busy()
            look.undo, look.busy = stage.song.undo, True
            for action, played in (("record", 1), ("redo", 1), ("redo", 0), ("open", 0)):
                stage.live.played = [(beat, .5, 60) for beat in range(400 * played)]
                look.busy = True
                if action == "record":
                    self.recording(stage, 1)
                else:
                    stage.take(action, numbers[0] if action == "open" else 0)
                if action != "open":
                    stage.run(2, look)
                    look.busy = True
                    stage.take("stop")
                stage.run(9, look)
                numbers.append(stage.states[-1][0])
                self.assertEqual(stage.states[-1][1], "review")
                self.assertGreaterEqual(told[-1:], unasked[-1:])  # What was borrowed, and copies that nobody needs any more
                self.assertFalse(stage.song.step_open)
                look.busy = True
                stage.live.ask("/stagerig/sound", numbers[-1], 1)
                stage.run(2, look)
                self.assertGreaterEqual(told[-1:], unasked[-1:])  # The track with the sound
                self.assertFalse(stage.song.step_open)  # What the player does next is a step of its own.
            self.assertTrue(unasked)
            stage.take("replay")
            before = len(told)
            stage.until("playing").until("review").run(1)
            self.assertEqual(len(told) - before, theirs)  # Nothing was borrowed, so nothing was changed.
            before = len(told)
            stage.live.track("Bass")
            stage.keys.mixer_device.volume.put("value", .3)  # The first take was filmed, so somebody looks what has changed.
            stage.song.delete_track([t.name for t in stage.song.tracks].index("Bass"))
            stage.run(5)
            self.assertEqual((len(told), stage.live.errors), (before, []))


class BassCase(ApiCase):
    def setUp(self):
        self.stage = self.phone()
        self.bass = self.stage.live.track("Bass")
        self.stage.song.changed("tracks")
        self.stage.look()
        self.id = self.stage.control("Bass")

    def names(self):
        return [track.name for track in self.stage.song.tracks]

    def remove(self, name="Bass", **other):
        return self.stage.wish("/stagerig/remove", **{"id": self.id, "name": name, **other})


class LateTests(BassCase):
    """Third Hand asks for something before it has heard what has just changed in Live. The script checks it all again."""

    GONE = "The Live set just changed. Try again."
    OLDER = "Something else was changed in Live just now. Tap again if you still want to."

    def test_nothing_that_was_meant_for_another_set_is_done(self):
        """There, the same number belongs to something else."""
        stage = self.stage
        volume = stage.keys.mixer_device.volume
        volume.automation_state = 1
        stage.put(stage.control("Keys"), .5)
        for right in (False, True):
            for address, content in (("auto", dict(on=True)), ("reenable", {}), ("put", dict(v=[[stage.control("Keys"), .4]])),
                                     ("remove", dict(id=self.id, name="Bass"))):
                with self.subTest(address=address, right=right):
                    answer = stage.wish("/stagerig/" + address, i=stage.instance + (not right), **content)
                    self.assertEqual(answer[:2], (int(right), stage.wishes))
                    self.assertEqual(answer[2:], (self.GONE,) if not right else ("lane",) if address == "put" else ())
            stage.run(1)
            self.assertEqual((stage.facts()[7], volume.value, self.names()), (1, .4, ["Keys"]) if right else (0, .5, ["Keys", "Bass"]))

    def test_only_the_track_that_is_offered_comes_back(self):
        stage = self.stage
        self.remove()
        stage.run(.1)
        offer = stage.facts()[9]

        def undo(**other):
            answer = stage.wish("/stagerig/undo", **{"id": offer, **other})
            stage.run(.1)
            return answer or stage.reply("/stagerig/undo")
        for wrong, said in ((dict(id=offer + 1), self.OLDER), (dict(i=stage.instance + 1), self.GONE)):
            self.assertEqual((undo(**wrong), self.names()), ((0, stage.wishes, said), ["Keys"]))
        self.assertEqual((undo(), self.names()), ((1, stage.wishes, ""), ["Keys", "Bass"]))
        self.assertEqual((undo(), self.names()), ((0, stage.wishes, self.OLDER), ["Keys", "Bass"]))

    def test_no_track_comes_back_into_a_recording_that_has_just_begun(self):
        self.remove()
        self.stage.song.record_mode = True
        self.assertEqual(self.stage.wish("/stagerig/undo", id=self.stage.facts()[9]), (0, self.stage.wishes, "Stop the recording first."))
        self.stage.run(1)
        self.assertEqual(self.names(), ["Keys"])

    def test_a_track_that_goes_takes_its_listeners_along(self):
        def listeners():
            self.stage.run(1.1)
            return self.stage.facts()[3]
        with_bass = listeners()
        self.remove()
        without = listeners()
        self.assertTrue(0 < without < with_bass, (without, with_bass))
        self.stage.live.track("Bass")
        self.stage.song.changed("tracks")
        self.assertEqual(listeners(), with_bass)

    def test_an_undo_in_live_and_one_on_the_phone_take_back_one_step(self):
        stage = self.stage
        stage.put(stage.control("Keys"), .5)
        self.remove()
        stage.run(2)
        stage.song.take_back()
        stage.live.run(.01)
        self.assertEqual(self.names(), ["Keys", "Bass"])
        self.assertEqual(stage.wish("/stagerig/undo", id=stage.facts()[9]), (0, stage.wishes, self.OLDER))
        stage.run(1)
        self.assertEqual(stage.keys.mixer_device.volume.value, .5)


class RemoveTests(BassCase):
    def test_the_right_track_goes_wherever_it_was_moved(self):
        song = self.stage.song
        song.tracks = [self.stage.live.track("Pad"), self.bass, song.tracks[0]]  # No report from Live yet
        self.assertEqual(self.remove()[0], 1)
        self.assertEqual(self.names(), ["Pad", "Keys"])
        for number in (self.id, 9999):
            self.assertEqual(self.remove(id=number), (0, self.stage.wishes, "The Live set just changed. Try again."))
        self.assertEqual(self.names(), ["Pad", "Keys"])

    def test_a_track_that_live_keeps_is_not_offered_again(self):
        self.stage.song.delete_track = lambda index: None
        self.assertEqual(self.remove()[2], "Live didn't delete the track.")
        self.stage.run(1.1)
        self.assertEqual(self.stage.facts()[9:11], (0, ""))

    def test_not_under_another_name_and_not_the_last_one(self):
        self.bass.name = "Solo"
        self.assertEqual(self.remove()[0], 0)
        self.stage.song.tracks = [self.bass]
        self.assertIn("at least one track", self.remove("Solo")[2])
        self.assertTrue(self.bass.alive)

    def test_not_during_a_take_or_a_recording_in_live(self):
        self.stage.record(8.0, bars=1)
        for state in ("countIn", "recording"):
            self.stage.until(state)
            self.assertEqual(self.remove()[2], "Stop the recording first.", state)
        self.stage.take("stop")
        self.assertEqual((self.remove()[2:], self.stage.song.record_mode), (("Stop the recording first.",), False))  # It is put away.
        self.stage.run(6)
        self.stage.song.record_mode = True
        self.assertEqual(self.remove()[2], "Stop the recording first.")
        self.stage.song.record_mode = False
        self.assertEqual(self.remove()[0], 1)


class InputTests(ApiCase):
    def sources(self, stage):
        """The tracks that ours listen to."""
        return [t.input_routing_type.attached_object for t in stage.song.tracks if t.name == "Third Hand part"]

    def test_the_source_counts_and_not_its_name(self):
        stage = self.phone()
        one, two = (stage.live.track("Bass", armed=armed) for armed in (False, True))
        for track in (one, two):
            track.devices.append(Device(stage.live, "Analog"))
        stage.live.clip(one, 0.0, 200.0, "bass")
        stage.keys.arm = False
        self.recording(stage, 1)
        self.assertEqual(self.sources(stage), [one, two])

    def test_our_tracks_are_not_on_the_phone(self):
        stage = self.phone()
        self.recording(stage, 1)
        self.assertEqual(len(stage.song.tracks), 3)
        stage.look()
        self.assertEqual([track["name"] for track in stage.picture() if track["role"] == "private"],
                         ["Third Hand sound", "Third Hand part"])


class RestartTests(ApiCase):
    def test_what_was_borrowed_comes_back_after_a_restart_in_mid_take(self):
        for theirs in (True, False):          # False: nothing had to be borrowed.
            with self.subTest(theirs=theirs):
                stage = self.phone()
                song = stage.song
                song.loop = song.session_automation_record = theirs
                self.recording(stage, 1)
                number = stage.states[-1][0]
                self.assertFalse(song.loop)
                stage.restart()
                self.assertTrue(song.record_mode)     # The music goes on.
                stage.take("stop")
                stage.run(6)
                self.assertEqual((song.loop, song.session_automation_record, song.record_mode), (theirs, theirs, False))
                self.assertIn("file", stage.sound(number))
                stage.live.ask("/stagerig/sound", number, 1)
                stage.run(1)
                self.assertEqual([track.name for track in song.tracks], ["Keys"])
                self.assertEqual(len(stage.keys.arrangement_clips), 1)
                self.assertFalse(song.data.get("stagerig_held"))
                self.assertEqual(stage.live.errors, [])

    def test_a_restart_during_the_count_in(self):
        stage = self.phone(count_in=2)
        stage.song.loop = True
        number = stage.record(8.0, bars=2, film=(1,))
        stage.until("countIn", 20)
        self.assertTrue(stage.run(5, lambda: stage.song.is_counting_in))
        stage.restart()
        stage.until("recording", 10)
        stage.take("stop")
        stage.run(6)
        self.assertEqual((stage.song.loop, stage.song.record_mode), (True, False))
        self.assertIn("file", stage.sound(number))
        stage.live.ask("/stagerig/sound", number, 1)
        stage.run(1)
        self.assertEqual([track.name for track in stage.song.tracks], ["Keys"])

    def test_a_note_that_is_not_of_this_run_of_live_or_not_readable_changes_nothing(self):
        for note, trouble in ((json.dumps({"pid": 1, "held": [["loop", True, False, None]]}), 0), ("[1, [2]]", 0), ("{", 0),
                              ("7", 0), (json.dumps({"pid": os.getpid(), "take": {"id": 5}, "held": 3}), 1)):
            with self.subTest(note), patch("stagerig_take.log") as log:
                stage = self.phone()
                stage.song.data["stagerig_held"] = note
                stage.restart()
                self.assertEqual([call.args[0] for call in log.warning.call_args_list],
                                 ["Third Hand couldn't take over from the script before it: %s"] * trouble)
                self.assertFalse(stage.song.loop)
                self.assertEqual((stage.states[-1][1], stage.live.errors), ("idle", []))
                self.recording(stage)
                stage.take("stop")
                stage.run(6)
                self.assertEqual((len(stage.keys.arrangement_clips), stage.live.errors), (1, []))


class LoopTests(ApiCase):
    def test_a_part_is_looped_wherever_the_players_own_loop_is(self):
        for start, end in ((0.0, 240.0), (200.0, 216.0), (96.0, 100.0)):
            with self.subTest(start=start, end=end):
                stage = self.phone()
                song = stage.song
                stage.live.clip(stage.keys, 0.0, 240.0)
                song.loop_start, song.loop_end = start, end
                for part in ((100.0, 132.0), (0.0, 160.0), (230.0, 240.0)):
                    stage.tap("/stagerig/play", part[0], part[1], 1, "")
                    self.assertTrue(stage.run(5, lambda: song.running), stage.states)
                    self.assertEqual((song.loop_start, song.loop_end, song.loop), part + (True,))
                    stage.run(.2)
                    song.stop()
                    stage.run(.5)
                    self.assertEqual((song.loop_start, song.loop_end, song.loop), (start, end, False))
                    song.place(0.0)


class StepTests(ApiCase):
    def add(self, live, track):
        track.arrangement_clips = track.arrangement_clips + [Clip(live, track, 0.0, 16.0, "Steps")]
        track.arrangement_clips[-1].midi_clip_type = 1

    def test_a_recording_over_a_step_clip_keeps_a_copy_of_it(self):
        stage = self.phone()
        self.add(stage.live, stage.keys)
        self.recording(stage)
        stage.take("stop")
        stage.run(6)
        kept = next(track for track in stage.song.tracks if track.name == "Third Hand kept")
        self.assertEqual([(c.name, c.midi_clip_type) for c in kept.arrangement_clips], [("Steps", 1)])
        self.assertEqual(stage.live.errors, [])

    def test_a_step_clip_that_comes_during_a_recording_is_not_a_part_of_the_take(self):
        stage = self.phone()
        beat = stage.live.track("Beat")
        self.recording(stage)
        self.add(stage.live, beat)
        stage.take("stop")
        stage.run(6)
        self.assertEqual((stage.states[-1][1], stage.states[-1][5]), ("review", ""))
        stage.take("delete", stage.states[-1][0])
        stage.run(1)
        self.assertEqual([clip.muted for track in (stage.keys, beat) for clip in track.arrangement_clips], [True, False])


class StepSongTests(Switching):
    def runTest(self):
        """A song is loaded next to a step clip: it counts as music of the player's and is asked about."""
        beat = self.stage.track("Beat")
        beat.arrangement_clips.append(Clip(self.stage, beat, 0.0, 16.0, "Steps"))
        beat.arrangement_clips[0].midi_clip_type = 1
        self.takes.notes = [dict(track="Beat", start=0.0, end=16.0, mark="0badf00d", song=self.version(1)["file"])]  # Lay there before.
        self.assertEqual(self.load(expected="other"), {"music": ["Beat"], "tempo": False})
        self.load(agree="other")


def load_tests(loader, tests, pattern):
    """Without the tests that StepSongTests inherits."""
    suite = unittest.TestSuite(loader.loadTestsFromTestCase(case) for case in list(globals().values())
                               if isinstance(case, type) and issubclass(case, ApiCase))
    suite.addTest(StepSongTests())
    return suite


if __name__ == "__main__":
    unittest.main()
