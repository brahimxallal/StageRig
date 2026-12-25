"""Transpose and octave through the real server and the real bridge, with a stand-in for Live."""

import json
import unittest
from unittest.mock import patch

from api import Refused
from tests.fake_live import Device, pitch
from tests.test_follow import Set, version_2_1


class ShiftTests(unittest.TestCase):
    def start(self, *tracks, missing=(), script=lambda live: None):
        """Tracks are (name, keyboard, armed, devices, …). A device is the name of an instrument, or made by pitch()."""
        self.live = live = Set(self)
        live.live.missing = frozenset(missing)
        script(live)
        for name, keyboard, armed, *devices in tracks:
            track = live.track(name, keyboard, armed=armed)
            track.devices = [Device(live.live, d, 1) if isinstance(d, str) else pitch(live.live, *d) for d in devices]
            live.song.tracks = [*live.song.tracks, track]
        live.song.changed("tracks")
        live.run(5)
        live.sent.clear()
        return live

    def band(self, **options):
        return self.start(("Piano", "Upper", True, "Grand"), ("Organ", "Upper", False, "B3"),
                          ("Bass", "Lower", True, "Finger"), ("Synth", "Lower", False, "Mono"), **options)

    def do(self, kind, **intent):
        self.live.do(kind, **intent)
        self.live.run(.2)

    def pad(self, index, **more):
        self.do("selectPatch", **self.live.meant(index), **more)

    def heard(self):
        """Semitones each track is shifted by all its Pitch effects."""
        return [sum(d.parameters[1].value for d in t.devices if d.class_name == "MidiPitcher") for t in self.live.song.tracks]

    def shown(self):
        state = self.live.rig.get_snapshot()
        return state["transpose"], [b["octave"] for b in state["buses"]]

    def asked(self):
        return [row for row in self.live.sent if row[0] == "/stagerig/shift"]

    def test_one_key_for_all_keyboards_and_an_octave_for_each(self):
        self.band()
        self.assertEqual(self.shown(), (0, [0, 0]))
        self.do("transpose", step=1)
        self.do("transpose", step=1)
        self.assertEqual(self.heard(), [2, 0, 2, 0])
        self.do("octave", bus="Lower", step=-1)
        self.assertEqual(self.heard(), [2, 0, -10, 0])
        self.assertEqual(self.shown(), (2, [0, -1]))
        self.assertEqual(self.live.song.tracks[2].devices[0].name, "Third Hand Pitch (key +2, octave -1)")
        self.do("transpose", reset=True)
        self.do("octave", bus="Lower", reset=True)
        self.assertEqual(self.heard(), [0, 0, 0, 0])
        self.assertEqual([len(t.devices) for t in self.live.song.tracks], [2, 1, 2, 1])
        self.assertEqual(self.live.live.errors, [])

    def test_every_tap_is_one_step_in_live_s_undo(self):
        live = self.band()
        self.do("transpose", step=1)
        live.run(1)
        live.song.undo, live.song.step_open = (), False
        live.do("setParam", **live.meant(0), param="volume", value=.5)
        live.run(.05)
        self.do("transpose", step=1)
        self.do("transpose", step=1)
        live.do("setParam", **live.meant(0), param="volume", value=.6)
        live.run(1)
        self.assertEqual(live.song.undo, (1, 4, 4, 1))  # Two keyboards, each with the knob and the name of its effect

    def test_quick_taps_add_up_and_old_answers_are_ignored(self):
        live = self.band()
        live.leave("/stagerig/stat*")  # Answered with the old value, after the taps.
        for _ in range(3):
            live.do("transpose", step=1)
        live.live.run(.02)
        self.assertEqual(self.shown()[0], 3)
        live.run(2)
        self.assertEqual((self.shown()[0], self.heard()), (3, [3, 0, 3, 0]))

    def test_new_sound_is_in_tune_before_it_is_armed(self):
        live = self.band()
        self.do("transpose", step=-1)
        self.do("octave", bus="Upper", step=1)
        live.sent.clear()
        live.do("selectPatch", **live.meant(1))
        self.assertEqual([a for a, *_ in live.sent if a in ("/stagerig/shift", "/stagerig/put")], ["/stagerig/shift", "/stagerig/put"])
        live.run(.2)
        self.assertEqual(self.heard(), [11, 11, -1, 0])
        self.do("transpose", step=1)  # Earlier sounds follow, so going back needs no waiting.
        self.assertEqual(self.heard(), [12, 12, 0, 0])

    def test_a_sound_is_in_tune_however_it_is_turned_on(self):
        for turn_on in (lambda live: live.do("setParam", **live.meant(1), param="arm", value=True),
                        lambda live: live.do("recallSnapshot", armedNames=["Organ"])):
            live = self.band()
            self.do("transpose", step=1)
            live.sent.clear()
            turn_on(live)
            self.assertEqual([a for a, *_ in live.sent if a in ("/stagerig/shift", "/stagerig/put")], ["/stagerig/shift", "/stagerig/put"])

    def test_a_sound_that_goes_off_or_gets_louder_needs_no_effect(self):
        live = self.band()
        self.do("transpose", step=1)
        live.sent.clear()
        live.do("setParam", **live.meant(1), param="arm", value=False)
        live.do("setParam", **live.meant(1), param="volume", value=.5)
        self.assertEqual(self.asked(), [])

    def test_only_an_answer_about_the_tracks_that_are_shown_counts(self):
        live = self.band()
        picture = live.rig.picture
        piano = picture.controls[0, "arm"]

        def told(instance, *rows):
            live.rig.performance.reset()
            live.rig.performance.receive("/stagerig/stat_shift", [1, json.dumps({"i": instance, "v": rows})])
            return live.rig.performance.transpose
        self.assertEqual(told(picture.instance, [piano, 5, 0]), 5)
        self.assertEqual(told(picture.instance, [999999, 7, 0], [piano, 5, 0]), 5)  # A track that no phone shows yet
        self.assertIsNone(told(picture.instance + 1, [piano, 5, 0]))                # A script that started since then
        with patch.object(picture, "complete", False):
            self.assertIsNone(told(picture.instance, [piano, 5, 0]))                # Not all of the tracks are known yet

    def test_the_sign_of_life_stays_small(self):
        """Key and octaves are in an answer of their own. Older apps read them from this one, which made it long in a big set."""
        live, sizes = self.band(), []
        self.do("transpose", step=1)
        arrive = live.arrive
        live.arrive = lambda address, args: (address == "/stagerig/status" and sizes.append(len(args)), arrive(address, args))
        live.run(3)
        self.assertEqual(sizes, [8] * 3)

    def test_sound_armed_in_live_follows_its_keyboard(self):
        live = self.band()
        self.do("transpose", step=1)
        live.song.tracks[3].put("arm", True)
        live.run(.1)  # Without waiting for a poll.
        self.assertEqual(self.heard(), [1, 0, 1, 1])

    def test_values_come_back_from_the_set(self):
        live = self.band()
        for _ in range(7):
            self.do("transpose", step=1)
        self.do("octave", bus="Lower", step=-1)
        live.open()  # Third Hand starts again.
        live.run(5)
        self.assertEqual(self.shown(), (7, [0, -1]))
        self.assertEqual(self.heard(), [7, 0, -5, 0])

    def test_an_effect_from_version_2_0_is_still_ours(self):
        live = self.start(("Lead", "Keys", True, (-10, "StageRig Pitch (key +2, octave -1)"), "Saw"))
        old = live.song.tracks[0].devices[0]
        self.assertEqual(self.shown(), (2, [-1]))
        track = live.rig.get_snapshot()["tracks"][0]
        self.assertEqual(track["devices"][track["primary_device"]], "Saw")
        self.do("transpose", step=1)
        self.assertEqual((self.heard(), len(live.song.tracks[0].devices)), ([-9], 2))
        self.assertEqual(old.name, "Third Hand Pitch (key +3, octave -1)")

    def test_knob_turned_far_in_live_is_brought_into_range(self):
        live = self.start(("Lead", "Keys", True, (100, "Third Hand Pitch"), "Saw"))
        self.assertEqual((self.shown(), self.heard()), ((4, [4]), [52]))
        self.assertEqual(live.rig.performance.error, "")

    def test_player_effects_are_never_touched(self):
        live = self.start(("Lead", "Keys", True, (7, "Fifths"), (-5,), "Saw"), ("Pad", "Keys", True, (0,), "Strings"))
        (own, second, _), (spare, _) = [t.devices for t in live.song.tracks]
        self.do("transpose", step=1)
        self.assertEqual((own.name, own.parameters[1].value, second.parameters[1].value), ("Fifths", 7, -5))
        self.assertEqual(self.heard(), [3, 1])
        self.assertEqual(len(live.song.tracks[1].devices), 2)  # The untouched Pitch at 0 is used.
        self.assertIs(live.song.tracks[1].devices[0], spare)

    def test_drums_keep_their_notes(self):
        live = Set(self)
        kit = live.track("Kit", "Pads", armed=True)
        kit.devices[0].can_have_drum_pads = True
        live.song.tracks = [kit, live.track("Keys", "Keys", armed=True)]
        live.song.changed("tracks")
        self.live = live.run(5)
        self.do("transpose", step=1)
        self.assertEqual(self.heard(), [0, 1])
        live.live.ask("/stagerig/shift", 1, 0, 5, 0)  # As the app of version 2.1 asks.
        live.live.run(.1)
        self.assertEqual(self.heard(), [0, 1])
        self.assertEqual([b["drums"] for b in live.rig.get_snapshot()["buses"]], [True, False])

    def test_older_live_changes_all_or_none_and_says_what_is_missing(self):
        live = self.start(("Keys", "Upper", True, (0,), "EP"), ("Bass", "Lower", True, "Sub"), missing=["Track.insert_device"])
        self.do("transpose", step=1)
        live.run(1)
        state = live.rig.get_snapshot()
        self.assertEqual((self.heard(), state["transpose"]), ([0, 0], 0))
        self.assertIn("start of Bass", state["performance_error"])
        bass = live.song.tracks[1]
        bass.devices = [pitch(live.live), *bass.devices]
        bass.changed("devices")
        live.run(1)
        self.do("transpose", step=1)
        self.assertEqual((self.heard(), self.shown()[0]), ([1, 1], 1))

    def test_a_refused_change_is_not_repeated_every_second(self):
        live = self.start(("Keys", "Keys", True, (0,), "EP"), ("Lead", "Keys", False, "Saw"), missing=["Track.insert_device"])
        self.do("transpose", step=1)
        self.pad(1)
        self.assertIn("start of Lead", live.rig.performance.error)
        live.run(1)
        self.assertEqual(self.shown()[0], 1)
        live.sent.clear()
        live.run(5)
        self.assertEqual(self.asked(), [])
        live.do("setParam", **live.meant(1), param="arm", value=True)  # Now the player has changed something.
        self.assertEqual(len(self.asked()), 1)

    def test_failure_halfway_rolls_back(self):
        live = self.band()

        def broken(*_):
            raise RuntimeError
        live.song.tracks[2].insert_device = broken
        self.do("transpose", step=1)
        live.run(1)
        self.assertEqual(self.heard(), [0, 0, 0, 0])
        self.assertEqual([len(t.devices) for t in live.song.tracks], [1, 1, 1, 1])
        self.assertEqual(self.shown()[0], 0)
        live.survived = 1

    def test_saved_sounds_keep_their_racks_when_a_new_effect_moves_them(self):
        live = self.start(("EP", "Keys", False, "Rack"), ("Pad", "Keys", True, "Warm"))
        self.do("transpose", step=1)
        macro = {"rack": "Rack", "name": "Rack 1", "param": 1, "value": 90}
        for _ in range(2):  # The second time the rack sits behind the new effect.
            live.song.tracks[0].devices[-1].parameters[1].put("value", 10.0)
            self.do("recallSnapshot", armedNames=["EP"], levels={"EP": {"macros": [macro]}})
            self.assertEqual(live.song.tracks[0].devices[-1].parameters[1].value, 90)
            self.assertEqual(self.heard(), [1, 1])
            self.assertEqual([t.arm for t in live.song.tracks], [True, False])
            self.assertEqual(live.rig.performance.error, "")
            self.pad(1)

    def test_parameters_show_the_instrument_not_the_pitch_effect(self):
        live = self.start(("Lead", "Keys", True, (3,), "Saw"), ("Bass", "Keys", True, "Sub"))
        self.do("transpose", step=1)
        self.assertEqual([t["devices"][t["primary_device"]] for t in live.rig.get_snapshot()["tracks"]], ["Saw", "Sub"])

    def test_limits_and_bad_requests(self):
        self.band()
        for _ in range(14):
            self.do("transpose", step=1)
        for _ in range(6):
            self.do("octave", bus="Upper", step=1)
        self.assertEqual((self.shown(), self.heard()), ((11, [4, 0]), [59, 0, 11, 0]))
        for bad in ({"step": 5}, {"step": True}, {"value": 3}, {}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.do("transpose", **bad)
        with self.assertRaisesRegex(ValueError, "no longer"):
            self.do("octave", bus="Gone", step=1)

    def test_no_answer_from_live_is_reported(self):
        live = self.band()
        live.lost = 1.0
        live.do("transpose", step=1)
        live.lost = 0.0
        live.run(4)
        self.assertIn("didn't confirm", live.rig.performance.error)
        live.run(1)
        self.assertEqual((self.shown()[0], self.heard()), (0, [0, 0, 0, 0]))

    def test_an_answer_to_an_earlier_tap_confirms_no_later_one(self):
        live = self.band()
        live.do("transpose", step=1)  # The answer to this one is still on its way when the next one gets lost.
        live.lost = 1.0
        live.do("transpose", step=1)
        live.lost = 0.0
        live.run(4)
        self.assertIn("didn't confirm", live.rig.performance.error)

    def test_live_may_take_a_moment_to_confirm_a_key(self):
        live = self.band()
        live.do("transpose", step=1)
        live.rig.performance.poll()  # The second is over before Live has answered.
        self.assertEqual((live.rig.performance.error, live.rig.performance.transpose), ("", 1))

    def test_a_tap_waits_until_live_has_told_its_keys(self):
        for lost, sentence, retry in (("/stagerig/status", "Close Ableton Live and open it again, then try once more", 2),
                                      ("/stagerig/stat_shift", "Still reading your Live set", 1),
                                      ("/stagerig/stat_follow", "Still reading your Live set", 1)):
            live = Set(self, ["Piano"])
            live.arrive = lambda address, args, arrive=live.arrive: None if address == lost else arrive(address, args)
            live.run(3)
            for kind, more in (("transpose", {}), ("octave", {"bus": "Upper"})):
                with self.subTest(lost, kind=kind), self.assertRaisesRegex(Refused, sentence) as caught:
                    live.do(kind, step=1, **more)
                error = caught.exception
                self.assertEqual((error.code, error.status, error.retry), ("waiting_for_live", 503, retry))
            if live.rig.picture:
                live.do("selectPatch", **live.meant(0))  # A sound can go on meanwhile, just as it is.
                self.assertNotIn("/stagerig/shift", [address for address, *_ in live.sent])

    # --- A track may move at any moment ---

    def test_the_key_reaches_the_tracks_that_were_meant(self):
        """Something moved in Live, and Third Hand doesn't know it yet."""
        for change in ("move", "insert", "delete", "swap"):
            with self.subTest(change=change):
                live = self.band()
                piano, organ, bass, synth = live.song.tracks
                live.song.tracks = {"move": [organ, piano, bass, synth], "insert": [live.track("New"), piano, organ, bass, synth],
                                    "delete": [organ, bass, synth], "swap": [bass, organ, piano, synth]}[change]
                piano.alive = change != "delete"
                live.song.changed("tracks")
                live.do("transpose", step=1)
                live.run(5)
                heard = dict(zip([t.name for t in live.song.tracks], self.heard()))
                wanted = {"Piano": 1, "Bass": 1} if change != "delete" else {}
                self.assertEqual({name: key for name, key in heard.items() if key}, wanted)
                self.assertEqual("just changed" in live.rig.performance.error, change == "delete")
                self.assertEqual(live.live.errors, [])

    def test_no_neighbour_gets_the_effect_while_a_track_is_moved(self):
        """Nobody touches a phone. Live says once a second which track has which key."""
        for phase in range(0, 100, 5):
            live = self.band()
            self.do("transpose", step=1)
            live.run(1 + phase / 100)
            piano, organ, bass, synth = live.song.tracks
            live.song.tracks = [synth, organ, piano, bass]
            live.song.changed("tracks")
            live.run(3)
            self.assertEqual(self.heard(), [0, 0, 1, 1], phase)
            self.assertEqual([len(t.devices) for t in live.song.tracks], [1, 1, 2, 2], phase)

    def test_the_script_of_version_2_1_still_gets_the_key_but_only_after_a_tap(self):
        """It knows tracks by place. So nothing goes to it by itself, and Live's own answer comes from the same moment."""
        live = self.band(script=version_2_1)
        self.do("transpose", step=1)
        self.do("octave", bus="Lower", step=1)
        self.pad(1)
        self.assertEqual((self.heard(), self.shown()), ([1, 1, 13, 0], (1, [0, 1])))
        self.assertEqual([len(row) % 3 for row in self.asked()], [2] * 3)  # The address, a number, and three for each track
        live.sent.clear()
        live.song.tracks[3].put("arm", True)
        live.song.tracks.reverse()
        live.song.changed("tracks")
        live.run(5)
        self.assertEqual((self.asked(), self.heard()), ([], [0, 13, 1, 1]))
        live.open()
        live.run(6)
        self.assertEqual((self.shown(), self.asked()), ((1, [1, 0]), []))

    def test_the_app_of_version_2_1_still_reads_and_changes_the_key(self):
        live = self.band()
        got = []
        live.live.receive = lambda address, args, way: got.append((address, args))
        live.rig = None
        live.live.ask("/stagerig/set")  # It says nothing about what it can read.
        live.live.ask("/stagerig/shift", 7, 0, 2, 0, 3, 2, -1)
        live.live.ask("/stagerig/stat*")
        live.live.run(.1)
        self.assertEqual(self.heard(), [2, 0, 0, -10])
        self.assertIn(("/stagerig/shift", (1, 7)), got)
        status = next(args for address, args in got if address == "/stagerig/status")
        self.assertEqual(status[7:], (2, 0, 2, 0, 3, 2, -1))

    def test_a_wish_is_for_exactly_the_tracks_it_names(self):
        """All of them or none, whoever asks and however late."""
        live = self.band()
        picture, got = live.rig.picture, []
        arrive, live.arrive = live.arrive, lambda address, args: (address == "/stagerig/shift" and got.append(args), arrive(address, args))
        arm, volume, here = picture.controls[0, "arm"], picture.controls[0, "volume"], picture.instance

        def ask(*args):
            live.live.ask("/stagerig/shift", 5, *args)
            live.live.run(.02)
            return got.pop()
        gone, moved, older = "The Live set just changed. Try again.", "The Live set changed. Try again.", "Update Third Hand on this PC."
        for says, instance, *rows in ((gone, here + 1, [arm, 1, 0]), (gone, here, [arm, 1, 0], [9999, 1, 0]), (gone, here, [volume, 1, 0]),
                                      (moved, here, [arm, 12, 0]), (moved, here, [arm, -12, 0]), (moved, here, [arm, 0, 5]),
                                      (moved, here, [arm, 0, -5]), (moved, here, [arm, 1.0, 0]), (moved, here, [arm, True, 0])):
            self.assertEqual(ask(json.dumps({"i": instance, "v": rows})), (0, says), rows)
        for says, args in ((older, (3,)), (older, (0, 1)), (older, ("0", 1, 0)), (moved, (4, 1, 0)), (moved, (-1, 1, 0))):
            self.assertEqual(ask(*args), (0, says), args)  # From an app that names tracks by place
        self.assertEqual((ask(), self.heard()), ((1, 5), [0, 0, 0, 0]))  # No track at all
        for key, octave, heard in (11, 4, 59), (-11, -4, -59):
            self.assertEqual((ask(json.dumps({"i": here, "v": [[arm, key, octave]]})), self.heard()), ((1, 5), [heard, 0, 0, 0]))

    def test_the_answer_about_keys_leaves_out_a_track_that_was_just_deleted(self):
        live = self.band()
        self.do("transpose", step=1)
        told = []
        live.arrive = lambda address, args: address == "/stagerig/stat_shift" and told.append(json.loads(args[1])["v"])
        for _ in range(2):
            live.live.ask("/stagerig/stat_shift")
            live.live.run(.01)
            live.song.delete_track(0)
        self.assertEqual([len(rows) for rows in told], [2, 1])

    def test_a_broken_wish_changes_nothing(self):
        live = self.band()
        for wish in ({"i": live.rig.picture.instance}, {"i": 5, "v": []}, {"i": live.rig.picture.instance, "v": [[1]]}, [], "x"):
            live.live.ask("/stagerig/shift", 1, json.dumps(wish))
        live.live.ask("/stagerig/shift", 1, "{")
        live.live.ask("/stagerig/shift", 1, 9, 1, 0)
        live.live.run(.2)
        self.assertEqual((self.heard(), live.live.errors), ([0, 0, 0, 0], []))
        live.survived = 3  # The three without "v", or without the numbers in it, end in the script.


if __name__ == "__main__":
    unittest.main()
