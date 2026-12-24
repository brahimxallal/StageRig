"""Transpose and octave through the real server and the real bridge, with a synthetic Live set."""

import threading
import unittest
from collections import deque
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

import server
from performance import Performance
from stagerig_bridge import attach


def pitch(value=0, name="Pitch"):
    knob = Obj(original_name="Pitch", is_enabled=True, value=value)
    return Obj(class_name="MidiPitcher", class_display_name="Pitch", name=name, is_active=True, type=4, parameters=[knob])


def device(name, kind=1, chains=False, drums=False):
    return Obj(class_name="PluginDevice", name=name, type=kind, can_have_chains=chains, can_have_drum_pads=drums)


class Track:
    has_midi_input = can_be_armed = True

    def __init__(self, name, keyboard, *devices, arm=False):
        self.name, self.keyboard, self.devices, self.arm = name, keyboard, list(devices), arm

    def delete_device(self, index):
        del self.devices[index]


class NewTrack(Track):
    """Live 12.3 and newer can insert devices."""

    def insert_device(self, name, index):
        self.devices.insert(index, pitch(name=name))


class FakeLive:
    """Answers the few AbletonOSC questions that matter here, strictly in order."""

    def __init__(self, *tracks):
        self.tracks, self.handlers, self.log, self.queue = list(tracks), {}, [], deque()
        self.held = False
        osc = Obj(_remote_addr=("127.0.0.1", 11001), add_handler=self.handlers.__setitem__)
        attach(Obj(osc_server=osc, song=Obj(tracks=self.tracks, tempo=100), _send_midi=Mock()))

    def send(self, address, *args):
        self.queue.append((address, args))

    def answer(self, address, args):
        if address.startswith("/stagerig/"):
            address = address.replace("stat*", "status").replace("return*", "returns")
            address = address.replace("soun*", "sound").replace("t*kes", "takes")
            return address, self.handlers[address](list(args))
        prop = address.rpartition("/get/")[2]
        if address == "/live/song/get/track_names":
            return address, [t.name for t in self.tracks]
        if address == "/live/track/set/arm":
            self.tracks[args[0]].arm = bool(args[1])
        if address == "/live/device/set/parameter/value":
            self.log.append(("macro", self.tracks[args[0]].devices[args[1]].name))
        if not address.startswith("/live/track/get/"):
            return None
        t = self.tracks[args[0]]
        value = {"has_midi_input": lambda: [1], "can_be_armed": lambda: [1], "arm": lambda: [int(t.arm)],
                 "name": lambda: [t.name], "input_routing_type": lambda: [t.keyboard],
                 "input_routing_channel": lambda: ["All Channels"],
                 "devices/name": lambda: [d.name for d in t.devices], "devices/type": lambda: [d.type for d in t.devices],
                 "devices/can_have_chains": lambda: [int(getattr(d, "can_have_chains", False)) for d in t.devices]}.get(prop)
        return (address, [args[0], *value()]) if value else None


class ShiftTests(unittest.TestCase):
    def start(self, *tracks):
        self.live = FakeLive(*tracks)
        self.connect()

    def connect(self):
        """A fresh Third Hand, as after a restart."""
        rig = self.rig = server.RigController.__new__(server.RigController)
        rig.lock = threading.RLock()
        rig.connected, rig.last_rx_mono, rig.version, rig.tempo, rig.is_playing = True, 0, 0, 100, False
        rig.raw_tracks, rig.device_params, rig.live_scenes, rig.listened_tracks = {}, {}, [], set()
        rig.num_tracks, rig.last_track_sig, rig.send_slots_ok = 0, None, {0: False, 1: False}
        rig.storage_error = rig.recovered = ""
        rig.data = server.json.loads(server.json.dumps(server.DEFAULT_DATA))
        rig._schedule_broadcast = lambda immediate=False: None
        rig.send_osc = self.live.send
        rig.performance = Performance(rig)
        self.addCleanup(rig.performance.reset)
        self.live.send("/live/song/get/track_names")
        self.settle()

    def settle(self):
        """Deliver messages until nothing is left, then let the next status poll arrive."""
        for _ in range(3):
            while self.live.queue:
                reply = self.live.answer(*self.live.queue.popleft())
                if reply and reply[1] is not None:
                    self.rig._receive(reply[0], list(reply[1]))
            self.live.send("/stagerig/stat*")
        self.live.queue.clear()

    def do(self, kind, **intent):
        with patch.object(server, "obs", Mock()):
            self.rig.perform(dict(intent, type=kind))
        self.settle()

    def heard(self):
        """Semitones each track is shifted by all its Pitch effects."""
        return [sum(d.parameters[0].value for d in t.devices if d.class_name == "MidiPitcher") for t in self.live.tracks]

    def shown(self):
        state = self.rig.get_snapshot()
        return state["transpose"], [b["octave"] for b in state["buses"]]

    def band(self, kind=NewTrack):
        self.start(kind("Piano", "Upper", device("Grand"), arm=True), kind("Organ", "Upper", device("B3")),
                   kind("Bass", "Lower", device("Finger"), arm=True), kind("Synth", "Lower", device("Mono")))

    def test_one_key_for_all_keyboards_and_an_octave_for_each(self):
        self.band()
        self.assertEqual(self.shown(), (0, [0, 0]))
        self.do("transpose", step=1)
        self.do("transpose", step=1)
        self.assertEqual(self.heard(), [2, 0, 2, 0])
        self.do("octave", bus="Lower", step=-1)
        self.assertEqual(self.heard(), [2, 0, -10, 0])
        self.assertEqual(self.shown(), (2, [0, -1]))
        self.assertEqual(self.live.tracks[2].devices[0].name, "Third Hand Pitch (key +2, octave -1)")
        self.do("transpose", reset=True)
        self.do("octave", bus="Lower", reset=True)
        self.assertEqual(self.heard(), [0, 0, 0, 0])
        self.assertEqual([len(t.devices) for t in self.live.tracks], [2, 1, 2, 1])

    def test_quick_taps_add_up_and_old_answers_are_ignored(self):
        self.band()
        self.live.send("/stagerig/stat*")  # Answered with the old value, after the taps.
        for _ in range(3):
            self.rig.performance.perform({"type": "transpose", "step": 1})
        self.assertEqual(self.shown()[0], 3)
        self.rig._receive("/stagerig/status", list(self.live.handlers["/stagerig/status"]([])))
        self.assertEqual(self.shown()[0], 3)
        self.settle()
        self.assertEqual((self.shown()[0], self.heard()), (3, [3, 0, 3, 0]))

    def test_new_sound_is_in_tune_before_it_is_armed(self):
        self.band()
        self.do("transpose", step=-1)
        self.do("octave", bus="Upper", step=1)
        with patch.object(server, "obs", Mock()):
            self.rig.perform({"type": "selectPatch", "track": 1})
        order = [a for a, args in self.live.queue if a == "/stagerig/shift" or (a == "/live/track/set/arm" and args[0] == 1)]
        self.assertEqual(order, ["/stagerig/shift", "/live/track/set/arm"])
        self.settle()
        self.assertEqual(self.heard(), [11, 11, -1, 0])
        self.do("transpose", step=1)  # Earlier sounds follow, so going back needs no waiting.
        self.assertEqual(self.heard(), [12, 12, 0, 0])

    def test_sound_armed_in_live_follows_its_keyboard(self):
        self.band()
        self.do("transpose", step=1)
        self.live.tracks[3].arm = True
        self.live.queue.clear()
        self.rig._receive("/live/track/get/arm", [3, 1])
        self.assertIn("/stagerig/shift", [address for address, _ in self.live.queue])  # Without waiting for a poll.
        self.settle()
        self.assertEqual(self.heard(), [1, 0, 1, 1])

    def test_values_come_back_from_the_set(self):
        self.band()
        for _ in range(7):
            self.do("transpose", step=1)
        self.do("octave", bus="Lower", step=-1)
        self.connect()
        self.assertEqual(self.shown(), (7, [0, -1]))
        self.assertEqual(self.heard(), [7, 0, -5, 0])

    def test_an_effect_from_version_2_0_is_still_ours(self):
        old = pitch(-10, "StageRig Pitch (key +2, octave -1)")
        self.start(NewTrack("Lead", "Keys", old, device("Saw"), arm=True))
        self.assertEqual(self.shown(), (2, [-1]))
        track = self.rig.get_snapshot()["tracks"][0]
        self.assertEqual(track["devices"][track["primary_device"]], "Saw")
        self.do("transpose", step=1)
        self.assertEqual((self.heard(), len(self.live.tracks[0].devices)), ([-9], 2))
        self.assertEqual(old.name, "Third Hand Pitch (key +3, octave -1)")

    def test_knob_turned_far_in_live_is_brought_into_range(self):
        self.start(NewTrack("Lead", "Keys", pitch(100, "Third Hand Pitch"), device("Saw"), arm=True))
        self.assertEqual((self.shown(), self.heard()), ((4, [4]), [52]))
        self.assertEqual(self.rig.performance.error, "")

    def test_player_effects_are_never_touched(self):
        own, second, spare = pitch(7, "Fifths"), pitch(-5), pitch(0)
        self.start(NewTrack("Lead", "Keys", own, second, device("Saw"), arm=True),
                   NewTrack("Pad", "Keys", spare, device("Strings"), arm=True))
        self.do("transpose", step=1)
        self.assertEqual((own.name, own.parameters[0].value, second.parameters[0].value), ("Fifths", 7, -5))
        self.assertEqual(self.heard(), [3, 1])
        self.assertEqual(len(self.live.tracks[1].devices), 2)  # The untouched Pitch at 0 is used.
        self.assertIs(self.live.tracks[1].devices[0], spare)

    def test_drums_keep_their_notes(self):
        self.start(NewTrack("Kit", "Pads", device("Kit", drums=True), arm=True), NewTrack("Keys", "Keys", device("EP"), arm=True))
        self.do("transpose", step=1)
        self.assertEqual(self.heard(), [0, 1])
        self.live.handlers["/stagerig/shift"]([1, 0, 5, 0])
        self.assertEqual(self.heard(), [0, 1])
        self.assertEqual([b["drums"] for b in self.rig.get_snapshot()["buses"]], [True, False])

    def test_older_live_changes_all_or_none_and_says_what_is_missing(self):
        self.start(Track("Keys", "Upper", pitch(0), device("EP"), arm=True), Track("Bass", "Lower", device("Sub"), arm=True))
        self.do("transpose", step=1)
        state = self.rig.get_snapshot()
        self.assertEqual((self.heard(), state["transpose"]), ([0, 0], 0))
        self.assertIn("start of Bass", state["performance_error"])
        self.live.tracks[1].devices.insert(0, pitch(0))
        self.do("transpose", step=1)
        self.assertEqual((self.heard(), self.shown()[0]), ([1, 1], 1))

    def test_a_refused_change_is_not_repeated_every_second(self):
        self.start(Track("Keys", "Keys", pitch(0), device("EP"), arm=True), Track("Lead", "Keys", device("Saw")))
        self.do("transpose", step=1)
        self.do("selectPatch", track=1)
        self.assertIn("start of Lead", self.rig.performance.error)
        self.assertEqual(self.shown()[0], 1)
        number = self.rig.performance._number
        for _ in range(5):
            self.settle()
        self.assertEqual(self.rig.performance._number, number)

    def test_failure_halfway_rolls_back(self):
        self.band()
        self.live.tracks[2].insert_device = Mock(side_effect=RuntimeError())
        self.do("transpose", step=1)
        self.assertEqual(self.heard(), [0, 0, 0, 0])
        self.assertEqual([len(t.devices) for t in self.live.tracks], [1, 1, 1, 1])
        self.assertEqual(self.shown()[0], 0)

    def test_snapshot_sets_racks_before_a_new_effect_moves_them(self):
        self.start(NewTrack("EP", "Keys", device("Rack", chains=True)), NewTrack("Pad", "Keys", device("Warm"), arm=True))
        self.do("transpose", step=1)
        self.rig.device_params[0, 0] = dict(names=["Device On", "Tone"], values=[1, 10], mins=[0, 0], maxs=[1, 127])
        macro = {"rack": "Rack", "name": "Tone", "param": 1, "value": 90}
        self.do("recallSnapshot", armedNames=["EP"], levels={"EP": {"macros": [macro]}})
        self.assertEqual(self.live.log, [("macro", "Rack")])
        self.assertEqual(self.heard(), [1, 1])
        self.assertEqual([t.arm for t in self.live.tracks], [True, False])

    def test_parameters_show_the_instrument_not_the_pitch_effect(self):
        self.start(NewTrack("Lead", "Keys", pitch(3), device("Saw"), arm=True), NewTrack("Bass", "Keys", device("Sub"), arm=True))
        self.do("transpose", step=1)
        self.assertEqual([t["devices"][t["primary_device"]] for t in self.rig.get_snapshot()["tracks"]], ["Saw", "Sub"])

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
        self.band()
        self.rig.performance.perform({"type": "transpose", "step": 1})
        self.live.queue.clear()
        number, _, wanted = self.rig.performance._pending
        self.rig.performance._pending = (number, 0, wanted)
        self.assertTrue(self.rig.performance.poll())
        self.assertIn("didn't confirm", self.rig.performance.error)
        self.settle()
        self.assertEqual(self.shown()[0], 0)


if __name__ == "__main__":
    unittest.main()
