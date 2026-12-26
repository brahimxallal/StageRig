"""The phone follows the set: the real server and the real bridge, with a stand-in for Live between them."""

import contextlib
import json
import random
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

import live_picture
import server
import stagerig_bridge
import stagerig_follow
from performance import Performance
from tests.fake_live import Clip, Device, FakeLive, Parameter, Routing, Track, song_answers


def version_2_1(live):
    """Live runs the script of version 2.1. It knows tracks only by their place, says nothing about itself and tells
    nothing about the song, so that AbletonOSC has to be asked for that."""
    handlers = live.live.manager.osc_server.handlers
    for address in ("/stagerig/stat_script", "/stagerig/stat_shift", "/stagerig/stat_live", "/stagerig/cues"):
        del handlers[address]
    shift, describe = handlers["/stagerig/shift"], handlers["/stagerig/set"]

    def by_place(args):
        assert not isinstance(args[1], str), args
        return shift(args)
    handlers["/stagerig/shift"] = by_place
    handlers["/stagerig/set"] = lambda args: describe([])  # It doesn't read what a newer app says about itself.
    pump, = (thing for thing in live.live.manager.owned if isinstance(thing, stagerig_bridge.Pump))
    follow, = (part for part in pump.parts if isinstance(part, stagerig_follow.Follow))
    facts = follow._facts
    follow._facts = lambda: facts()[:7]  # It tells nothing about the automation and about what Undo would take back.
    return song_answers(live.live)


class Set:
    """Live with the bridge, Third Hand, and the two lines between them. Packets on the way can get lost."""
    LIVE = FakeLive

    def __init__(self, test, tracks=(), returns=("A-Reverb", "B-Delay"), **options):
        self.live = live = self.LIVE(**options)
        self.song = live.song
        self.lost = 0.0  # The share of packets that never arrives
        self.dice = random.Random(1)
        self.sent = []
        self.song.return_tracks = [Track(live, name, audio=True) for name in returns]
        self.song.tracks = [self.track(name) for name in tracks]
        self.song.view.selected_track = (self.song.tracks or self.song.return_tracks)[0]  # In Live there is always one.
        for patcher in (patch.object(time, "perf_counter", lambda: live.now), patch.object(server, "obs", Mock()),
                        patch.object(time, "monotonic", lambda: live.now),
                        patch.object(time, "sleep", lambda seconds: self.run(max(seconds, .01))),  # Less would stand still.
                        patch.object(Performance, "receive", Performance._receive),  # It drops a packet that it fails on.
                        patch.object(stagerig_bridge.socket, "socket", lambda *_: self),
                        patch.dict(sys.modules, Live=live.module)):
            patcher.start()
            test.addCleanup(patcher.stop)
        live.receive = lambda address, args, way: self.arrive(address, args)
        stagerig_bridge.attach(live.manager)
        self.survived = 0  # How many errors of the script this test causes. Any other one was hidden, and fails it.
        self.logged = []   # The same for the errors on this side
        errors = server.obs.record_error.call_args_list
        test.addCleanup(lambda: test.assertEqual(self.faults()[0], self.survived, self.faults()[1]))
        test.addCleanup(lambda: test.assertEqual(sorted({call.args[0] for call in errors}), self.logged, errors))
        self.open()

    def faults(self):
        """How many errors the script in Live got over, and the last one."""
        pump, = (thing for thing in self.live.manager.owned if isinstance(thing, stagerig_bridge.Pump))
        return pump.faults.count, pump.faults.last

    def track(self, name, keyboard="Upper", controls=3, midi=True, **options):
        track = Track(self.live, name, audio=not midi, **options)
        if midi:
            track.input_routing_type = Routing(self.live, keyboard)
            track.devices = [Device(self.live, "Rack", controls)]
        return track

    def open(self):
        """Third Hand starts."""
        rig = self.rig = server.RigController.__new__(server.RigController)
        rig.lock, rig.sse_lock, rig.send_lock = threading.RLock(), threading.Lock(), threading.Lock()
        rig.connected, rig.last_rx_mono, rig.version, rig.tempo, rig.is_playing = False, 0, 0, 120, False
        rig.raw_tracks, rig.device_params, rig.live_scenes, rig.listened_tracks = {}, {}, [], set()
        rig.num_tracks, rig.last_track_sig, rig.send_slots_ok = 0, None, {0: True, 1: True}
        rig.storage_error, rig.recovered, rig.keys_read = "", "", True
        rig.osc_install = {"ok": True}
        rig.data = json.loads(json.dumps(server.DEFAULT_DATA))
        rig._schedule_broadcast = lambda immediate=False: None
        rig._retry_load = lambda: None
        rig.send_osc = self.leave
        rig.performance, rig.levels = Performance(rig), live_picture.Levels()
        self.ticks, self.beat = 0, self.live.now
        rig.request_full_sync("startup")

    def setblocking(self, on):
        pass

    def close(self):
        pass

    def sendto(self, data, to):
        assert len(data) < 8192, len(data)
        self.arrive(*server.osc_decode(data))

    def arrive(self, address, args):
        if self.rig and self.dice.random() >= self.lost:
            self.rig._receive(address, list(args))

    def leave(self, address, *args):
        address, args = server.osc_decode(server.osc_encode(address, *args))
        self.sent.append((address, *args))
        if self.dice.random() >= self.lost:
            self.live.ask(address, *args)

    def run(self, seconds=1.0):
        for _ in range(int(round(seconds * 100))):
            if self.rig and self.live.now - self.beat >= 1:
                self.beat += 1
                self.ticks += 1
                self.rig._heartbeat(self.ticks)
            self.live.run(.01)
        return self

    def do(self, kind, **intent):
        return self.rig.perform(dict(intent, type=kind))

    def meant(self, index):
        """Track and identity, as a phone sends them for what it shows at this place."""
        row = next(row for row in self.rig.get_snapshot()["mix_tracks"] if row["index"] == index)
        return dict(track=index, identity=row["identity"])

    def shown(self):
        """What the phones know about every playable track."""
        rows = []
        for index, row in sorted(self.rig.raw_tracks.items()):
            if not row["has_midi_input"]:
                rows.append((row["raw_name"], row["group"]))
                continue
            params = [p for (track, _), p in self.rig.device_params.items() if track == index]
            rows.append((row["raw_name"], row["group"], row["input_type"], row["color"], row["devices"],
                         row["arm"], row["mute"], row["solo"], round(row["volume"], 4), round(row["send_a"], 4),
                         round(row["send_b"], 4), [round(v, 4) for v in params[0]["values"][1:]] if params else []))
        return rows

    def true(self):
        rows = []
        for t in self.song.tracks:
            group = t.group_track.name if t.group_track else ""
            if not t.has_midi_input:
                rows.append((t.name, group))
                continue
            sends = [s.value for s in t.mixer_device.sends] + [0.0, 0.0]
            main = next((d for d in t.devices if d.type == 1), None)
            rows.append((t.name, group, t.input_routing_type.display_name, "#%06x" % t.color,
                         [d.name for d in t.devices], t.arm, t.mute, t.solo, round(t.mixer_device.volume.value, 4),
                         round(sends[0], 4), round(sends[1], 4),
                         [round(p.value, 4) for p in main.parameters[1:9]] if main else []))
        return rows


def delete(track):
    """What a script still holds of a deleted track is dead."""
    for thing in track.whole():
        thing.alive = False


class FollowTests(unittest.TestCase):
    maxDiff = 2000

    def set(self, *tracks, **options):
        return Set(self, tracks, **options).run(2)

    def assertFollows(self, live):
        self.assertEqual(live.shown(), live.true())
        self.assertEqual(live.live.errors, [])

    def test_the_first_picture(self):
        live = self.set("Piano", "Organ", "Bass")
        self.assertFollows(live)
        self.assertTrue(live.rig.follows)
        state = live.rig.get_snapshot()
        self.assertEqual(state["send_names"][:2], ["Reverb", "Delay"])
        self.assertFalse([a for a, *_ in live.sent if a.startswith("/live/track/")])  # No question for every track

    def test_what_moves_in_live_shows_at_once(self):
        live = self.set("Piano", "Organ")
        organ = live.song.tracks[1]
        organ.mixer_device.sends[1].put("value", .5)
        organ.devices[0].parameters[2].put("value", 64.0)
        organ.mixer_device.volume.put("value", .4)
        organ.put("mute", True)
        live.run(.05)
        self.assertFollows(live)
        self.assertEqual(live.shown()[1][8:], (.4, 0.0, .5, [0.0, 64.0, 0.0]))

    def test_a_fast_control_costs_few_packets_and_ends_right(self):
        live = self.set("Piano")
        volume, before = live.song.tracks[0].mixer_device.volume, live.rig.picture.last
        for step in range(100):
            volume.put("value", step / 100)
            live.run(.01)
        live.run(.1)
        self.assertLess(live.rig.picture.last - before, 40)
        self.assertFollows(live)

    def test_audio_groups_returns_and_main_have_independent_faders(self):
        live = self.set()
        live.song.tracks = [live.track("Input", midi=False), live.track("Band", midi=False, group=True)]
        live.song.changed("tracks")
        live.run(2)
        rows = live.rig._mix_tracks()
        self.assertEqual([r["role"] for r in rows], ["audio", "group", "return", "return", "main"])
        self.assertEqual([r.get("arm") for r in rows], [False, None, None, None, None])
        self.assertFalse(live.rig._build_buses_and_tracks()[1])
        for row in rows:
            live.do("setParam", track=row["index"], identity=row["identity"], param="volume", value=.37)
        live.run(1)
        for track in [*live.song.tracks, *live.song.return_tracks, live.song.master_track]:
            self.assertAlmostEqual(track.mixer_device.volume.value, .37, places=4)
        with self.assertRaises(ValueError):
            live.do("setParam", track=rows[-1]["index"], identity=rows[-1]["identity"], param="mute", value=True)
        live.song.tracks.reverse()
        live.song.changed("tracks")
        live.run(2)
        with self.assertRaises(ValueError):
            live.do("setParam", track=0, identity=rows[0]["identity"], param="volume", value=1)

    def channels(self, live):
        """The mixer channels as a phone gets them, by name."""
        return {row["name"]: row for row in live.rig.get_snapshot()["mix_tracks"]}

    def test_the_phones_get_the_db_texts_of_live(self):
        live = self.set("Piano")
        volume, send = live.song.tracks[0].mixer_device.volume, live.song.tracks[0].mixer_device.sends[0]
        scale = live.rig.get_snapshot()["scale"]
        for name, control in (("volume", volume), ("send", send)):
            table = scale[name]
            self.assertIsNone(table[0])  # -inf dB
            for step, db in enumerate(table[1:], 1):
                self.assertEqual("%.1f dB" % db, control.str_for_value(step / (len(table) - 1)))

    def test_a_new_color_of_an_audio_track_shows(self):
        live = self.set()
        live.song.return_tracks[0].put("color", 0x102030)
        live.run(.2)
        self.assertEqual(self.channels(live)["A-Reverb"]["color"], "#102030")

    def test_mute_and_solo_only_where_live_has_them(self):
        live = self.set("Piano")
        rows = self.channels(live)
        self.assertFalse({"mute", "solo", "send_a"} & set(rows["Main"]))
        self.assertLessEqual({"volume", "mute", "solo"}, set(rows["A-Reverb"]))
        self.assertFalse({"send_a", "send_b"} & set(rows["A-Reverb"]))

    def test_a_track_without_audio_output_stays_without_a_fader(self):
        live = Set(self, ["Piano", "Sequencer"])
        sequencer = live.song.tracks[1]
        sequencer.has_audio_output = False
        sequencer.devices = []
        live.run(2)
        row = self.channels(live)["Sequencer"]
        self.assertEqual({pad["raw_name"]: pad["identity"] for pad in live.rig.get_snapshot()["tracks"]},
                         {name: self.channels(live)[name]["identity"] for name in ("Piano", "Sequencer")})
        self.assertFalse({"volume", "send_a", "arm"} & set(row))  # Its Arm is the pad.
        self.assertLessEqual({"mute", "solo"}, set(row))
        live.do("setParam", track=row["index"], identity=row["identity"], param="mute", value=True)
        with self.assertRaises(ValueError):
            live.do("setParam", track=row["index"], identity=row["identity"], param="volume", value=.5)
        live.run(.1)
        self.assertTrue(sequencer.mute)
        # A snapshot that was saved when the track had a fader still works.
        live.do("recallSnapshot", armedNames=["Sequencer"],
                levels={"Sequencer": {"volume": .5, "send_a": .5}})
        live.run(.1)
        self.assertTrue(sequencer.arm)

    def test_every_return_is_a_send(self):
        live = self.set("Piano", returns=("A-Reverb", "B-Delay", "C-Chorus", "D-Room"))
        row = self.channels(live)["Piano"]
        self.assertEqual([key for key in row if key.startswith("send_")], ["send_a", "send_b", "send_c", "send_d"])
        self.assertEqual(live.rig.get_snapshot()["send_names"], ["Reverb", "Delay", "Chorus", "Room"])
        live.do("setParam", track=row["index"], identity=row["identity"], param="send_d", value=.5)
        live.run(.1)
        self.assertEqual(live.song.tracks[0].mixer_device.sends[3].value, .5)
        self.assertEqual(self.channels(live)["Piano"]["send_d"], .5)

    def test_a_drag_never_lands_on_the_track_that_took_its_place(self):
        live = self.set("Piano", "Organ", "Synth")
        held = self.channels(live)["Organ"]  # The finger went down here.
        piano, organ, synth = live.song.tracks
        live.song.tracks = [synth, piano, organ]
        live.song.changed("tracks")
        live.run(2)
        knob = dict(device=0, param=1, value=99, identity=held["identity"])
        with self.assertRaises(ValueError):
            live.do("setDeviceParam", track=held["index"], **knob)  # Piano sits there now.
        now = self.channels(live)["Organ"]
        self.assertEqual(now["identity"], held["identity"])
        live.do("setDeviceParam", track=now["index"], **knob)
        live.run(.5)
        self.assertEqual([t.devices[0].parameters[1].value for t in (piano, organ, synth)], [0, 99, 0])

    def test_a_pad_changes_all_tracks_in_one_go(self):
        live = self.set("Piano", "Organ", "Synth")
        live.song.tracks[0].arm = True
        live.song.tracks[0].changed("arm")
        live.run(.1)
        live.sent.clear()
        live.do("selectPatch", **live.meant(2))
        self.assertEqual([a for a, *_ in live.sent if "put" in a or "set" in a], ["/stagerig/put"])
        live.run(.05)
        self.assertEqual([t.arm for t in live.song.tracks], [False, False, True])
        self.assertFollows(live)

    def test_a_tap_never_reaches_a_neighbour(self):
        """Live already moved the tracks, but the phone still shows the old order."""
        for change in ("move", "delete", "insert"):
            with self.subTest(change=change):
                live = self.set("Piano", "Organ", "Synth", "Bass")
                piano, organ, synth, bass = live.song.tracks
                if change == "delete":
                    delete(organ)
                live.song.tracks = {"move": [synth, piano, organ, bass], "delete": [piano, synth, bass],
                                    "insert": [live.track("New"), piano, organ, synth, bass]}[change]
                live.song.changed("tracks")
                live.do("setParam", **live.meant(1), param="volume", value=.1)     # Organ
                live.do("setParam", **live.meant(2), param="send_a", value=.7)     # Synth
                live.do("setDeviceParam", **live.meant(3), device=0, param=1, value=99)  # Bass
                live.run(.5)
                volumes = {t.name: t.mixer_device.volume.value for t in live.song.tracks}
                self.assertEqual(volumes.pop("Organ", .1), .1)
                self.assertEqual(set(volumes.values()), {.85})
                self.assertAlmostEqual(synth.mixer_device.sends[0].value, .7, places=5)
                self.assertEqual(bass.devices[0].parameters[1].value, 99)
                self.assertEqual("just changed" in live.rig.performance.error, change == "delete")
                live.run(3)
                self.assertFollows(live)

    def test_lost_packets_are_noticed(self):
        live = self.set("Piano", "Organ")
        live.lost = 1.0
        live.song.tracks[0].put("name", "Grand")
        live.song.tracks[1].mixer_device.volume.put("value", .2)
        live.run(.5)
        self.assertNotEqual(live.shown(), live.true())
        live.lost = 0.0
        live.run(2.5)
        self.assertFollows(live)

    def test_stagerig_or_live_starts_again(self):
        live = self.set("Piano", "Organ")
        live.rig = None
        live.run(8)
        live.song.tracks[1].put("name", "Hammond")
        live.open()
        live.run(2)
        self.assertFollows(live)
        # Another set: Live drops the script and starts a new one.
        live.do("setParam", **live.meant(0), param="volume", value=.3)
        live.live.manager.disconnect()
        self.assertEqual([w for t in live.song.tracks for w in t.watchers.values() if w], [])
        old = live.live
        live.live = FakeLive()
        live.live.now, live.live.receive = old.now, old.receive
        live.song = live.live.song
        live.song.tracks = [live.track("Other")]
        with patch.object(time, "perf_counter", lambda: live.live.now), \
                patch.object(time, "monotonic", lambda: live.live.now), patch.dict(sys.modules, Live=live.live.module):
            stagerig_bridge.attach(live.live.manager)
            live.run(4)
            self.assertFollows(live)
            self.assertEqual(live.rig.performance.error, "")

    def test_a_restart_beside_an_open_set_keeps_its_key(self):
        """Live tells the key before Third Hand knows any track. An update restarts Third Hand in just that way."""
        def pitch(live, key, octave):
            effect = Device(live, f"Third Hand Pitch (key {key:+d}, octave {octave:+d})")
            effect.class_name, effect.type, effect.can_have_chains = "MidiPitcher", 4, False
            effect.parameters = [Parameter(live, "Device On", 1.0), Parameter(live, "Pitch", key + 12 * octave, -128, 128)]
            return effect

        band = Set(self, ["Piano"])
        band.song.tracks.append(band.track("Bass", "Lower"))
        for track, octave in zip(band.song.tracks, (1, 0)):
            track.devices.insert(0, pitch(band.live, 2, octave))
            track.arm = True
        names = [track.devices[0].name for track in band.song.tracks]
        for start in range(3):
            with self.subTest(start=start):
                band.open()
                band.leave("/stagerig/stat*")  # The first question, which Live answers before the tracks.
                band.run(6)
                self.assertEqual([track.devices[0].name for track in band.song.tracks], names)
                self.assertEqual([track.devices[0].parameters[1].value for track in band.song.tracks], [14, 2])
                state = band.rig.get_snapshot()
                self.assertEqual((state["transpose"], [b["octave"] for b in state["buses"]]), (2, [1, 0]))

    def test_an_old_bridge_is_asked_the_old_way(self):
        live = self.set("Piano")
        handlers = live.live.manager.osc_server.handlers
        for address in ("/stagerig/stat_follow", "/stagerig/set", "/stagerig/put"):
            del handlers[address]
        handlers["/live/test"] = lambda args: ("ok",)
        live.run(8)
        self.assertFalse(live.rig.follows)
        self.assertIn("/live/song/get/track_names", [a for a, *_ in live.sent])

    def test_how_loud_a_track_is_comes_only_while_a_phone_shows_it(self):
        live = Set(self, ("Keys", "Bass")).run(1.5)
        keys, bass = live.song.tracks
        levels = live.rig.levels
        self.assertIn("levels", live.rig.get_snapshot()["live"]["can"])

        def loud(db):
            return (db + 70) / 76  # What Live says for this many dB

        def asked():
            return sum(address == "/stagerig/meters" for address, *_ in live.sent)
        keys.meters = loud(-6), loud(-9)
        before = live.live.meters_read
        live.run(3)
        self.assertEqual((asked(), levels.shown, live.live.meters_read), (0, {}, before))
        with levels.watched():
            live.run(1.1)
            self.assertEqual(levels.shown, {0: [-6.0, -9.0]})  # What is silent takes no room.
            number = levels.number
            live.run(2)
            self.assertIn(levels.number - number, (1, 2, 3))  # The same again only says that the line is alive.
            # Every fader has its meter, wherever the track stands, and each picture is whole.
            bass.meters, live.song.return_tracks[1].meters, live.song.master_track.meters = (loud(0), loud(3)), (loud(-30), 0), (1, 1)
            live.run(.1)
            self.assertEqual(levels.shown, {0: [-6.0, -9.0], 1: [0.0, 3.0], -2: [-30.0, -70.0], -3: [6.0, 6.0]})
            live.song.tracks.reverse()
            live.song.changed("tracks")
            live.run(3.5)
            self.assertEqual({levels.shown[0][1], levels.shown[1][1]}, {3.0, -9.0})
            self.assertEqual(live.rig.raw_tracks[0]["raw_name"], "Bass")
            self.assertEqual(levels.shown[0], [0.0, 3.0])
            # Not more than 25 pictures a second, and a second phone costs Live nothing.
            with levels.watched():
                number, questions = levels.number, asked()
                for step in range(100):
                    keys.meters = step / 100, .5
                    live.run(.01)
                self.assertTrue(20 <= levels.number - number <= 26, levels.number - number)
                self.assertLessEqual(asked() - questions, 2)
            # A track that is gone, or has just lost its instrument, costs the others nothing.
            keys.meters, keys.has_audio_output, live.song.return_tracks[1].alive = (.5, .5), False, False
            bass.meters = loud(-12), loud(-12)
            live.run(.1)
            self.assertEqual(levels.shown[0], [-12.0, -12.0])
            self.assertNotIn(1, levels.shown)
            # Silence is told too. When Live says nothing any more, no meter stands still.
            for track in (bass, live.song.master_track):
                track.meters = 0.0, 0.0
            live.run(.1)
            self.assertEqual(levels.shown, {})
            bass.meters = 1, 1
            live.run(.1)
            self.assertEqual(levels.shown, {0: [6.0, 6.0]})
            live.lost = 1
            live.run(5)
            self.assertEqual(levels.shown, {})
            live.lost = 0
        live.run(4)  # The last phone has left the Mixer.
        before, questions = live.live.meters_read, asked()
        live.run(3)
        self.assertEqual((live.live.meters_read, asked()), (before, questions))

    def test_a_script_without_levels_is_not_asked_for_them(self):
        live = Set(self, ("Keys",), missing=("Track.output_meter_left",)).run(1.5)
        self.assertNotIn("levels", live.rig.get_snapshot()["live"]["can"])
        with live.rig.levels.watched():
            live.run(3)
        self.assertFalse([address for address, *_ in live.sent if address == "/stagerig/meters"])

    def test_a_big_set_fits_and_stays_light(self):
        live = Set(self, ["Synthesizer number %d" % n for n in range(60)])
        for track in live.song.tracks:
            track.devices = [Device(live.live, "A rack with a long name", 8)]
        live.run(3)
        self.assertFollows(live)
        self.assertEqual(len(live.shown()), 60)
        live.live.reads = 0
        live.live.run(1)
        self.assertLess(live.live.reads, 1500)

    def test_a_big_set_with_every_return_still_fits_its_packets(self):
        returns = ["%s-Return %d" % (chr(65 + n), n) for n in range(12)]
        live = self.set(*["Synthesizer number %d" % n for n in range(60)], returns=returns)
        live.run(2)  # sendto() checks that every packet stays below 8 KB.
        rows = self.channels(live)
        self.assertEqual(len(rows), 60 + 12 + 1)
        self.assertIn("send_l", rows["Synthesizer number 59"])
        self.assertTrue(live.rig.picture.complete)

    def test_the_tracks_of_the_app_never_show_in_the_mixer(self):
        live = self.set("Piano")
        live.song.tracks = [*live.song.tracks, *[live.track(name, midi=False) for name in (
            "Third Hand sync", "Third Hand kept", "Third Hand sound", "StageRig sound")]]
        live.song.changed("tracks")
        live.run(2)
        self.assertEqual(sorted(self.channels(live)), ["A-Reverb", "B-Delay", "Main", "Piano"])

    def test_a_long_random_walk(self):
        """The set changes, phones tap, packets get lost. In the end both sides agree, and every tap hit its target."""
        for seed in range(12):
            dice = random.Random(seed)
            live = Set(self, ["T%d" % n for n in range(6)])
            live.dice = random.Random(seed)
            live.run(1.5)
            names = iter("N%d" % n for n in range(1000))

            def restructure():
                tracks = live.song.tracks[:]
                kind = dice.choice(("move", "delete", "insert", "rename", "group", "device", "return"))
                track = dice.choice(tracks)
                if kind == "move":
                    tracks.remove(track)
                    tracks.insert(dice.randrange(len(tracks) + 1), track)
                elif kind == "delete" and len(tracks) > 2:
                    tracks.remove(track)
                    delete(track)
                    for t in tracks:
                        t.group_track = None if t.group_track is track else t.group_track
                elif kind == "insert":
                    tracks.insert(dice.randrange(len(tracks) + 1), live.track(next(names), midi=dice.random() < .7))
                elif kind == "rename":
                    track.put("name", next(names))
                elif kind == "group":
                    track.group_track = dice.choice([None, tracks[0]]) if track is not tracks[0] else None
                elif kind == "device" and track.has_midi_input:
                    track.devices = [Device(live.live, next(names), dice.randrange(10))]
                    track.changed("devices")
                elif kind == "return":
                    for t in tracks + live.song.return_tracks:
                        t.mixer_device.sends = t.mixer_device.sends[:1] + \
                            ([Parameter(live.live, "Send")] if len(t.mixer_device.sends) < 2 else [])
                        t.mixer_device.changed("sends")
                live.song.tracks = tracks
                live.song.changed("tracks")

            def turn():
                track = dice.choice(live.song.tracks)
                if track.has_midi_input:
                    dice.choice([track.mixer_device.volume, *track.mixer_device.sends]).put("value", round(dice.random(), 3))

            wishes = {}

            def tap():
                rows = [i for i, r in live.rig.raw_tracks.items() if r["has_midi_input"]]
                if rows:
                    # The fourth digit says that a phone set it, and no value comes twice.
                    index, value = dice.choice(rows), len(wishes) / 1000 + .0005
                    wishes[value] = live.rig.raw_tracks[index]["raw_name"]
                    with contextlib.suppress(ValueError):
                        live.do("setParam", **live.meant(index), param="solo", value=dice.random() < .5)
                        live.do("setParam", **live.meant(index), param="volume", value=value)

            renamed = {}
            for _ in range(60):
                live.lost = dice.choice((0, 0, .3))
                before = {id(t): t.name for t in live.song.tracks}
                dice.choice((restructure, turn, tap, tap))()
                for t in live.song.tracks:
                    if before.get(id(t), t.name) != t.name:
                        renamed.setdefault(t.name, set()).update({before[id(t)]} | renamed.get(before[id(t)], set()))
                live.run(dice.choice((.01, .03, .1, .4)))
                for t in live.song.tracks:
                    aimed = wishes.get(round(t.mixer_device.volume.value, 4))
                    if aimed:
                        self.assertIn(aimed, {t.name} | renamed.get(t.name, set()), seed)
            live.lost = 0
            live.run(5)
            with self.subTest(seed=seed):
                self.assertFollows(live)


class TakeTests(unittest.TestCase):
    """A whole take from the phone: the real server, the real bridge, and a stand-in that records."""

    def set(self, played=400):
        live = Set(self, ["Keys"])
        live.live.played = [(beat, .5, 60) for beat in range(played)]
        self.keys = live.song.tracks[0]
        self.keys.put("arm", True)
        return live.run(2)

    def tap(self, live, kind, **intent):
        live.do(kind, step=live.rig.performance.take_step, **intent)

    def until(self, live, take, playing=False, seconds=60):
        performance = live.rig.performance
        for _ in range(seconds * 10):
            if (performance.take, performance.playing) == (take, playing):
                return
            live.run(.1)
        self.fail("%s never came: %s %s %r" % (take, performance.take, performance.playing, performance.error))

    def assertTidy(self, live):
        self.assertEqual((live.live.errors, live.live.misuse, live.rig.performance.error), ([], [], ""))
        self.assertFalse(live.song.record_mode)
        self.assertFalse(live.song.running)

    def test_record_stop_hear_redo_keep(self):
        live = self.set()
        self.tap(live, "recordTake", bars=1)
        self.until(live, "recording")
        live.run(4)
        self.tap(live, "stopTake")
        self.until(live, "review", playing=True)
        self.until(live, "review")
        first, = self.keys.arrangement_clips
        self.assertAlmostEqual(first.start_time, 0, delta=.2)
        self.assertAlmostEqual(first.end_time, 8, delta=1)  # 4 seconds at 120 BPM.
        self.tap(live, "retake", bars=0)
        self.until(live, "recording")
        live.run(2)
        self.tap(live, "stopTake")
        self.until(live, "review")
        self.tap(live, "keepTake")
        self.until(live, "idle")
        live.run(1)
        takes = [clip for track in live.song.tracks for clip in track.arrangement_clips
                 if not track.mute and not clip.muted]
        self.assertEqual(len(takes), 1)  # Only the second one is heard, and Redo kept the first one.
        kept = [clip for track in live.song.tracks if track.name == "Third Hand kept" for clip in track.arrangement_clips]
        self.assertAlmostEqual(kept[0].end_time, 8, delta=1)
        self.assertAlmostEqual(live.song.position, 0, places=3)
        self.assertTidy(live)

    def test_a_take_stops_at_the_end_of_the_song(self):
        live = self.set(played=32)
        backing = Track(live.live, "Backing", audio=True)
        backing.arrangement_clips = [Clip(live.live, backing, 0, 32, name="Song", file="song.wav")]
        live.song.tracks = [*live.song.tracks, backing]
        live.song.changed("tracks")
        live.run(3)
        self.tap(live, "recordTake", bars=0)
        self.until(live, "recording")
        self.until(live, "review")  # Nobody pressed Stop.
        clip, = self.keys.arrangement_clips
        self.assertTrue(32 <= clip.end_time <= 40, clip.end_time)
        self.tap(live, "keepTake")
        self.until(live, "idle")
        self.assertTidy(live)


if __name__ == "__main__":
    unittest.main()
