"""The mixer against a set that changes under the phone's finger: the real server, the real bridge, a stand-in for Live."""

import json
import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import live_picture
import performance
import server
import stagerig_bridge
import stagerig_follow
import stagerig_live
import stagerig_take
from api import Refused
from live_songs import LiveSongs
from tests import test_bridge
from tests.fake_live import LIVE_11, Cue, Device, pitch
from tests.test_follow import Set, delete, version_2_1
from tests.test_song_takes import SongsLive


class MixerCase(unittest.TestCase):
    maxDiff = 3000

    def set(self, *tracks, **options):
        live = Set(self, tracks, **options).run(2)
        live.sent.clear()
        return live

    def pads(self, live):
        """The pads as a phone gets them, by name. Of two with one name the later one wins."""
        return {row["raw_name"]: row for row in live.rig.get_snapshot()["tracks"]}

    def channels(self, live):
        return {row["name"]: row for row in live.rig.get_snapshot()["mix_tracks"]}

    def refused(self, code, status, do, *args, **intent):
        """The refusal, which has to be one that a page can act on."""
        with self.assertRaises(Refused) as caught:
            do(*args, **intent)
        self.assertEqual((caught.exception.code, caught.exception.status), (code, status), str(caught.exception))
        self.assertEqual(bool(caught.exception.retry), status == 503, "Whoever has to wait is told how long.")
        return str(caught.exception)

    def record_slot(self, live):
        """The player records into a slot of the Session."""
        live.song.tracks[0].clip_slots = [SimpleNamespace(clip=SimpleNamespace(is_recording=True))]

    def changes(self, live):
        """What Third Hand asked Live to change. Its questions don't count."""
        return [row for row in live.sent if not any(word in row[0] for word in ("/get/", "/start_listen/", "stat*", "/live/test"))
                and row[0] not in ("/stagerig/clips", "/stagerig/set", "/stagerig/return*", "/stagerig/soun*", "/stagerig/t*kes")]


class IdentityTests(MixerCase):
    def test_nothing_is_changed_for_a_place_without_an_identity(self):
        live = self.set("Piano", "Organ")
        for intent in (dict(type="setParam", param="volume", value=.1), dict(type="setParam", param="mute", value=True),
                       dict(type="setDeviceParam", device=0, param=1, value=9), dict(type="selectPatch"),
                       dict(type="selectPatch", identity="1/2"), dict(type="setParam", param="volume", value=.1, identity=None),
                       dict(type="selectPatch", identity="1/2", expectedName="Organ"),
                       dict(type="setParam", param="volume", value=.1, identity=["x"])):
            with self.subTest(intent=intent):
                self.refused("stale", 409, live.rig.perform, dict(intent, track=1))
        self.refused("stale", 409, live.do, "setParam", identity=self.channels(live)["Organ"]["identity"], param="volume", value=.1)
        self.assertEqual(self.changes(live), [])

    def test_a_pad_never_turns_on_the_track_that_took_its_place(self):
        """Two tracks have one name, so only the identity tells them apart."""
        live = self.set()
        live.song.tracks = [live.track("Keys", "Upper"), live.track("Keys", "Lower")]
        live.song.changed("tracks")
        live.run(2)
        upper, lower = live.song.tracks
        shown = live.rig.get_snapshot()["tracks"][0]
        self.assertEqual(shown["bus"], "Upper")
        # Live has moved them, and Third Hand doesn't know it yet: the number still means the same track.
        live.song.tracks = [lower, upper]
        live.song.changed("tracks")
        live.do("selectPatch", track=0, identity=shown["identity"], expectedName="Keys")
        live.run(.5)
        self.assertEqual((upper.arm, lower.arm), (True, False))
        # Now it knows, and the page still shows the old order.
        live.sent.clear()
        self.refused("stale", 409, live.do, "selectPatch", track=0, identity=shown["identity"], expectedName="Keys")
        self.assertEqual(self.changes(live), [])

    def test_a_page_of_the_version_before_says_only_the_name(self):
        """That is enough while no other track has it."""
        live = self.set("Piano", "Organ")
        live.do("selectPatch", track=1, expectedName="Organ")
        live.run(.1)
        self.assertEqual([t.arm for t in live.song.tracks], [False, True])
        self.refused("stale", 409, live.do, "selectPatch", track=0, expectedName="Organ")
        live.song.tracks[0].put("name", "Organ")
        live.run(.5)
        for place in (0, 1):
            self.refused("stale", 409, live.do, "selectPatch", track=place, expectedName="Organ")

    def test_only_what_live_has_can_be_changed(self):
        live = self.set("Piano")
        piano, main = live.meant(0), live.meant(self.channels(live)["Main"]["index"])
        for intent in (dict(main, param="mute", value=1), dict(piano, param="name", value=1), dict(piano, param=["pan"], value=1),
                       dict(piano, value=1)):
            with self.subTest(intent):
                self.refused("stale", 409, live.do, "setParam", **intent)
        for device, param in ((0, 9), (0, -1), (0, "1"), (0, None), (1, 1), ([0], 1), (None, 1)):
            with self.subTest(device=device, param=param):
                self.refused("stale", 409, live.do, "setDeviceParam", **piano, device=device, param=param, value=1)
        self.assertEqual(self.changes(live), [])

    def test_no_value_leaves_the_range_of_its_control(self):
        live = self.set("Piano")
        track, = live.song.tracks
        mixer, knob = track.mixer_device, track.devices[0].parameters[1]
        for param, control, values in (("volume", mixer.volume, ((7, 1), (-7, 0), (.5, .5))), ("pan", mixer.panning, ((7, 1), (-7, -1), (-.5, -.5)))):
            for value, becomes in values:
                live.do("setParam", **live.meant(0), param=param, value=value)
                live.run(.1)
                self.assertEqual(control.value, becomes, (param, value))
        for value, becomes in ((500, 127), (-5, 0), (64, 64)):
            live.do("setDeviceParam", **live.meant(0), device=0, param=1, value=value)
            live.run(.1)
            self.assertEqual(knob.value, becomes)

    def test_two_quick_taps_leave_one_sound_on(self):
        """The second comes before Third Hand has heard that the first one worked."""
        live = self.set("Piano", "Organ")
        with patch.object(live.rig, "_receive"):
            live.do("selectPatch", **live.meant(0))
            live.run(.05)
            self.assertEqual([t.arm for t in live.song.tracks], [True, False])
            live.do("selectPatch", **live.meant(1))
            live.run(.05)
        self.assertEqual([t.arm for t in live.song.tracks], [False, True])

    def test_panic_reaches_the_others_when_one_track_is_just_gone(self):
        live = self.set("Piano", "Organ", "Bass")
        for track in live.song.tracks:
            track.put("arm", True)
        live.run(.5)
        del live.rig.picture.controls[1, "arm"]
        live.do("panic")
        live.run(.2)
        self.assertEqual([t.arm for t in live.song.tracks], [False, True, False])

    def test_saved_sounds_are_found_by_name_and_never_by_place(self):
        live = self.set("Piano", "Organ", "Bass")
        with self.assertRaisesRegex(ValueError, "Save these sounds again"):
            live.do("recallSnapshot", armedIndices=[2])
        self.assertEqual(self.changes(live), [])
        piano, organ, bass = live.song.tracks
        live.song.tracks = [bass, organ, piano]
        live.song.changed("tracks")
        live.run(1)
        live.do("recallSnapshot", armedNames=["Piano"], armedIndices=[0], levels={"Piano": {"volume": .5}})
        live.run(.2)
        self.assertEqual([(t.name, t.arm) for t in live.song.tracks], [("Bass", False), ("Organ", False), ("Piano", True)])
        self.assertEqual((piano.mixer_device.volume.value, bass.mixer_device.volume.value), (.5, .85))

    def test_saved_sounds_leave_a_rack_alone_that_was_changed(self):
        live = self.set("Piano")
        track, = live.song.tracks
        levels = {"Piano": {"volume": .5, "macros": [{"rack": "Rack", "name": "Rack 2", "param": 2, "value": 80}]}}
        for rack, value, left in (("Rack", 80, ""), ("Other", 0, "left alone")):
            track.devices = [Device(live.live, rack, 3)]
            track.changed("devices")
            live.run(1)
            live.do("recallSnapshot", armedNames=["Piano"], levels=levels)
            live.run(.1)
            self.assertEqual((track.devices[0].parameters[2].value, track.arm), (value, True))
            self.assertIn(left, live.rig.performance.error)
            self.assertEqual(bool(left), bool(live.rig.performance.error))

    def test_without_the_picture_nothing_goes_by_place(self):
        """An older script, or one that is silent for the moment. Only Panic still reaches every track: it means them all."""
        live = self.set("Piano", "Organ")
        live.do("transpose", step=1)
        live.run(2).sent.clear()
        pads = self.pads(live)
        live.rig.picture = None
        live.rig._receive("/live/track/get/arm", [1, True])  # Armed in Live. It gets its key when the picture is there again.
        self.assertEqual([row["identity"] for row in self.pads(live).values()], ["osc/0/Piano", "osc/1/Organ"])
        for identity in (pads["Organ"]["identity"], self.pads(live)["Organ"]["identity"]):
            for intent in (dict(type="setParam", param="volume", value=.1), dict(type="selectPatch", expectedName="Organ"),
                           dict(type="setDeviceParam", device=0, param=1, value=9)):
                with self.subTest(intent=intent, identity=identity):
                    self.refused("waiting_for_live", 503, live.rig.perform, dict(intent, track=1, identity=identity))
        self.refused("waiting_for_live", 503, live.do, "recallSnapshot", armedNames=["Piano"])
        self.refused("waiting_for_live", 503, live.do, "transpose", step=1)
        self.assertEqual((self.changes(live), live.rig.get_snapshot()["transpose"]), ([], 1))
        live.do("panic")
        self.assertEqual([row for row in live.sent if row[0] == "/live/track/set/arm"],
                         [("/live/track/set/arm", 0, False), ("/live/track/set/arm", 1, False)])
        self.assertEqual([row["arm"] for row in self.pads(live).values()], [False, False])

    def test_a_cut_request_gets_a_sentence_and_changes_nothing(self):
        live = self.set("Piano")
        row = self.pads(live)["Piano"]
        for intent in ({"type": "setParam"}, {"type": "setParam", "track": 0, "identity": row["identity"]},
                       {"type": "setParam", "track": 0, "identity": row["identity"], "param": "volume", "value": "loud"},
                       {"type": "setParam", "track": 0, "identity": row["identity"], "param": "volume", "value": float("nan")},
                       {"type": "setParam", "track": 0, "identity": row["identity"], "param": "color", "value": 1},
                       {"type": "setDeviceParam", "track": 0, "identity": row["identity"]},
                       {"type": "setDeviceParam", "track": 0, "identity": row["identity"], "device": 0, "param": 99, "value": 1},
                       {"type": "selectPatch"}):
            with self.subTest(intent=intent):
                with self.assertRaises(Refused) as caught:
                    live.rig.perform(intent)
                self.assertRegex(str(caught.exception), r"^[A-Z].+\.$")  # A sentence, not what Python says.
                self.assertIn((caught.exception.code, caught.exception.status), (("bad_request", 400), ("stale", 409)))
        self.assertEqual(self.changes(live), [])

    def test_a_phone_waits_for_live_with_everything_that_only_live_can_do(self):
        live = self.set("Piano")
        live.rig.connected = False
        for kind, more in (("setTempo", dict(bpm=90)), ("play", {}), ("selectPatch", live.meant(0)), ("autoWrite", dict(on=True))):
            self.assertRegex(self.refused("waiting_for_live", 503, live.do, kind, **more), "^Waiting for Ableton Live")
        self.assertEqual(self.changes(live), [])
        for kind in ("panic", "sync"):
            live.do(kind)

    def test_no_packet_from_another_program_breaks_or_changes_anything(self):
        """Every program on this computer can send to Live. A packet is answered, whatever is in it."""
        live = self.set("Piano")
        before, answers = live.true(), []
        live.arrive = lambda address, args: answers.append(address)
        wishes = [dict(more, i=live.rig.picture.instance) for more in (
            dict(v=5), dict(v=[5]), dict(v=[["a", "b"]]), dict(v=[[1, None]]), dict(v=[], t=5), dict(v=[], t={"x": 1}),
            dict(id=None, name=None), dict(id=[1], name={}), dict(on="yes"), dict(on=[]))]
        packets = [(), (1,), ("x",), (1.5,), (1, 5), (1, 5, 5, 5), *((1, text) for text in ("", "{", "{}", "[]", "null", "5")),
                   *((1, json.dumps(wish)) for wish in wishes)]
        # A part of a sound that isn't there has no answer, and levels only come when there is something to hear.
        silent = ("/stagerig/panic", "/stagerig/set", "/stagerig/stems", "/stagerig/meters")
        for address in [address for address in live.live.manager.osc_server.handlers if address.startswith("/stagerig/")]:
            for packet in packets:
                answers.clear()
                if (address, packet) != ("/stagerig/panic", (1,)):
                    live.live.ask(address, *packet)
                    live.live.run(.02)
                    self.assertTrue(address in answers or address in silent, (address, packet))
        self.assertEqual((live.true(), live.live.errors), (before, []))
        live.survived = live.faults()[0]  # Most of them end in the script.


class HandshakeTests(MixerCase):
    """What Third Hand knows about the script in Live, also when one of the two is older."""

    def live(self, live):
        return live.rig.get_snapshot()["live"]

    def test_the_script_says_its_version_the_one_of_live_and_what_it_can(self):
        live = self.set("Piano")
        said = self.live(live)
        self.assertEqual((said["script"], said["major"], said["version"], said["update"]), (stagerig_bridge.SCRIPT, 12, "12.3.1", ""))
        self.assertEqual(live.rig.performance.script_health(), dict(said, state="ok", faults=0, last_fault=""))
        self.assertLessEqual({"automation", "gestures", "pan", "remove"}, set(said["can"]))
        self.assertEqual(live.rig.get_snapshot()["live_version"], "12.3")  # Pages of version 2.1 read this one.

    def test_what_this_live_lacks_is_not_offered(self):
        everything = {"automation", "gestures", "pan", "remove", "undo"}
        for word, needs in (("automation", ("Song.session_automation_record", "Song.re_enable_automation")), ("pan", ("Mixer.panning",)),
                            ("gestures", ("Parameter.begin_gesture",)), ("remove", ("Song.delete_track",)),
                            ("undo", ("Song.undo", "Song.redo", "Song.can_undo", "Song.can_redo"))):
            for lacks in needs:
                with self.subTest(lacks):
                    said = self.live(self.set("Piano", version=(14, 0, 0), missing=(lacks,)))
                    self.assertEqual((said["major"], set(said["can"]) & everything), (14, everything - {word}))

    def test_a_newer_script_may_say_less_than_this_one(self):
        live = Set(self, ["Piano"])
        live.live.manager.osc_server.handlers["/stagerig/stat_script"] = lambda args: (1, json.dumps({"script": "9.0", "more": [1]}))
        live.run(3)
        self.assertEqual(self.live(live), {"script": "9.0", "major": 0, "version": "", "view": "arrangement", "can": [], "update": ""})
        self.assertEqual(live.rig.performance.script_health()["faults"], 0)

    def test_a_newer_script_may_say_more_than_this_one(self):
        def facts(live):
            return {key: live.rig.get_snapshot()[key] for key in ("automation", "undo", "live", "transpose", "beats_per_bar")}
        newer = Set(self, ["Piano"])
        handlers = newer.live.manager.osc_server.handlers
        for address in ("/stagerig/status", *(address for address in handlers if address.startswith("/stagerig/stat_"))):
            handlers[address] = lambda args, handler=handlers[address]: (*handler(args), "more")
        newer.run(3)
        self.assertEqual(facts(newer), facts(self.set("Piano")))
        self.assertEqual(facts(newer)["automation"], {"auto": False, "armed": True, "overridden": False})

    def test_other_parts_of_the_script_say_what_they_can(self):
        with patch.object(stagerig_take.Take, "can", lambda take: ["stems"], create=True):
            self.assertIn("stems", self.live(self.set("Piano"))["can"])

    def test_the_mixer_goes_on_when_songs_do_not_work_in_this_live(self):
        with patch.object(stagerig_bridge, "Songs", side_effect=RuntimeError("Something is new in this Live")):
            live = self.set("Piano", "Organ")
        live.do("setParam", **live.meant(0), param="volume", value=.5)
        live.run(.1)
        self.assertEqual(live.song.tracks[0].mixer_device.volume.value, .5)
        live.do("deleteTrack", **live.meant(1), name="Organ")
        live.run(.2)
        self.assertEqual([track.name for track in live.song.tracks], ["Piano"])
        self.assertEqual(live.rig.performance.script_health()["faults"], 1)
        live.survived = 1

    def test_lost_packets_do_not_make_it_an_older_script(self):
        """Several answers come at once at the start, so all of them can get lost together."""
        live, said = Set(self, ["Piano"]), set()
        arrive, start = live.arrive, live.live.now
        live.arrive = lambda address, args: (
            None if address == "/stagerig/stat_script" and live.live.now < start + 1.5 else arrive(address, args))
        for _ in range(40):
            live.run(.1)
            said.add((self.live(live) or {}).get("script"))
        self.assertEqual(said, {None, stagerig_bridge.SCRIPT})

    def test_nothing_is_tried_before_the_script_and_the_set_are_known(self):
        for lost in ("/stagerig/stat_script", "/stagerig/stat_follow"):
            live = Set(self, ["Piano"])
            live.arrive = lambda address, args, arrive=live.arrive: None if address == lost else arrive(address, args)
            live.run(1)
            with self.subTest(lost), self.assertRaisesRegex(Refused, "Still reading your Live set") as caught:
                live.do("undoLive", id=1)
            error = caught.exception
            self.assertEqual((error.code, error.status, error.retry), ("waiting_for_live", 503, 1))

    def test_a_status_that_failed_in_live_changes_nothing(self):
        live = self.set("Piano")
        picture, before = live.rig.picture, live.rig.get_snapshot()
        live.rig._receive("/stagerig/stat_follow", [0, "Live couldn't complete that action."])
        self.assertIs(live.rig.picture, picture)
        self.assertEqual(live.rig.get_snapshot(), before)

    def test_the_log_tells_what_was_decided_and_never_the_name_of_a_track(self):
        live = Set(self, ["Piano", "Organ"]).run(3)
        organ = self.channels(live)["Organ"]
        for kind, more in (("autoWrite", dict(on=True)), ("reenableAutomation", {}),
                           ("deleteTrack", dict(track=organ["index"], identity=organ["identity"], name="Organ")),
                           ("undoLive", None)):
            more = dict(id=live.rig.get_snapshot()["undo"]["id"]) if more is None else more
            self.assertEqual(live.do(kind, **more), {"ok": True})
            live.run(1)
        told = [call for call in server.obs.log.mock_calls if call.args[0].startswith(("live-", "automation-", "track-"))]
        self.assertEqual(told, [
            unittest.mock.call("live-followed", instance=live.rig.picture.instance),
            unittest.mock.call("live-script", reason="ok", script=stagerig_bridge.SCRIPT, live=[12, 3, 1], can=self.live(live)["can"]),
            unittest.mock.call("automation-tapped", reason="autoWrite", on=True),
            unittest.mock.call("automation-tapped", reason="reenableAutomation", on=None),
            unittest.mock.call("track-deleted", reason="tapped", role="instrument"),
            unittest.mock.call("live-undone", reason="tapped")])
        self.assertNotIn("Organ", str(server.obs.log.mock_calls))

    def test_what_this_live_can_not_do_is_said_and_what_an_update_brings_as_well(self):
        live = self.set("Piano", missing=("Song.undo",))
        with self.assertRaisesRegex(ValueError, "This version of Ableton Live can't do that."):
            live.do("undoLive", id=1)
        live.rig.osc_install = {"status": "updated", "fingerprint": "new"}
        self.assertEqual(self.refused("waiting_for_live", 503, live.do, "undoLive", id=1), performance.UPDATE)

    def test_what_was_lost_at_the_start_reaches_the_phones_as_soon_as_it_is_there(self):
        for lost, name in (("/stagerig/stat_script", "live"), ("/stagerig/stat_shift", "transpose")):
            live, told = Set(self, ["Piano"]), []
            arrive = live.arrive
            live.arrive = lambda address, args, arrive=arrive: None if address == lost else arrive(address, args)
            live.run(1.9)
            with self.subTest(lost):
                self.assertIsNone(live.rig.get_snapshot()[name])
                live.rig._schedule_broadcast = lambda immediate=False: told.append(live.rig.get_snapshot()[name])
                live.arrive = arrive
                live.run(1)
                self.assertEqual([value is None for value in told], [False])

    def test_nothing_is_said_before_live_is_known(self):
        live = Set(self, ["Piano"])
        self.assertIsNone(self.live(live))
        live.rig.connected = True
        live.rig.osc_install = {"status": "updated", "fingerprint": "new"}
        self.assertFalse(live.rig.performance.poll())
        self.assertIn("Still reading", self.refused("waiting_for_live", 503, live.do, "autoWrite", on=True))
        live.run(2)
        live.rig.connected = False
        self.assertIsNone(self.live(live))

    def test_an_older_script_can_nothing_new_and_everything_else_goes_on(self):
        live = Set(self, ["Piano", "Organ"])
        version_2_1(live)
        live.run(6)
        self.assertEqual(self.live(live), {"script": "", "major": 12, "version": "12.3", "view": "", "can": [], "update": ""})
        self.assertEqual(live.rig.performance.script_health()["state"], "old")
        live.do("setParam", **live.meant(1), param="volume", value=.3)
        live.song.put("tempo", 93.0)
        live.song.cue_points = [Cue(live.live, "Verse", 16.0)]
        live.run(4)
        state = live.rig.get_snapshot()
        self.assertAlmostEqual(live.song.tracks[1].mixer_device.volume.value, .3, places=5)
        self.assertEqual((state["tempo"], [c["name"] for c in state["locators"]], state["performance_error"]), (93.0, ["Verse"], ""))
        self.assertEqual(live.live.errors, [])

    def test_an_older_script_is_asked_again_when_another_set_is_opened(self):
        """Live starts its scripts again then, and the new ones don't know who was listening."""
        live = Set(self, ["Piano"])
        ears = version_2_1(live)
        live.run(4)
        ears.clear()
        live.rig.request_full_sync("another-set")
        live.run(3)
        self.assertEqual(set(ears), {"beat", "record_mode", "metronome", "tempo", "is_playing"})

    def test_abletonosc_alone_counts_as_an_older_script(self):
        live = Set(self, ["Piano"])
        version_2_1(live)
        handlers = live.live.manager.osc_server.handlers
        for address in [a for a in handlers if a.startswith("/stagerig/")]:
            del handlers[address]
        handlers["/live/test"] = lambda args: ("ok",)
        live.run(8)
        self.assertEqual((self.live(live)["script"], self.live(live)["can"]), ("", []))

    def test_an_older_app_gets_the_answers_it_knows(self):
        """It takes every row for a regular track, and it stops at a control whose name it doesn't know."""
        live = self.set("Piano", returns=("A-Reverb", "B-Delay", "C-Chorus"))
        got = {}
        live.rig, live.arrive = None, lambda address, args: got.setdefault(address, args)
        live.live.manager.disconnect()  # Live has just started its scripts again, so nothing has asked before.
        live.live.manager = type(live.live.manager)(live.live)
        stagerig_bridge.attach(live.live.manager)
        live.live.ask("/stagerig/stat*")
        live.live.ask("/stagerig/set")
        live.live.run(.2)
        self.assertEqual([type(x) for x in got["/stagerig/status"]], [int] * 8)
        self.assertEqual(got["/stagerig/stat_follow"][6], 1)
        track, = json.loads(got["/stagerig/set"][1])["tracks"]
        self.assertEqual((track["t"], track["name"]), (0, "Piano"))
        self.assertEqual(set(track["c"]), {"volume", "arm", "mute", "solo", "send0", "send1"})
        self.assertEqual(live.live.errors, [])
        del live.arrive
        live.open()  # The new one again
        live.run(2)
        self.assertLessEqual({"send_c", "pan"}, set(self.channels(live)["Piano"]))
        self.assertIn("Main", self.channels(live))

    def test_the_phone_says_once_that_live_has_to_be_opened_again(self):
        """The new script lies on the disk, and the Live that is open still runs the one before."""
        live, told = self.set("Piano"), []
        live.rig._schedule_broadcast = lambda immediate=False: told.append(live.rig.performance.error)
        live.rig.osc_install = {"ok": True, "status": "updated", "fingerprint": "new"}
        live.run(3)
        self.assertEqual(told, [performance.UPDATE])
        state = live.rig.get_snapshot()
        self.assertEqual(state["live"]["update"], "Close Ableton Live and open it again to finish the update.")
        self.assertEqual(state["performance_error"], state["live"]["update"])
        self.assertEqual(live.rig.performance.script_health()["state"], "restart_live")
        live.rig.performance.error = ""
        live.run(5)
        self.assertEqual(live.rig.performance.error, "")
        for status in ("custom_script", "linked_script", "bundle_invalid"):  # Nobody has put a newer one there.
            live.rig.osc_install["status"] = status
            self.assertEqual(self.live(live)["update"], "", status)
        for status in ("already_installed", "installed_offline", "live_running"):
            live.rig.osc_install["status"] = status
            self.assertEqual(self.live(live)["update"], performance.UPDATE, status)
        live.rig.osc_install = {"status": "already_installed"}  # The program has no script of its own to compare with.
        self.assertEqual(self.live(live)["update"], "")

    def test_the_same_files_need_no_restart(self):
        place = tempfile.TemporaryDirectory()
        self.addCleanup(place.cleanup)
        folder = Path(place.name)
        (folder / ".stagerig-managed").write_text("f" * 64, encoding="ascii")
        with patch.object(stagerig_bridge, "__file__", str(folder / "stagerig_bridge.py")):
            live = Set(self, ["Piano"])
        # What lies there now doesn't count. Live has loaded what was there when it started.
        (folder / ".stagerig-managed").write_text("e" * 64, encoding="ascii")
        live.rig.osc_install = {"ok": True, "status": "already_installed", "fingerprint": "f" * 64}
        live.run(3)
        self.assertEqual((self.live(live)["update"], live.rig.performance.error), ("", ""))
        live.rig.osc_install["fingerprint"] = "e" * 64
        self.assertEqual(self.live(live)["update"], performance.UPDATE)

    def test_another_live_gets_the_script_as_soon_as_it_is_closed(self):
        """Two Lives can have a User Library each. The one that is open now is up to date, the other one was open too."""
        live = self.set("Piano")
        live.rig.osc_install = {"ok": True, "status": "already_installed", "others": ["live_running"]}
        done = {"ok": True, "status": "already_installed", "others": ["updated"]}
        with patch.object(server.ableton_setup, "live_running", return_value=True) as running, \
                patch.object(server, "ensure_ableton_osc_installed", return_value=done) as install:
            live.run(3)
            install.assert_not_called()
            running.return_value = False
            live.run(3)
            install.assert_called_once()
        self.assertEqual(live.rig.osc_install, done)

    def test_errors_that_the_script_survives_are_counted_and_the_last_one_is_told(self):
        live = self.set("Piano")
        self.assertEqual(live.rig.performance.script_health()["faults"], 0)
        with patch.object(stagerig_follow.Follow, "_tidy", side_effect=KeyError("the name of a private track")):
            live.run(.03)
        live.run(1.5)
        health = live.rig.performance.script_health()
        self.assertEqual((health["state"], health["faults"]), ("ok", 3))
        self.assertRegex(health["last_fault"], r"^KeyError, \w+\.py line \d+$")
        self.assertNotIn("private", json.dumps(health) + str(server.obs.mock_calls))
        live.do("setParam", **live.meant(0), param="volume", value=.5)
        live.run(.2)
        self.assertEqual(live.song.tracks[0].mixer_device.volume.value, .5)  # Everything else goes on.
        with patch.object(stagerig_follow.Control, "write", side_effect=KeyError("the name of a private track")):
            live.do("setParam", **live.meant(0), param="volume", value=.6)
            live.run(3)
        self.assertEqual((live.rig.performance.script_health()["faults"], live.rig.performance.error),
                         (4, "Live couldn't complete that action. Check the track and try again."))
        live.run(3)
        # The log gets what is new once, and not every second. The script itself is the same all the time.
        told = [call.args[0] for call in server.obs.record_live_error.call_args_list]
        self.assertEqual(len(told), len(set(told)), told)
        self.assertEqual([text[:text.index(",")] for text in told[-2:]],
                         ["The script in Live went on after an error (%d so far): KeyError" % count for count in (3, 4)])
        self.assertEqual([call.args[0] for call in server.obs.log.call_args_list].count("live-script"), 1)
        live.survived = 4

    def test_errors_that_a_part_of_the_script_only_writes_into_its_log_count_too(self):
        log = logging.getLogger("abletonosc")
        before = list(log.handlers)
        live = self.set("Piano")
        for text, error in (("Third Hand couldn't write a take down: %s", "the name of a private track"),
                            ("AbletonOSC: Non-fatal socket error: %s", "Third Hand is closed")):
            try:
                raise RuntimeError(error)
            except RuntimeError as caught:
                log.warning(text, caught)
        log.warning("Third Hand says something that is no error")
        live.run(1.2)
        health = live.rig.performance.script_health()
        self.assertEqual(health["faults"], 1)
        self.assertRegex(health["last_fault"], r"^RuntimeError, test_mixer.py line \d+$")
        live.survived = 1

        def deep():
            raise LookupError
        line = deep.__code__.co_firstlineno + 1
        try:
            deep()
        except LookupError:
            log.warning("Third Hand couldn't do it")
        live.run(1.2)
        self.assertEqual(live.rig.performance.script_health()["last_fault"], "LookupError, test_mixer.py line %d" % line)
        live.survived = 2
        live.live.manager.disconnect()  # Live starts its scripts again when a MIDI device comes or goes.
        self.assertEqual(log.handlers, before)


class FaderTests(MixerCase):
    """Fingers are fast and packets can get lost. What counts is where the finger left the control."""

    def puts(self, live):
        return [json.loads(row[2])["v"] for row in live.sent if row[0] == "/stagerig/put"]

    def test_all_fingers_share_sixty_packets_a_second_and_every_last_value_goes_out(self):
        """With the real clock and a thread for each finger, as the web server has them."""
        rig, sent = server.RigController.__new__(server.RigController), []
        rig.lock, rig.performance = threading.RLock(), SimpleNamespace(error="")
        rig.send_osc = lambda address, number, text: sent.append((time.perf_counter(), json.loads(text)["v"], dict(picture.moves)))
        picture = rig.picture = live_picture.LivePicture(rig, 1, 0)
        for n in range(6):
            picture.controls[n, "volume"], picture.places[n] = n, ({}, "volume")

        def finger(n):
            for step in range(1, 31 + n):
                with rig.lock:
                    move = rig._move({"touch": 1}, n, "volume", step)
                rig._let_go(move)
        fingers = [threading.Thread(target=finger, args=(n,), daemon=True) for n in range(6)]
        for thread in fingers:
            thread.start()
        for thread in fingers:
            thread.join(20)
        self.assertLessEqual(len(sent), (sent[-1][0] - sent[0][0]) * 60 + 2)
        last = {}
        for _, values, waiting in sent:
            last.update(values)
            self.assertFalse(waiting)  # A packet takes along what every finger has.
        self.assertLess(len(sent), sum(last.values()))  # So they need fewer packets than they made moves.
        self.assertEqual(last, {n: 30 + n for n in range(6)})

    def test_a_slow_finger_waits_for_nothing(self):
        live = self.set("Piano")
        for value in (.5, .4):
            before = live.live.now
            live.do("setParam", **live.meant(0), param="volume", value=value)
            self.assertEqual(live.live.now, before)
            live.run(.1)
        self.assertEqual(len(self.puts(live)), 2)

    def test_the_last_value_arrives_also_if_its_packet_is_lost(self):
        live = self.set("Piano", "Organ", "Bass")
        piano, organ, bass = live.song.tracks
        live.do("setParam", **live.meant(0), param="volume", value=.5)
        live.run(.1)
        live.lost = 1.0
        live.do("setParam", **live.meant(0), param="volume", value=.3)
        live.do("setParam", **live.meant(1), param="mute", value=True)
        live.do("setParam", **live.meant(2), param="volume", value=.3)
        live.run(.2)
        live.lost = 0.0
        live.do("setParam", **live.meant(1), param="mute", value=False)  # This wish is newer than the lost one.
        live.song.tracks = [piano, organ]
        delete(bass)
        live.song.changed("tracks")
        live.run(3)
        self.assertAlmostEqual(piano.mixer_device.volume.value, .3, places=5)
        self.assertFalse(organ.mute)
        self.assertEqual((live.rig.performance.error, live.rig.picture.waiting), ("", {}))
        live.sent.clear()
        live.run(5)
        self.assertEqual(self.puts(live), [])  # Once is enough.

    def test_an_answer_that_is_lost_does_no_harm(self):
        live = self.set("Piano")
        volume = live.song.tracks[0].mixer_device.volume
        live.do("setParam", **live.meant(0), param="volume", value=.3)
        live.lost = 1.0  # Only the way back: the request is in Live already.
        live.run(.1)
        live.lost = 0.0
        live.run(3)
        self.assertAlmostEqual(volume.value, .3, places=5)
        self.assertEqual((live.rig.performance.error, self.channels(live)["Piano"]["volume"]), ("", .3))

    def test_the_player_hears_of_it_when_live_never_answers(self):
        live, told = self.set("Piano"), []
        live.live.manager.osc_server.handlers["/stagerig/put"] = lambda args: None
        live.do("setParam", **live.meant(0), param="mute", value=True)
        live.rig._schedule_broadcast = lambda immediate=False: told.append(live.rig.performance.error)
        live.run(2.5)
        self.assertEqual((live.rig.performance.error, told), ("", []))
        live.run(2.5)
        self.assertEqual((live.rig.performance.error, live.rig.picture.waiting), (live_picture.NO_ANSWER, {}))
        self.assertEqual(told, [live_picture.NO_ANSWER])

    def test_a_switch_never_overtakes_the_fader_before_it(self):
        live = self.set("Piano")
        picture = live.rig.picture
        for step in (.6, .5):
            picture.flush(picture.move(0, "volume", step))
        self.assertEqual(len(self.puts(live)), 1)  # The second one waits for its turn.
        live.do("setParam", **live.meant(0), param="mute", value=True)
        self.assertEqual([[value for _, value in values] for values in self.puts(live)], [[.6], [.5], [True]])

    def test_a_move_ends_with_the_set_or_the_track_it_was_for(self):
        live = self.set("Piano", "Organ")
        piano, organ = live.song.tracks
        live.do("setParam", **live.meant(0), param="volume", value=.6)
        live.run(.01)
        live.rig._move({}, 0, "volume", .1)
        move = live.rig._move({}, 1, "volume", .2)
        self.assertGreater(live.rig.picture.flush(move[1]), 0)
        live.song.tracks = [organ]
        delete(piano)
        live.song.changed("tracks")
        live.run(.2)
        live.rig._let_go(move)
        live.run(.1)
        self.assertAlmostEqual(organ.mixer_device.volume.value, .2, places=5)  # The other finger isn't disturbed.
        self.assertEqual(live.rig.performance.error, "")

        def another_set(seconds):
            self.assertIsNotNone(live.rig.picture, "It waits for a set that is gone.")
            live.rig.picture = None
        live.do("setParam", **live.meant(0), param="volume", value=.6)
        with patch.object(time, "sleep", another_set):
            live.rig._let_go(live.rig._move({}, 0, "volume", .1))  # It ends, and nothing is sent to a set that is gone.
        self.assertEqual([[value for _, value in values] for values in self.puts(live)][-1], [.6])


class Songs:
    """What counts of song.py here: every packet and every second reach LiveSongs. Songs are numbers."""
    seq = rev = 0

    def __init__(self, rig):
        self.live = LiveSongs(rig.send_osc, self, lambda: None)
        self.receive, self.poll, self.sync, self.reset, self.close = (
            self.live.receive, self.live.poll, self.live.sync, self.live.reset, lambda: None)

    def version(self, n):
        return dict(id=n, file="StageRig-%012x.wav" % int(n), title="Song " + n, artist="", key="C", revision="", bytes=16,
                    seconds=30, bpm=120, beats=60, meter=[4, 4])

    def by_file(self, name):
        return str(int(name[9:21], 16))

    def about(self, n):
        return dict(recording="r" + n[0], pitch=0)


class SongSet(Set):
    """A set that songs can be loaded into."""
    LIVE = SongsLive

    def open(self):
        super().open()
        self.rig.keys_read = False
        self.rig._load_keys()
        self.rig.use_songs(Songs(self.rig))
        self.rig.songs.live.tuned, self.rig.songs.live.on = self.rig.performance.tuned, self.rig.performance.song_is_on

    def load(self, n, go="play"):
        self.rig.songs.live.perform("chooseSong", {"request": "t%d" % len(self.sent), "id": n, "go": go})
        self.run(1)
        assert self.rig.songs.live.active_id() == n, self.rig.songs.live.state()
        return self


class SongKeyTests(MixerCase):
    """Key and octaves belong to the song that is on."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        folder = Path(home.name, "Music", "Third Hand")
        folder.mkdir(parents=True)
        for n in (1, 2, 11):
            (folder / ("StageRig-%012x.wav" % n)).write_bytes(bytes(16))
        self.file = Path(home.name, "song_keys.json")
        for patcher in (patch.dict("os.environ", HOME=home.name, USERPROFILE=home.name), patch.object(server, "KEYS_PATH", str(self.file)),
                        patch("stagerig_songs.log")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def band(self, **options):
        live = self.live = SongSet(self, **options)
        piano, bass = live.track("Piano", "Upper", armed=True), live.track("Bass", "Lower", armed=True)
        live.song.tracks = [piano, bass, live.track("Organ", "Upper")]
        live.song.changed("tracks")
        self.first = []  # What was heard when Live started
        start = live.song.start_playing

        def listen():
            self.first.append(self.heard())
            start()
        live.song.start_playing = listen
        return live.run(3)

    def heard(self):
        return [sum(d.parameters[1].value for d in t.devices if d.class_name == "MidiPitcher") for t in self.live.song.tracks[:3]]

    def shown(self):
        state = self.live.rig.get_snapshot()
        return state["transpose"], [bus["octave"] for bus in state["buses"]]

    def tap(self, kind, **intent):
        self.live.do(kind, **intent)
        self.live.run(.1)

    def test_a_song_starts_at_0_and_brings_its_key_back_before_its_first_note(self):
        live = self.band()
        self.tap("transpose", step=1)  # For playing without a song
        live.load("1")
        self.assertEqual((self.first, self.shown()), ([[0, 0, 0]], (0, [0, 0])))
        for _ in range(3):
            self.tap("transpose", step=-1)
        self.tap("octave", bus="Lower", step=1)
        live.load("2")
        self.assertEqual((self.first[1:], self.shown()), ([[0, 0, 0]], (0, [0, 0])))
        self.tap("octave", bus="Upper", step=1)
        live.load("1")
        self.assertEqual((self.first[2:], self.shown()), ([[-3, 9, 0]], (-3, [0, 1])))
        live.load("2")
        self.assertEqual((self.first[3:], self.shown()), ([[12, 0, 0]], (0, [1, 0])))
        live.song.stop()
        live.run(.2)
        live.rig.songs.live.perform("closeSong", {})
        live.run(1)
        self.assertEqual((self.heard(), self.shown()), ([1, 1, 0], (1, [0, 0])))
        self.assertEqual((live.rig.performance.error, live.live.errors), ("", []))

    def test_the_key_of_a_song_is_kept_on_this_pc(self):
        live = self.band().load("1", go="stop")
        for _ in range(2):
            self.tap("transpose", step=1)
        live.run(1)
        self.assertEqual(json.loads(self.file.read_text("utf-8")), {"r1 +0": [2, {}]})
        for track in live.song.tracks[:3]:  # The set was closed without saving.
            for device in track.devices:
                if device.class_name == "MidiPitcher":
                    device.name, device.parameters[1].value = "Third Hand Pitch", 0
        live.open()
        live.run(3)
        self.assertEqual((self.heard(), self.shown()), ([2, 2, 0], (2, [0, 0])))
        live.load("2", go="stop").load("11", go="stop")  # A better version of song 1: the same recording
        self.assertEqual(self.shown()[0], 2)

    def test_the_file_of_keys_is_written_once_for_a_change(self):
        live = self.band().load("1", go="stop")
        self.tap("transpose", step=1)
        live.run(1)
        self.file.unlink()
        live.run(2)
        self.assertFalse(self.file.exists())

    def test_a_set_that_was_saved_with_a_key_keeps_it(self):
        """In version 2.1 the key was for all songs."""
        for semitones, name, shown in ((5, "Third Hand Pitch (key +5, octave +0)", (5, [0, 0])),
                                       (12, "Third Hand Pitch (key +0, octave +1)", (0, [1, 0]))):
            with self.subTest(name):
                self.file.unlink(missing_ok=True)
                live = self.band().load("1", go="stop")
                track = live.song.tracks[0]
                track.devices = [pitch(live.live, semitones, name), *track.devices]
                track.changed("devices")
                live.open()
                live.run(3)
                self.assertEqual((self.heard()[0], self.shown()), (semitones, shown))
                live.load("2", go="stop")
                self.assertEqual((self.heard()[0], self.shown()), (0, (0, [0, 0])))
                live.load("1", go="stop")
                self.assertEqual((self.heard()[0], self.shown()), (semitones, shown))

    def test_a_song_that_live_brings_on_by_itself_gets_its_key_too(self):
        live = self.band().load("1", go="stop")
        self.tap("transpose", step=1)
        one = live.song.tracks[-1]
        one.mixer_device.volume.value = .5  # The player has worked on it, so it stays when the next song comes.
        live.load("2", go="stop")
        live.song.tracks[-1].mute, one.mute = True, False  # He changes the song in Live.
        live.run(1.5)
        self.assertEqual((live.rig.songs.live.active_id(), self.heard(), self.shown()[0]), ("1", [1, 1, 0], 1))

    def test_the_key_belongs_to_the_song_also_while_its_tempo_is_wrong(self):
        live = self.band().load("1", go="stop")
        live.song.put("tempo", 100)  # The player changed it in Live. A while later Third Hand starts.
        live.run(1)
        live.open()
        live.run(3)
        self.tap("transpose", step=1)
        live.load("2", go="stop")
        self.assertEqual(self.shown()[0], 0)
        live.load("1", go="stop")
        self.assertEqual(self.shown()[0], 1)

    def test_no_key_changes_in_the_middle_of_a_recording(self):
        live = self.band().load("1", go="stop")
        self.tap("transpose", step=1)
        live.rig.performance.recording = True
        live.rig.performance.song_is_on("r2 +0")
        self.assertEqual(self.shown()[0], 1)
        live.rig.performance.recording = False
        live.rig.performance.song_is_on("r2 +0")
        self.assertEqual(self.shown()[0], 0)

    def test_the_next_song_begins_without_the_notes_of_the_last_one(self):
        midi = self.band().live.manager.midi
        self.live.load("1")
        self.assertEqual(len(midi), 32)
        self.live.load("2")  # It also stops the first one. Once is enough.
        self.assertEqual(len(midi), 64)
        self.live.song.stop()
        self.live.run(1).load("2")  # The same one again
        self.assertEqual(len(midi), 96)

    def test_a_key_that_live_refuses_is_said_and_not_forgotten(self):
        live = self.band().load("1", go="stop")
        self.tap("transpose", step=1)
        live.load("2", go="stop")
        live.song.tracks[0].devices[0].is_active = False
        live.load("1", go="stop")
        self.assertIn("Turn on the Third Hand Pitch effect on Piano", live.rig.performance.error)
        self.assertEqual(self.heard(), [0, 0, 0])
        live.song.tracks[0].devices[0].is_active = True
        live.load("2", go="stop").load("1", go="stop")
        self.assertEqual(self.heard(), [1, 1, 0])

    def test_an_older_script_keeps_one_key_for_all_songs(self):
        live = self.live = SongSet(self)
        version_2_1(live)
        live.song.tracks = [live.track("Piano", "Upper", armed=True)]
        live.song.changed("tracks")
        live.run(6)
        self.tap("transpose", step=1)
        live.rig.performance.song_is_on("r1 +0")
        live.run(1)
        self.assertEqual((self.shown()[0], self.heard()), (1, [1]))
        self.assertFalse(self.file.exists())
        self.file.write_text('{"r1 +0": [5, {}]}', "utf-8")  # From an evening with the newer script
        live.open()
        for _ in range(30):
            live.rig.performance.song_is_on("r1 +0")  # Its songs can answer before anything else does.
            live.run(.1)
        self.assertEqual((self.shown()[0], self.heard()), (1, [1]))

    def test_the_key_without_a_song_stays_in_its_set(self):
        live = self.band()
        self.tap("transpose", step=1)
        live.run(1)
        self.assertEqual(json.loads(self.file.read_text("utf-8")), {})  # The set itself remembers it.
        for track in live.song.tracks:  # Another set, saved with key +5
            for device in track.devices:
                if device.class_name == "MidiPitcher":
                    device.parameters[1].value = 5
        live.rig.performance.reset()
        live.run(3)
        self.assertEqual((self.heard(), self.shown()[0]), ([5, 5, 0], 5))

    def test_the_phone_shows_the_key_of_the_song_also_before_a_sound_is_on(self):
        self.file.write_text('{"r1 +0": [2, {"Upper": 1}]}', "utf-8")
        live = self.band()
        for track in live.song.tracks:
            track.put("arm", False)
        live.run(1)
        told = []
        live.rig._schedule_broadcast = lambda immediate=False: told.append(self.shown())
        live.rig.performance.song_is_on("r1 +0")
        self.assertEqual((self.heard(), told), ([0, 0, 0], [(2, [1, 0])]))

    def test_a_song_that_waits_for_the_end_of_the_program_keeps_its_key(self):
        live = self.band().load("1", go="stop")
        live.do("transpose", step=1)
        live.rig.tell_songs("close")
        self.assertEqual(json.loads(self.file.read_text("utf-8")), {"r1 +0": [1, {}]})

    def test_no_track_goes_while_a_song_is_made_ready(self):
        live = self.band()
        organ = self.channels(live)["Organ"]
        for says, tracks in (("Wait until the song is ready, then try again.", 4), ("", 3)):
            if says:
                live.rig.songs.live.perform("chooseSong", {"request": "t", "id": "1", "go": "play"})
                live.run(.05)
            live.do("deleteTrack", track=organ["index"], identity=organ["identity"], name="Organ")
            live.run(2)
            self.assertEqual((live.rig.performance.error, len(live.song.tracks)), (says, tracks))

    def test_many_sounds_don_t_make_the_request_too_big_for_live(self):
        self.file.write_text('{"r1 +0": [-11, {"Upper": -4}]}', "utf-8")
        live = self.band()
        live.live.most_tracks = 300
        live.song.tracks = live.song.tracks + [live.track("Pad %d" % n, "Upper", armed=True) for n in range(200)]
        live.song.changed("tracks")
        live.run(3).load("1")
        order, = [args[1] for address, *args in live.sent if address == "/stagerig/song"]
        self.assertLess(len(order) + 300 * 16, 7600)  # The names of 300 songs that have to stay can come on top.
        self.assertEqual({sum(d.parameters[1].value for d in t.devices if d.class_name == "MidiPitcher") for t in live.song.tracks[3:203]},
                         {-59})

    def test_a_song_also_loads_while_the_picture_of_the_set_is_missing(self):
        self.file.write_text('{"r1 +0": [2, {}]}', "utf-8")
        live = self.band()
        live.rig.picture = None
        live.load("1").run(3)
        self.assertEqual((live.song.running, self.heard()), (True, [2, 2, 0]))

    def program(self):
        with patch.object(server, "DEMO", False), patch.object(server, "obs"), patch.object(server, "socket"), \
                patch.object(server, "ensure_ableton_osc_installed", return_value={}), \
                patch.object(server.ableton_setup, "live_program", return_value=None), \
                patch.object(server.RigController, "_load_data"), patch.object(server, "Songs"), \
                patch.object(server.threading, "Thread"):
            return server.RigController()

    def test_the_program_reads_the_keys_when_it_starts(self):
        self.file.write_text('{"r1 +0": [2, {}]}', "utf-8")
        rig = self.program()
        self.assertEqual(rig.performance.keys, {"r1 +0": [2, {}]})
        self.assertEqual((rig.songs.live.tuned, rig.songs.live.on), (rig.performance.tuned, rig.performance.song_is_on))

    def test_keys_that_are_locked_when_the_program_starts_are_not_replaced(self):
        self.file.write_text('{"r1 +0": [2, {}]}', "utf-8")
        with patch.object(server, "open", side_effect=PermissionError("locked"), create=True):
            rig = self.program()
        rig.performance.keys["r2 +0"], rig.performance.new_keys = [1, {}], True
        rig._save_keys()
        self.assertEqual(json.loads(self.file.read_text("utf-8")), {"r1 +0": [2, {}], "r2 +0": [1, {}]})

    def test_the_demo_has_a_key_per_song_and_leaves_the_file_alone(self):
        self.file.write_text('{"one": [5, {}]}', "utf-8")
        with patch.object(server, "DEMO", True), patch.object(server, "obs"), patch.object(server.threading, "Thread"), \
                patch.object(server, "ensure_ableton_osc_installed", return_value={}):
            rig = server.RigController()
            keys = []
            self.assertEqual(rig.songs.live.tuned, rig.performance.tuned)
            for song in ("one", "two", "one"):
                rig.songs.live.on(song)
                keys.append(rig.performance.transpose)
                rig.perform({"type": "transpose", "step": 1})
            self.assertEqual(keys, [0, 0, 1])
            rig.tell_songs("close")
        self.assertEqual(self.file.read_text("utf-8"), '{"one": [5, {}]}')

    def test_a_file_of_keys_that_is_locked_for_a_moment_loses_nothing(self):
        """A virus scanner or a cloud drive can hold it, at the start as well as later."""
        self.file.write_text('{"r1 +0": [2, {}], "r2 +0": [3, {}]}', "utf-8")
        with patch.object(server, "open", side_effect=PermissionError("locked"), create=True):
            live = self.band().load("1", go="stop")
            self.tap("transpose", step=1)
            live.run(3)
            self.assertEqual((self.shown()[0], self.file.read_text("utf-8")), (1, '{"r1 +0": [2, {}], "r2 +0": [3, {}]}'))
        live.run(2)
        self.assertEqual(json.loads(self.file.read_text("utf-8")), {"r1 +0": [1, {}], "r2 +0": [3, {}]})
        with patch.object(server, "atomic_write_json", side_effect=PermissionError("locked")):
            self.tap("transpose", step=1)
            live.run(3)
        live.run(2)
        self.assertEqual(json.loads(self.file.read_text("utf-8")), {"r1 +0": [2, {}], "r2 +0": [3, {}]})
        live.load("2", go="stop")
        self.assertEqual(self.shown()[0], 3)
        live.logged = ["load-keys", "save-keys"]

    def test_a_damaged_file_of_keys_stops_nothing(self):
        for text in ("{", "[]", '{"r1 +0": 3}', '{"r1 +0": ["x", {}]}'):
            self.file.write_text(text, "utf-8")
            live = self.band().load("1", go="stop")
            self.tap("transpose", step=1)
            self.assertEqual(self.shown()[0], 1, text)
            live.run(1)
            self.assertEqual(json.loads(self.file.read_text("utf-8")), {"r1 +0": [1, {}]})
            live.logged = ["load-keys"]
        self.file.write_text('{"r1 +0": [40, {"Upper": -9}], "r2 +0": [-40, {"Upper": 9}]}', "utf-8")
        live.open()
        self.assertEqual(live.rig.performance.keys, {"r1 +0": [11, {"Upper": -4}], "r2 +0": [-11, {"Upper": 4}]})


class DemoTests(MixerCase):
    """Without Live the pages do everything on a rig that is only there in this program."""

    def setUp(self):
        for patcher in (patch.object(server, "DEMO", True), patch.object(server, "obs"), patch.object(server.threading, "Thread"),
                        patch.object(server, "ensure_ableton_osc_installed", return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.rig = server.RigController()

    def test_every_control_moves(self):
        clav = self.channels(self)["Dirty Clav"]
        for param, value, shown in (("volume", .123456, .1235), ("send_a", .5, .5), ("mute", True, True), ("solo", 1, True)):
            self.assertEqual(self.rig.perform(dict(type="setParam", track=2, identity=clav["identity"], param=param, value=value)),
                             {"ok": True})
            self.assertIs(type(self.channels(self)["Dirty Clav"][param]), type(shown))
            self.assertEqual(self.channels(self)["Dirty Clav"][param], shown)
        self.rig.perform(dict(type="setDeviceParam", track=2, identity=clav["identity"], device=0, param=1, value=99))
        self.assertEqual(self.pads(self)["Dirty Clav"]["macros"][0]["value"], 99)

    def test_no_track_can_move_there_so_a_page_needs_no_identity(self):
        self.rig.perform(dict(type="setParam", track=2, param="volume", value=.5))
        self.assertEqual(self.channels(self)["Dirty Clav"]["volume"], .5)
        self.refused("stale", 409, self.rig.perform, dict(type="setParam", track=2, identity="old", param="volume", value=.1))
        self.assertEqual(self.channels(self)["Dirty Clav"]["volume"], .5)

    def test_what_is_on_sounds_while_a_song_plays(self):
        rig, now = self.rig, [100.0]
        sound = rig.demo_live.levels
        first, second = [index for index, row in rig.raw_tracks.items() if row["arm"]][:2]
        with patch.object(time, "monotonic", lambda: now[0]):
            self.assertEqual(sound(), {})  # Nobody plays.
            rig.is_playing = True
            seen = []
            for _ in range(50):
                now[0] += .04
                seen.append(sound())
            self.assertEqual({index for one in seen for index in one}, {first, second})
            heard = [one[first][0] for one in seen]
            self.assertTrue(-40 < min(heard) < max(heard) - 6 < 0, (min(heard), max(heard)))
            before, rig.raw_tracks[first]["volume"] = sound()[first][0], rig.raw_tracks[first]["volume"] - .25
            self.assertAlmostEqual(sound()[first][0], before - 10, delta=.2)  # A meter shows what comes after the fader.
            rig.raw_tracks[second]["solo"] = True
            self.assertEqual(set(sound()), {second})
            rig.raw_tracks[second]["mute"] = True
            self.assertEqual(sound(), {})
        # The levels run only while somebody looks at them, and only once for all.
        with patch.object(server.threading, "Thread") as thread:
            rig.ask_levels()
            self.assertFalse(thread.called)
            with rig.levels.watched():
                rig.ask_levels()
                rig.ask_levels()
            self.assertEqual(thread.call_count, 1)

    def test_undo_and_redo_take_back_and_repeat_what_the_phones_did(self):
        now, seen = [100.0], []

        def look():
            shown, channels = self.rig.get_snapshot(), self.channels(self)
            clav = channels.get("Dirty Clav")
            seen.append((clav and clav["volume"], clav and clav["mute"], self.pads(self)["Warm Pad"]["macros"][0]["value"],
                         *((shown[kind]["text"] or "on") if shown[kind]["on"] else "off" for kind in ("undo", "redo"))))
        with patch("demo_take.time.monotonic", lambda: now[0]):
            look()
            before = seen[0]
            pad = self.pads(self)["Warm Pad"]["index"]
            for value in (.8, .6, .39996):  # One move of a finger
                self.rig.perform(dict(type="setParam", track=2, param="volume", value=value))
                now[0] += .1
            for step in (dict(type="setParam", track=2, param="mute", value=True), dict(type="setDeviceParam", track=pad, device=0, param=1, value=99),
                         dict(type="deleteTrack", track=2, name="Dirty Clav")):
                now[0] += 2
                self.rig.perform(step)
            look()
            for kind in ("undo",) * 4 + ("redo",) * 4:
                self.rig.perform(dict(type=kind + "Live", id=self.rig.get_snapshot()[kind]["id"]))
                look()
            self.refused("stale", 409, self.rig.perform, dict(type="redoLive", id=0))
            self.refused("stale", 409, self.rig.perform, dict(type="undoLive", id=0))  # The button says the name of the track.
        volume, _, knob, *_ = before
        steps = [(volume, False, knob), (.4, False, knob), (.4, True, knob), (.4, True, 99), (None, None, 99)]
        self.assertEqual(before, (*steps[0], "off", "off"))
        self.assertEqual([row[:3] for row in seen[1:]], [*steps[::-1], *steps[1:]])
        self.assertEqual([row[3:] for row in seen[1:]], [("Delete Dirty Clav", "off"), ("on", "Delete Dirty Clav"), ("on", "on"), ("on", "on"),
                                                         ("off", "on"), ("on", "on"), ("on", "on"), ("on", "Delete Dirty Clav"),
                                                         ("Delete Dirty Clav", "off")])

    def test_faders_that_move_together_are_one_step(self):
        before = [self.channels(self)[name]["volume"] for name in ("Suitcase", "Dirty Clav")]
        for value in (.5, .4):
            self.rig.perform(dict(type="setLevels", levels=[dict(track=0, value=value), dict(track=2, value=value - .1)]))
        self.assertEqual([self.channels(self)[name]["volume"] for name in ("Suitcase", "Dirty Clav")], [.4, .3])
        self.rig.perform(dict(type="undoLive", id=0))
        self.assertEqual([self.channels(self)[name]["volume"] for name in ("Suitcase", "Dirty Clav")], before)

    def test_a_new_move_ends_redo(self):
        self.rig.perform(dict(type="setParam", track=2, param="volume", value=.5))
        self.rig.perform(dict(type="undoLive", id=0))
        self.assertTrue(self.rig.get_snapshot()["redo"]["on"])
        self.rig.perform(dict(type="setParam", track=2, param="volume", value=.3))
        self.assertFalse(self.rig.get_snapshot()["redo"]["on"])


class DeleteTests(MixerCase):
    """A track is deleted from the phone, and Live's own Undo and Redo work from there too, for whatever was changed last."""

    STOP = "Stop Live first. This would take a track away."
    NEWER = "Something else was changed in Live just now. Tap again if you still want to."

    def delete(self, live, shown, **other):
        row = self.channels(live)[shown]
        live.do("deleteTrack", **{**dict(track=row["index"], identity=row["identity"], name=shown), **other})

    def names(self, live):
        return [track.name for track in live.song.tracks]

    def undo(self, live):
        """What Undo would take back, as far as anybody knows. None if a page can't say it."""
        offer = live.rig.get_snapshot()["undo"]
        return offer if offer and offer["text"] else None

    def buttons(self, live):
        """What stands on Undo and on Redo. "off": there is nothing to do."""
        return tuple((offer["text"] or "on") if offer["on"] else "off" for offer in map(live.rig.get_snapshot().get, ("undo", "redo")))

    def tap(self, live, kind="undo"):
        """A phone sends what its button says."""
        live.do(kind + "Live", id=live.rig.get_snapshot()[kind]["id"])
        live.run(.3)

    def test_undo_and_redo_are_those_of_live(self):
        """Every change counts, whoever made it: a finger on the phone, or the player at the PC."""
        live = self.set("Piano", "Organ")
        volume, name = live.song.tracks[0].mixer_device.volume, []
        self.assertEqual(self.buttons(live), ("off", "off"))
        for value in (.5, .3):
            live.do("setParam", **live.meant(0), param="volume", value=value)
            live.run(1)
        live.song.by_hand(lambda: live.song.remember(name.clear, lambda: name.append("note")) or name.append("note"))
        live.run(1)
        self.assertEqual(self.buttons(live), ("on", "off"))
        seen = []
        for kind in ("undo", "undo", "undo", "redo", "redo", "redo"):
            self.tap(live, kind)
            shown = self.channels(live)["Piano"]["volume"]
            self.assertEqual(shown, volume.value)
            seen.append((shown, len(name), *self.buttons(live)))
        self.assertEqual(seen, [(.3, 0, "on", "on"), (.5, 0, "on", "on"), (.85, 0, "off", "on"),
                                (.5, 0, "on", "on"), (.3, 0, "on", "on"), (.3, 1, "on", "off")])
        self.assertEqual((live.rig.performance.error, live.live.errors), ("", []))

    def test_a_new_change_ends_redo(self):
        live = self.set("Piano", "Organ")
        self.delete(live, "Organ")
        live.run(.3)
        self.tap(live)
        self.assertEqual(self.buttons(live), ("off", "Delete Organ"))
        live.do("setParam", **live.meant(0), param="volume", value=.4)
        live.run(.3)
        self.assertEqual(self.buttons(live), ("on", "off"))

    def test_where_there_is_nothing_to_do_nothing_is_asked(self):
        live = self.set("Piano")
        for kind in ("undo", "redo"):
            self.assertEqual(self.refused("stale", 409, live.do, kind + "Live", id=0), "There is nothing to %s in Live." % kind)
        self.assertEqual(self.changes(live), [])

    def test_a_move_that_has_just_ended_is_taken_back_whole(self):
        """Its step in Live is still open then."""
        live = self.set("Piano")
        for value, touch in ((.6, 1), (.5, 1), (.4, 0)):
            live.do("setParam", **live.meant(0), param="volume", value=value, touch=touch)
            live.run(.05)
        self.tap(live)
        self.assertEqual(live.song.tracks[0].mixer_device.volume.value, .85)

    def test_nothing_is_taken_back_under_a_finger(self):
        live = self.set("Piano")
        live.do("setParam", **live.meant(0), param="volume", value=.5, touch=1)
        live.run(.1)
        self.tap(live)
        self.assertEqual((live.rig.performance.error, live.song.tracks[0].mixer_device.volume.value), ("Let go of the faders first.", .5))

    def test_a_deleted_track_comes_back_with_undo(self):
        live = self.set("Piano", "Organ", "Bass")
        self.assertIsNone(self.undo(live))
        self.assertIn("undo", live.rig.get_snapshot()["live"]["can"])
        live.do("setParam", **live.meant(1), param="volume", value=.5)
        live.run(.02)
        live.do("setParam", **live.meant(0), param="volume", value=.4)  # Its echo comes after the deletion.
        self.delete(live, "Organ")
        live.run(1.5)
        self.assertEqual((self.names(live), sorted(self.pads(live))), (["Piano", "Bass"], ["Bass", "Piano"]))
        offer = self.undo(live)
        self.assertEqual(offer["text"], "Delete Organ")
        live.do("setParam", **live.meant(0), param="arm", value=True)  # That is no step in Live's Undo.
        live.song.begin(0.0)
        live.run(3)
        self.assertEqual(self.undo(live), offer)
        live.do("undoLive", id=offer["id"])
        live.run(.3)
        self.assertEqual((self.names(live), self.undo(live), live.rig.performance.error), (["Piano", "Organ", "Bass"], None, ""))
        self.assertEqual(round(live.song.tracks[1].mixer_device.volume.value, 4), .5)  # What was done before stays.
        live.run(2)
        self.assertEqual(sorted(self.pads(live)), ["Bass", "Organ", "Piano"])
        self.assertEqual(live.live.errors, [])

    def test_redo_deletes_it_again_and_undo_brings_it_back_again(self):
        live = self.set("Piano", "Organ")
        self.delete(live, "Organ")
        live.run(.3)
        for _ in range(2):
            self.assertEqual((self.names(live), self.buttons(live)), (["Piano"], ("Delete Organ", "off")))
            self.tap(live)
            self.assertEqual((self.names(live), self.buttons(live)), (["Piano", "Organ"], ("off", "Delete Organ")))
            live.run(2)  # Everything that came with the track has been read by now.
            self.assertEqual(self.buttons(live), ("off", "Delete Organ"))
            self.tap(live, "redo")
        self.assertEqual((live.rig.performance.error, live.live.errors), ("", []))

    def test_two_quick_taps_take_back_two_steps_also_while_live_plays(self):
        live = self.set("Piano")
        for value in (.5, .3):
            live.do("setParam", **live.meant(0), param="volume", value=value)
            live.run(1)
        live.song.begin(0.0)
        live.run(.3)
        for _ in range(2):
            live.do("undoLive", id=0)
            live.run(.1)
        live.run(4)
        self.assertEqual((live.song.tracks[0].mixer_device.volume.value, live.rig.performance.error), (.85, ""))

    def test_no_track_goes_while_live_plays(self):
        """Nobody can ask Live what its Undo and Redo would do. So the script looks, and puts it right at once."""
        live = self.set("Piano", "Organ")
        self.delete(live, "Organ")
        live.run(.3)
        self.tap(live)
        live.song.begin(0.0)
        live.run(.3)
        self.tap(live, "redo")
        live.run(.5)
        self.assertEqual((self.names(live), live.rig.performance.error), (["Piano", "Organ"], self.STOP))
        self.assertEqual(self.buttons(live), ("off", "Delete Organ"))
        live.song.stop()
        live.run(.3)
        self.tap(live, "redo")
        self.assertEqual(self.names(live), ["Piano"])

    def test_no_return_goes_while_live_plays(self):
        """Its reverb would fall silent in the middle of the song."""
        live = self.set("Piano", returns=("A-Reverb",))
        song = live.song
        (reverb,) = song.return_tracks

        def there(is_there):
            for thing in reverb.whole():
                thing.alive = is_there
            song.return_tracks = [reverb] * is_there
            song.changed("return_tracks")
        song.by_hand(lambda: song.remember(lambda: there(False), lambda: there(True)))  # The player has just added it in Live.
        song.begin(0.0)
        live.run(1.5)
        self.tap(live)
        live.run(.5)
        self.assertEqual((song.return_tracks, live.rig.performance.error), ([reverb], self.STOP))

    def test_a_deletion_that_got_lost_is_never_repeated(self):
        """The player hears of it, and may have changed his mind."""
        live = self.set("Piano", "Organ")
        live.lost = 1.0
        self.delete(live, "Organ")
        live.lost = 0.0
        live.run(4)
        self.assertEqual([row[0] for row in self.changes(live)], ["/stagerig/remove"])
        self.assertEqual((self.names(live), live.rig.performance.error), (["Piano", "Organ"], live_picture.NO_ANSWER))

    def test_only_the_track_on_the_phone_is_deleted(self):
        live = self.set("Piano", "Organ")
        organ = self.channels(live)["Organ"]
        for wrong in (dict(name="Piano"), dict(name=None), dict(identity=None), dict(identity="osc/1/Organ"), dict(track=0), dict(track="1")):
            with self.subTest(wrong=wrong):
                self.refused("stale", 409, self.delete, live, "Organ", **wrong)
        live.song.tracks[1].put("name", "Hammond")  # The phone doesn't know it yet.
        self.delete(live, "Organ")
        live.run(.1)
        self.assertEqual((self.names(live), live.rig.performance.error), (["Piano", "Hammond"], live_picture.GONE))
        live.run(1)
        self.refused("stale", 409, live.do, "deleteTrack", track=1, identity=organ["identity"], name="Organ")

    def test_what_a_phone_can_never_delete(self):
        live = self.set("Piano", "Organ")
        live.song.tracks += [live.track("Band", group=True, midi=False), live.track("Vocals", midi=False),
                             live.track("Third Hand sound", midi=False)]
        live.song.changed("tracks")
        live.run(1)
        rows = self.channels(live)
        self.assertEqual([name for name in rows if rows[name].get("removable")], ["Piano", "Organ", "Vocals"])
        for name in ("Band", "Main", "A-Reverb"):
            with self.assertRaisesRegex(ValueError, "can't be deleted from the phone"):
                self.delete(live, name)
        # Also if somebody asks the script directly. Our own track has no control that could name it.
        controls = live.rig.picture.controls
        self.assertFalse([key for key in controls if key[0] == 4])
        for index, what in ((-1, "volume"), (-3, "volume"), (2, "volume")):
            name = live.rig.raw_tracks[index]["raw_name"] if index >= 0 else live.rig.picture.outputs[index]["raw_name"]
            live.rig.picture.remove(controls[index, what], name)
            live.run(.1)
            self.assertEqual(live.rig.performance.error, "This track can't be deleted from the phone.")
        self.assertEqual(len(live.song.tracks), 5)

    def test_live_keeps_its_last_track(self):
        live = self.set("Piano")
        self.assertNotIn("removable", self.channels(live)["Piano"])
        with self.assertRaisesRegex(ValueError, "Live needs at least one track"):
            self.delete(live, "Piano")

    def test_nothing_is_deleted_or_undone_while_live_records(self):
        live = self.set("Piano", "Organ", "Bass")
        self.delete(live, "Bass")
        live.run(.3)
        offer = self.undo(live)
        live.song.put("record_mode", True)
        live.run(.2)
        self.assertEqual(self.refused("recording", 409, self.delete, live, "Organ"), "Stop the recording first.")
        for kind in ("undoLive", "redoLive"):
            self.assertEqual(self.refused("recording", 409, live.do, kind, id=offer["id"]), "Stop the recording first.")
        self.assertIsNone(self.undo(live))  # The recording is a step of its own.
        live.rig.performance.recording = False  # The phone was faster than the news from Live.
        live.rig.performance.take = "idle"
        self.delete(live, "Organ")
        live.run(.1)
        self.assertEqual((live.rig.performance.error, self.names(live)), ("Stop the recording first.", ["Piano", "Organ"]))
        for name, start in (("over all clips", lambda live: live.song.put("session_record", True)), ("into a slot", self.record_slot),
                            ("count-in", lambda live: live.song.put("is_counting_in", True))):
            with self.subTest(name):
                live = self.set("Piano", "Organ")
                start(live)
                self.delete(live, "Organ")
                live.run(.02)
                self.assertEqual((live.rig.performance.error, self.names(live)), ("Stop the recording first.", ["Piano", "Organ"]))

    def test_the_offer_ends_when_something_else_is_changed(self):
        # Changes from the phones count at once. What moves in Live in the first second can be the deleted track itself.
        for name, after, change in (
                ("a fader on the phone", .2, lambda live: live.do("setParam", **live.meant(0), param="volume", value=.4)),
                ("the key", .2, lambda live: (live.song.tracks[0].put("arm", True), live.run(.1), live.do("transpose", step=1))),
                ("a take", .2, lambda live: live.live.ask("/stagerig/take", 5, "rename", 3, "Best")),
                ("a fader in Live", 1.5, lambda live: live.song.tracks[0].mixer_device.volume.put("value", .4)),
                ("a sound off in Live", 1.5, lambda live: live.song.tracks[0].put("mute", True)),
                ("a name in Live", 1.5, lambda live: live.song.tracks[0].put("name", "Grand")),
                ("a new track in Live", 1.5, lambda live: live.song.add_track(False))):
            with self.subTest(name):
                live = self.set("Piano", "Organ")
                self.delete(live, "Organ")
                live.run(after)
                offer = self.undo(live)
                self.refused("stale", 409, live.do, "undoLive", id=offer["id"] + 1)
                self.refused("stale", 409, live.do, "undoLive")
                change(live)
                live.run(.3)
                self.assertIsNone(self.undo(live))
                self.assertEqual(self.refused("stale", 409, live.do, "undoLive", id=offer["id"]), self.NEWER)

    def test_the_offer_ends_when_the_takes_change_something_on_their_own(self):
        """They tidy their copies some time after the last tap."""
        made = []
        with patch.object(stagerig_bridge, "Take", lambda *args: made.append(stagerig_take.Take(*args)) or made[0]):
            live = self.set("Piano", "Organ")
        self.delete(live, "Organ")
        live.run(.2)
        self.assertTrue(self.undo(live))
        made[0].stepped()
        live.run(.1)
        self.assertIsNone(self.undo(live))

    def test_an_automation_that_plays_is_no_change(self):
        live = self.set("Piano", "Organ")
        volume = live.song.tracks[0].mixer_device.volume
        volume.turn(1)
        self.delete(live, "Organ")
        live.run(1.5)
        for value in (.5, .6):
            volume.value = value  # The lane moves the fader, and that is no step in Live's Undo.
            volume.changed("value")
            live.run(.1)
        self.assertTrue(self.undo(live))

    def test_an_undo_that_takes_back_something_newer_says_so(self):
        """A script can't see that the player has moved a note. The button named the track, and that isn't back then."""
        live = self.set("Piano", "Organ")
        self.delete(live, "Organ")
        live.run(1.5)
        notes = ["moved"]
        live.song.by_hand(lambda: live.song.remember(notes.clear, lambda: notes.append("moved")))
        offer = self.undo(live)
        live.do("undoLive", id=offer["id"])
        live.run(.2)
        self.assertEqual(notes, [])
        live.run(1)
        self.assertEqual((notes, self.names(live), self.buttons(live)), ([], ["Piano"], ("on", "on")))
        self.assertEqual(live.rig.performance.error, "That took back something newer in Live. Tap Undo again.")
        self.tap(live)
        self.assertEqual(self.names(live), ["Piano", "Organ"])

    def test_the_offer_outlives_third_hand(self):
        live = self.set("Piano", "Organ")
        self.delete(live, "Organ")
        live.run(1.5)
        offer = self.undo(live)
        live.open()
        live.run(2)
        self.assertEqual(self.undo(live), offer)

    def test_an_older_script_or_an_older_live_offers_none_of_it(self):
        live = Set(self, ["Piano", "Organ"])
        version_2_1(live)
        live.run(6)
        self.assertNotIn("removable", self.channels(live)["Organ"])
        self.assertEqual(self.refused("waiting_for_live", 503, self.delete, live, "Organ"), performance.UPDATE)
        self.refused("waiting_for_live", 503, live.do, "undoLive", id=1)
        for lacks in ("Song.undo", "Song.can_redo"):
            live = self.set("Piano", "Organ", missing=(lacks,))
            self.delete(live, "Organ")
            live.run(.3)
            self.assertEqual((self.names(live), *map(live.rig.get_snapshot().get, ("undo", "redo"))), (["Piano"], None, None))


class TogetherTests(MixerCase):
    """One finger moves the faders of several tracks."""

    def levels(self, live, **values):
        rows = self.channels(live)
        return [dict(track=rows[name]["index"], identity=rows[name]["identity"], value=value) for name, value in values.items()]

    def faders(self, live):
        return [track.mixer_device.volume.value for track in live.song.tracks]

    def test_all_go_in_one_packet_and_are_one_step_of_undo(self):
        live = self.set("Piano", "Organ", "Bass")
        for value, touch in ((.7, 1), (.6, 1), (.5, 0)):
            live.do("setLevels", levels=self.levels(live, Piano=value, Bass=value - .1), touch=touch)
            live.run(.1)
        self.assertEqual(self.faders(live), [.5, .85, .4])
        self.assertEqual([len(json.loads(row[2])["v"]) for row in live.sent if row[0] == "/stagerig/put"], [2, 2, 2])
        live.run(2)
        self.assertEqual([row["volume"] for row in self.channels(live).values()][:3], [.5, .85, .4])
        live.do("undoLive", id=0)
        live.run(.3)
        self.assertEqual(self.faders(live), [.85, .85, .85])
        self.assertEqual((live.rig.performance.error, live.live.errors), ("", []))

    def test_all_of_them_move_or_none(self):
        live = self.set("Piano", "Organ", "Bass")
        for wrong in (dict(identity="1/99999"), dict(track=7), dict(track=1)):
            piano, bass = self.levels(live, Piano=.5, Bass=.4)
            self.refused("stale", 409, live.do, "setLevels", levels=[piano, {**bass, **wrong}], touch=1)
        live.run(.3)
        self.assertEqual((self.changes(live), self.faders(live)), ([], [.85, .85, .85]))

    def test_a_channel_without_a_fader_refuses(self):
        live = self.set("Piano", "Organ")
        silent = live.song.create_midi_track(2)
        silent.name, silent.has_audio_output = "Notes", False
        live.run(2)
        self.assertNotIn("volume", self.channels(live)["Notes"])
        self.refused("stale", 409, live.do, "setLevels", levels=self.levels(live, Piano=.5, Notes=.5))
        live.run(.3)
        self.assertEqual(self.faders(live)[0], .85)

    def test_what_is_no_list_of_levels_is_refused(self):
        live = self.set("Piano")
        piano, = self.levels(live, Piano=.5)
        for levels in (None, {}, [], "all", [None], [dict(piano, value=None)], [dict(piano, value=float("nan"))], [piano] * 1000):
            self.refused("bad_request", 400, live.do, "setLevels", levels=levels)
        self.refused("bad_request", 400, live.do, "setLevels", levels=[piano], touch="down")
        self.assertEqual(self.changes(live), [])


class UndoStepTests(MixerCase):
    def test_a_finger_that_rests_goes_on_in_the_same_step(self):
        live = self.set("Piano")
        live.song.undo, live.song.step_open = (), False
        for value, touch in ((.5, 1), (.5, 1), (.4, 1), (.3, 0)):  # A page says it again once a second.
            live.do("setParam", **live.meant(0), param="volume", value=value, touch=touch)
            live.run(1)
        self.assertEqual(live.song.undo, (3,))

    def test_what_comes_after_a_move_is_a_step_of_its_own_and_stays_whole(self):
        live = self.set("Piano")
        live.song.undo, live.song.step_open = (), False
        live.do("setParam", **live.meant(0), param="volume", value=.5)
        live.run(1)
        song = live.live.manager.song
        for tempo in (98.0, 99.0, 100.0):  # Another script changes something for a while.
            song.tempo = tempo
            live.run(.1)
        self.assertEqual(live.song.undo, (1, 3))

    def test_a_move_after_a_new_tempo_is_a_step_of_its_own(self):
        live = self.set("Piano")
        live.song.undo, live.song.step_open = (), False
        live.live.manager.song.tempo = 98.0  # So does AbletonOSC, and it leaves the step open.
        live.run(2)
        for value in (.5, .4):
            live.do("setParam", **live.meant(0), param="volume", value=value)
            live.run(.1)
        self.assertEqual(live.song.undo, (1, 2))


class AutomationTests(MixerCase):
    """Whether what a phone moves becomes automation. The player records in Live by himself, or Third Hand records a take."""

    def recording(self, *tracks, arm=True, **options):
        """The player has pressed Record in Live. Before that, Automation Arm was as `arm` says."""
        live = self.set(*tracks or ("Piano",), **options)
        live.song.session_automation_record = arm
        live.song.changed("session_automation_record")
        live.song.put("record_mode", True)
        live.run(.5)
        live.sent.clear()
        return live

    def move(self, live, param, value, **more):
        live.do("setParam", **live.meant(0), param=param, value=value, **more)

    def armed(self, live):
        """What the phone shows for the player's Automation Arm button."""
        return live.rig.get_snapshot()["automation"]["armed"]

    def controls(self, live):
        track, main = live.song.tracks[0], live.song.master_track.mixer_device
        return [track.mixer_device.volume, track.mixer_device.panning, *track.mixer_device.sends, track.devices[0].parameters[2],
                live.song.return_tracks[0].mixer_device.volume, main.volume, track]

    def move_all(self, live):
        """Every control of a channel, one after the other as from a finger. Returns what they should have in the end."""
        for step in (.2, .3):
            for param in ("volume", "pan", "send_a", "send_b"):
                self.move(live, param, step)
            live.do("setDeviceParam", **live.meant(0), device=0, param=2, value=step)
            for index in (-1, -3):  # The first return and Main
                live.do("setParam", **live.meant(index), param="volume", value=step)
            live.run(.04)
        self.move(live, "mute", True)
        live.run(.04)
        return [.3] * 7 + [True]

    def test_a_static_mix_writes_nothing_whatever_the_button_says(self):
        for version, missing in (((11, 3, 25), LIVE_11), ((12, 3, 1), ()), ((13, 0, 0), ())):
            for arm in (True, False):
                with self.subTest(version=version, arm=arm):
                    live = self.recording(arm=arm, version=version, missing=missing)
                    wanted, controls = self.move_all(live), self.controls(live)
                    self.assertEqual([round(getattr(c, "value", True), 4) for c in controls], wanted)
                    self.assertTrue(controls[-1].mute)
                    live.run(3)
                    self.assertEqual([c.lane for c in controls], [[]] * 8)
                    self.assertEqual([c.automation_state for c in controls[:-1]], [0] * 7)
                    self.assertEqual(live.song.session_automation_record, arm)
                    self.assertFalse(live.song.re_enable_automation_enabled)
                    self.assertEqual(live.live.capture_automation(), [])  # Nothing for Capture Automation of Live 13
                    self.assertEqual(live.rig.get_snapshot()["automation"], {"auto": False, "armed": arm, "overridden": False})
                    self.assertEqual((live.rig.performance.error, live.live.errors), ("", []))
                    logged = [c.kwargs for c in server.obs.log.mock_calls if c.args[:1] == ("live-capture-automation-guarded",)]
                    self.assertEqual(logged, [{"reason": "auto-write-off", "times": 1}] if arm else [])

    def test_a_take_of_ours_keeps_the_button_off_from_beginning_to_end(self):
        live = self.set("Piano")
        live.song.tracks[0].put("arm", True)
        live.live.ask("/stagerig/take", 1, "record", 0.0, -1.0, -1.0, 2.0, 0)
        live.run(2)
        self.assertEqual((live.song.record_mode, live.song.session_automation_record), (True, False))
        self.move_all(live)
        live.run(1.5)
        self.assertEqual([c.lane for c in self.controls(live)], [[]] * 8)
        # The phone shows the player's own setting. That Third Hand has the button for a moment is not his business.
        self.assertEqual(live.rig.get_snapshot()["automation"], {"auto": False, "armed": True, "overridden": False})
        self.assertIn(unittest.mock.call("live-capture-automation-guarded", reason="auto-write-off", times=1), server.obs.log.mock_calls)
        live.live.ask("/stagerig/take", 1, "stop")
        live.run(6)
        self.assertTrue(live.song.session_automation_record)

    def test_a_take_shows_the_players_button_and_counts_only_when_it_holds_it_off(self):
        # counted: at Record, and after Auto Write was switched twice in the middle of the take
        for arm, auto, counted in ((True, False, (1, 2)), (False, False, (0, 0)), (True, True, (0, 1)), (False, True, (0, 0))):
            with self.subTest(arm=arm, auto=auto):
                live = self.set("Piano")
                live.song.tracks[0].put("arm", True)
                live.song.session_automation_record, live.song.loop = arm, not arm  # The take holds the loop off as well.
                live.do("autoWrite", on=auto)
                live.run(.1)
                live.live.ask("/stagerig/take", 1, "record", 0.0, -1.0, -1.0, 2.0, 0, 0, int(auto))
                live.run(3)
                self.assertEqual((live.song.record_mode, live.song.session_automation_record), (True, auto))
                self.assertEqual(live.rig.get_snapshot()["automation"], {"auto": auto, "armed": arm, "overridden": False})
                self.assertEqual(live.rig.picture.guards, counted[0])
                for on in (not auto, auto):
                    live.do("autoWrite", on=on)
                    live.run(1.2)
                    self.assertEqual((live.song.session_automation_record, self.armed(live)), (on, arm))
                self.assertEqual(live.rig.picture.guards, counted[1])

    def test_auto_write_takes_a_move_down_from_touch_to_release(self):
        for arm in (True, False):
            with self.subTest(arm=arm):
                live = self.recording(arm=arm)
                volume = live.song.tracks[0].mixer_device.volume
                live.do("autoWrite", on=True)
                live.run(.1)
                self.assertEqual(live.rig.get_snapshot()["automation"], {"auto": True, "armed": arm, "overridden": False})
                for value, touch in ((.5, 1), (.4, 1), (.3, 0)):
                    self.move(live, "volume", value, touch=touch)
                    live.run(.05)
                self.assertEqual([round(v, 4) for _, v in volume.lane], [.5, .4, .3])
                self.assertEqual(volume.gestures, [True, False])
                live.run(1)
                self.assertEqual(live.song.session_automation_record, arm)
                live.do("autoWrite", on=False)
                live.run(.1)
                self.move(live, "volume", .7, touch=1)
                live.run(.1)
                self.assertEqual((round(volume.value, 4), len(volume.lane), volume.gestures), (.7, 3, [True, False]))

    def test_auto_write_changes_under_a_resting_finger(self):
        for arm in (True, False):
            with self.subTest(arm=arm):
                live = self.recording(arm=arm)
                volume = live.song.tracks[0].mixer_device.volume
                self.move(live, "volume", .5, touch=1)
                live.run(1.5)
                self.assertFalse(live.song.session_automation_record)  # A finger is a move, also while it rests.
                self.assertEqual(self.armed(live), arm)
                live.do("autoWrite", on=True)
                live.run(.1)
                self.move(live, "volume", .4, touch=1)
                live.run(.1)
                live.do("autoWrite", on=False)
                live.run(.1)
                self.move(live, "volume", .35, touch=1)
                live.run(.1)
                self.assertEqual(volume.gestures, [True, False])  # Off is off, also for the finger that is down.
                self.move(live, "volume", .3, touch=0)
                live.run(1)
                self.assertEqual(([round(v, 4) for _, v in volume.lane], volume.gestures), ([.4], [True, False]))
                self.assertEqual((round(volume.value, 4), live.song.session_automation_record), (.3, arm))

    def test_a_page_that_says_nothing_about_the_finger_moves_without_a_touch(self):
        """Live can't know then where the move ends."""
        live = self.recording()
        live.do("autoWrite", on=True)
        live.run(.1)
        for value in (.5, .4):
            self.move(live, "volume", value)
            live.run(.1)
        volume = live.song.tracks[0].mixer_device.volume
        self.assertEqual(([round(value, 4) for _, value in volume.lane], volume.gestures), ([.5, .4], []))

    def test_a_finger_whose_end_is_lost_holds_the_button_no_longer(self):
        live = self.recording()
        self.move(live, "volume", .5, touch=1)  # Then the phone is gone.
        live.run(2)
        self.assertFalse(live.song.session_automation_record)
        live.run(1)
        self.assertTrue(live.song.session_automation_record)
        self.assertEqual(live.song.tracks[0].mixer_device.volume.lane, [])

    def test_a_finger_on_a_track_that_is_gone_stops_no_other(self):
        live = self.set("Piano", "Organ")
        piano, organ = live.song.tracks
        live.do("autoWrite", on=True)
        for index in (0, 1):
            live.do("setParam", **live.meant(index), param="volume", value=.6, touch=1)
            live.run(.1)
        for index in (0, 1):
            turn = live.rig.picture.move(index, "volume", .5, 0)
        live.song.delete_track(0)
        live.run(.2)
        live.rig.picture.flush(turn)
        live.run(.2)
        self.assertEqual((live.song.tracks, organ.mixer_device.volume.value, organ.mixer_device.volume.gestures),
                         ([organ], .5, [True, False]))
        self.assertEqual(live.rig.performance.error, "")

    def test_a_new_key_writes_nothing_either(self):
        live = self.set("Piano")
        track, = live.song.tracks
        track.put("arm", True)
        live.run(.1)
        for step in range(2):
            live.do("transpose", step=1)
            live.run(.3)
            live.song.put("record_mode", True)
            live.run(.5)
        self.assertEqual([(p.name, p.value, p.lane) for p in track.devices[0].parameters[1:]], [("Pitch", 2, [])])
        self.assertTrue(live.song.session_automation_record)

    def test_moves_keep_their_order_while_the_button_is_switched(self):
        live = self.recording("Piano", "Organ", delay=8)
        piano, organ = live.song.tracks
        organ.mute = True
        organ.changed("mute")
        live.run(.1)
        for name in ("Organ", "Piano"):
            live.do("selectPatch", expectedName=name, **{k: self.pads(live)[name][k] for k in ("identity",)}, track=self.pads(live)[name]["index"])
        live.run(.02)
        self.assertEqual((piano.arm, organ.arm), (False, False))  # Live still has to switch the button.
        live.run(.3)
        self.assertEqual((piano.arm, organ.arm, organ.mute, organ.lane), (True, False, False, []))

    def test_a_move_takes_no_sentence_away_that_is_not_about_a_move(self):
        live = self.set("Piano")
        live.rig.performance.error = "The camera did not start."
        self.move(live, "volume", .5)
        self.assertEqual(live.rig.performance.error, "The camera did not start.")

    def test_arm_alone_waits_for_nothing(self):
        live = self.recording("Piano", "Organ", delay=20)
        live.do("setParam", **live.meant(1), param="arm", value=True)
        live.run(.02)
        self.assertTrue(live.song.tracks[1].arm)
        self.assertTrue(live.song.session_automation_record)

    def test_nothing_moves_if_live_ignores_the_button(self):
        live = self.recording()
        put = live.song.put
        live.song.put = lambda name, value: None if name == "session_automation_record" else put(name, value)
        volume = live.song.tracks[0].mixer_device.volume
        self.move(live, "volume", .2)
        live.run(.5)
        self.assertEqual((volume.value, volume.lane), (.85, []))
        self.assertEqual(live.rig.performance.error, "Live didn't switch its Automation Arm button, so nothing was moved. Try again.")
        self.move(live, "volume", .3)
        live.run(.05)
        self.assertEqual(volume.value, .85)  # It waits for the button,
        live.song.put("record_mode", False)
        live.run(.05)
        self.assertAlmostEqual(volume.value, .3, places=5)  # until there is nothing to wait for any more.

    def test_a_script_that_live_starts_again_gives_the_button_back(self):
        live = self.recording()
        self.move(live, "volume", .2, touch=1)
        live.run(.2)
        self.assertFalse(live.song.session_automation_record)
        live.live.manager.osc_server.open, live.live.timers[:] = False, []  # Gone without a word
        live.live.manager = type(live.live.manager)(live.live)
        stagerig_bridge.attach(live.live.manager)
        live.run(1.5)
        self.assertTrue(live.song.session_automation_record)
        self.assertTrue(self.armed(live))

    def test_a_script_that_live_drops_gives_the_button_back(self):
        live = self.recording()
        self.move(live, "volume", .2, touch=1)
        live.run(.2)
        self.assertFalse(live.song.session_automation_record)
        live.live.manager.disconnect()  # The player takes AbletonOSC out of Live's settings. Nothing starts after it.
        live.live.run(.1)
        self.assertTrue(live.song.session_automation_record)

    def test_a_button_that_went_back_belongs_to_the_player_again(self):
        live = self.recording()
        self.move(live, "volume", .2)
        live.run(1)
        self.assertTrue(live.song.session_automation_record)
        live.song.put("session_automation_record", False)
        live.run(.1)
        live.live.manager.disconnect()
        live.live.manager = type(live.live.manager)(live.live)
        stagerig_bridge.attach(live.live.manager)
        live.run(2)
        self.assertFalse(live.song.session_automation_record)

    def test_a_live_without_automation_arm_moves_all_the_same(self):
        live = self.recording(missing=("Song.session_automation_record",))
        self.move(live, "volume", .5)
        live.run(.2)
        self.assertEqual(live.song.tracks[0].mixer_device.volume.value, .5)
        self.assertIsNone(live.rig.get_snapshot()["automation"])

    def test_auto_write_stays_for_this_set_until_live_is_closed(self):
        live = self.set("Piano")
        live.do("autoWrite", on=True)
        live.run(.2)

        def start():
            live.live.manager.disconnect()
            live.live.manager = type(live.live.manager)(live.live)
            stagerig_bridge.attach(live.live.manager)
            live.open()
            live.run(2)
            return live.rig.get_snapshot()["automation"]["auto"]
        self.assertTrue(start())
        with patch.object(stagerig_live.os, "getpid", return_value=1):  # The set was saved, and Live was opened again.
            self.assertFalse(start())
        self.assertTrue(start())
        live.do("autoWrite", on=False)
        live.run(.2)
        self.assertFalse(start())

    def test_what_nobody_can_keep_away_is_said(self):
        """An automation that exists stops at the first move, and moves on tracks that play from the Session are recorded."""
        live = self.set("Piano", "Organ")
        volume = live.song.tracks[0].mixer_device.volume
        volume.turn(1)
        self.move(live, "volume", .85)  # What it has already
        live.run(.2)
        self.assertEqual((volume.automation_state, live.rig.performance.error), (1, ""))
        self.move(live, "volume", .5)
        live.run(.1)
        self.assertEqual((volume.automation_state, live.rig.performance.error), (2, live_picture.NOTES["lane"]))
        self.assertTrue(live.rig.get_snapshot()["automation"]["overridden"])
        self.move(live, "volume", .45)  # The finger goes on. The phones still need a moment to show the sentence.
        self.assertEqual(live.rig.performance.error, live_picture.NOTES["lane"])
        live.run(1)
        self.move(live, "volume", .4)
        live.run(.1)
        self.assertEqual(live.rig.performance.error, "")  # Said once
        live.do("reenableAutomation")
        live.run(.1)
        self.assertEqual((volume.automation_state, live.rig.get_snapshot()["automation"]["overridden"]), (1, False))

        volume = live.song.tracks[1].mixer_device.volume
        live.song.tracks[1].playing_slot_index = 3
        for _ in range(2):
            live.song.put("record_mode", True)
            live.run(1)
            for value, said in ((.5, live_picture.NOTES["clip"]), (.4, "")):
                live.do("setParam", **live.meant(1), param="volume", value=value)
                live.run(.1)
                self.assertEqual(live.rig.performance.error, said)
                live.run(1)
            live.song.put("record_mode", False)
            live.run(1.5)
        self.assertEqual([round(v, 4) for _, v in volume.lane], [.5, .4] * 2)

    def test_the_phone_says_what_a_move_does_to_the_automation(self):
        """lane: this control has an automation. clip: a clip of the Session plays on its track, the one in the first slot."""
        for lane, clip, does, auto, said in (
                (1, 0, "stands", 0, "lane"), (0, 1, "stands", 0, ""), (1, 0, "stands", 1, "lane"),
                (1, 0, "plays", 0, "lane"), (0, 1, "plays", 0, ""), (1, 1, "plays", 0, "lane"), (1, 0, "plays", 1, "lane"),
                (0, 0, "records", 0, ""), (1, 0, "records", 0, "lane"), (0, 1, "records", 0, "clip"), (1, 1, "records", 0, "clip"),
                (1, 0, "records", 1, ""), (0, 1, "records", 1, ""), (1, 1, "records", 1, ""),
                (1, 0, "waits", 1, "lane"), (0, 1, "waits", 0, "")):  # Record is on, but Live stands still.
            with self.subTest(lane=lane, clip=clip, does=does, auto=auto):
                live = self.set("Piano", record_starts=does == "records")
                piano, = live.song.tracks
                piano.playing_slot_index = 0 if clip else -1
                piano.mixer_device.volume.turn(lane)
                live.do("autoWrite", on=bool(auto))
                if does == "plays":
                    live.song.begin(0.0)
                live.song.put("record_mode", does in ("records", "waits"))
                live.run(1)
                self.assertEqual(live.song.is_playing, does in ("plays", "records"))
                self.move(live, "solo", True)  # Live never writes this one down.
                live.run(.1)
                self.assertEqual(live.rig.performance.error, "")
                self.move(live, "volume", .5)
                live.run(.5)
                self.assertEqual(live.rig.performance.error, live_picture.NOTES.get(said, ""))

    def test_the_button_comes_back_with_the_end_of_the_recording_also_under_a_finger(self):
        live = self.recording()
        self.move(live, "volume", .5, touch=1)
        live.run(.2)
        self.assertFalse(live.song.session_automation_record)
        live.song.put("record_mode", False)
        live.run(.05)
        self.assertTrue(live.song.session_automation_record)

    def test_what_a_session_recording_takes_down(self):
        for name, start in (("over all clips", lambda live: live.song.put("session_record", True)), ("into a slot", self.record_slot)):
            with self.subTest(name):
                live = self.set("Piano")
                start(live)
                live.song.begin(0.0)
                live.run(.1)
                self.move(live, "volume", .5)
                live.run(1)
                self.assertEqual((live.song.tracks[0].mixer_device.volume.lane, live.song.session_automation_record), ([], True))

    def test_saved_sounds_bring_their_tempo(self):
        live = self.set("Piano")
        live.do("recallSnapshot", armedNames=["Piano"], levels={}, bpm=90.25)
        self.assertIn(("/live/song/set/tempo", 90.25), live.sent)
        self.assertEqual(live.rig.get_snapshot()["tempo"], 90.2)  # Shown at once

    def test_the_tempo_stays_while_live_records(self):
        live = self.recording()
        for intent in (dict(type="tapTempo"), dict(type="setTempo", bpm=90), dict(type="setTempo", bpm=90, rendition="x")):
            self.refused("recording", 409, live.rig.perform, intent)
        live.do("recallSnapshot", armedNames=["Piano"], levels={}, bpm=90)
        self.assertEqual(live.rig.performance.error, "The tempo stays as it is while Live is recording.")
        live.do("recallSnapshot", armedNames=["Piano"], levels={}, bpm=120)
        self.assertEqual(live.rig.performance.error, "")
        live.run(.2)
        self.assertEqual((live.song.tempo, live.song.tracks[0].arm), (120.0, True))
        self.assertFalse([row for row in live.sent if "tempo" in row[0]])

    def test_an_older_script_is_not_asked_for_it(self):
        live = Set(self, ["Piano"])
        version_2_1(live)
        live.run(6)
        self.assertIsNone(live.rig.get_snapshot()["automation"])
        for intent in (dict(type="autoWrite", on=True), dict(type="reenableAutomation")):
            self.assertEqual(self.refused("waiting_for_live", 503, live.rig.perform, intent), performance.UPDATE)
        self.assertEqual(self.changes(live), [])
        live = self.set("Piano")
        self.refused("bad_request", 400, live.do, "autoWrite", on="yes")
        self.refused("bad_request", 400, live.do, "setParam", **live.meant(0), param="volume", value=.5, touch="down")

    def test_a_take_waits_for_the_button_that_a_move_holds(self):
        """Record is on in Live and nothing plays yet. If the take began now, it would keep our setting for the player's."""
        live = self.set("Piano")
        live.live.record_starts = False
        live.song.tracks[0].put("arm", True)
        live.song.put("record_mode", True)
        live.run(.1)
        self.move(live, "volume", .5)
        live.run(.1)
        got = []
        arrive, live.arrive = live.arrive, lambda address, args: (got.append((address, *args)), arrive(address, args))
        live.live.ask("/stagerig/take", 8, "rename", 3, "Best")  # Only a new take has to wait.
        for wait in (0, 1):
            live.run(wait)
            live.live.ask("/stagerig/take", 7, "record", 0.0, -1.0, -1.0, 2.0, 0)
            live.run(.05)
        self.assertEqual([answer[2] for answer in got if answer[-1] == "Let go of the faders, then tap Record again."], [7])
        live.run(2)
        self.assertEqual((live.song.record_mode, live.song.session_automation_record), (True, False))
        live.live.ask("/stagerig/take", 7, "stop")
        live.run(6)
        self.assertTrue(live.song.session_automation_record)


class SavedRigTests(MixerCase):
    """Labels, combinations and the setlist are saved, and a slow disk holds nobody up."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name, "rig_data.json")
        path = patch.object(server, "DATA_PATH", str(self.file))
        path.start()
        self.addCleanup(path.stop)
        self.live = self.set("Piano")
        self.rig = self.live.rig

    def elsewhere(self):
        """The state as another thread gets it right now. Nothing if it has to wait."""
        seen = []
        thread = threading.Thread(target=lambda: seen.append(self.rig.get_snapshot()), daemon=True)
        thread.start()
        thread.join(.5)
        return seen

    def test_nobody_waits_while_the_disk_writes(self):
        write, seen = server.atomic_write_json, []

        def slow(path, data):
            seen.extend(state["trackMeta"] for state in self.elsewhere())
            write(path, data)
        with patch.object(server, "atomic_write_json", slow):
            self.rig.perform({"type": "configure", "trackMeta": {"Piano": {"label": "A"}}})
        self.assertEqual(seen, [{}])  # The phones don't see a change before it is saved.
        self.assertEqual(self.rig.get_snapshot()["trackMeta"], {"Piano": {"label": "A"}})

    def test_nobody_waits_while_the_disk_reads_and_the_notice_stays_until_it_worked(self):
        self.file.write_text(json.dumps({"combos": [{"id": "a"}]}))
        read, locked, seen = server.RigController._read_rig, [True, True], []
        self.live.logged = ["load-data"]

        def slow(path):
            seen.extend((state["storage_error"][:27], state["combos"]) for state in self.elsewhere())
            if locked and locked.pop():
                raise PermissionError("locked")
            return read(path)
        with patch.object(server.RigController, "_read_rig", staticmethod(slow)):
            self.rig._load_data()
            for _ in range(3):
                server.RigController._retry_load(self.rig)
        notice = "Your saved rig is in use by"
        self.assertEqual(seen, [("", []), (notice, []), (notice, [])])  # And then it isn't read again.
        state = self.rig.get_snapshot()
        self.assertEqual((state["storage_error"], state["combos"]), ("", [{"id": "a"}]))

    def retry(self):
        server.RigController._retry_load(self.rig)

    def locked(self, content):
        """Another app had the file when Third Hand started. Now this is in it."""
        self.live.logged = ["load-data"]
        with patch.object(server.RigController, "_read_rig", side_effect=PermissionError("locked")):
            self.rig._load_data()
        self.assertIn("in use", self.rig.get_snapshot()["storage_error"])
        Path(str(self.file) + ".bak").write_text(json.dumps({"combos": [{"id": "copy"}]}))
        self.file.unlink(missing_ok=True)
        if content:
            self.file.write_text(content)

    def test_the_notice_goes_whatever_is_there_when_the_file_is_free(self):
        for content, combos in (('{"combos": [{"id": "a"}]}', [{"id": "a"}]), ("", []), ("{", [{"id": "copy"}])):
            with self.subTest(content):
                self.rig.data = json.loads(json.dumps(server.DEFAULT_DATA))
                self.locked(content)
                self.retry()
                state = self.rig.get_snapshot()
                self.assertEqual((state["storage_error"], state["combos"]), ("", combos))

    def test_a_state_never_mixes_two_rigs(self):
        """Whoever builds one holds the lock and looks into the rig several times."""
        threads, same = [], []

        def build(started):
            with self.rig.lock:
                before = self.rig.data
                started.set()
                threading.Event().wait(.1)
                same.append(self.rig.data is before)

        def then_build(disk):
            def work(*args):
                done, started = disk(*args), threading.Event()
                threads.append(threading.Thread(target=build, args=(started,), daemon=True))
                threads[-1].start()
                started.wait(5)
                return done
            return work
        for name, content, do in (("a change", "", lambda: self.rig.perform({"type": "configure", "ui": {"haptics": False}})),
                                  ("the file is free", '{"combos": []}', self.retry), ("the copy", "{", self.retry)):
            with self.subTest(name):
                if content:
                    self.locked(content)
                before = self.rig.data
                with patch.object(server, "atomic_write_json", then_build(server.atomic_write_json)), \
                        patch.object(server.RigController, "_read_rig", staticmethod(then_build(server.RigController._read_rig))):
                    do()
                for thread in threads:
                    thread.join(5)
                self.assertIsNot(self.rig.data, before)
                self.assertTrue(same and all(same), same)

    def test_a_damaged_file_is_set_aside_once(self):
        self.locked("{")
        read, other = server.RigController._read_rig, []

        def slow(path):
            try:
                return read(path)
            finally:
                if not other:
                    other.append(threading.Thread(target=self.retry, daemon=True))
                    other[0].start()
                    other[0].join(.3)
        with patch.object(server.RigController, "_read_rig", staticmethod(slow)):
            with self.assertRaisesRegex(ValueError, "again"):
                self.rig.perform({"type": "configure", "ui": {"haptics": False}})
            other[0].join(5)
        self.assertEqual((self.rig.storage_error, self.rig.data["combos"]), ("", [{"id": "copy"}]))
        self.assertEqual([path.read_text() for path in self.file.parent.glob("*.damaged-*")], ["{"])

    def test_two_changes_at_once_are_both_saved(self):
        write, other = server.atomic_write_json, []

        def slow(path, data):
            if not other:
                other.append(threading.Thread(target=self.rig.perform, daemon=True,
                                              args=({"type": "configure", "trackMeta": {"Organ": {"label": "B"}}},)))
                other[0].start()
                other[0].join(.3)
            write(path, data)
        with patch.object(server, "atomic_write_json", slow):
            self.rig.perform({"type": "configure", "trackMeta": {"Piano": {"label": "A"}}})
            other[0].join(5)
        both = {"Piano": {"label": "A"}, "Organ": {"label": "B"}}
        self.assertEqual((json.loads(self.file.read_text())["trackMeta"], self.rig.data["trackMeta"]), (both, both))


class NotesOffTests(MixerCase):
    """Pedal up and all notes off, for the gear at the MIDI output that is chosen for this control surface in Live."""
    EVERYWHERE = [(0xB0 + channel, controller, 0) for channel in range(16) for controller in (64, 123)]

    def said(self, live):
        midi, live.live.manager.midi = live.live.manager.midi, []
        return midi

    def test_a_pad_ends_the_notes_of_the_sound_that_goes_off(self):
        live = self.set("Piano", "Organ", "Bass")
        live.do("selectPatch", **live.meant(0))
        live.run(.2)
        self.assertEqual(self.said(live), [])  # Nothing was on.
        live.do("selectPatch", **live.meant(1))
        live.run(.2)
        self.assertEqual(self.said(live), self.EVERYWHERE)
        live.do("selectPatch", **live.meant(2), exclusive=False)  # Layer: both sound.
        live.run(.2)
        for intent in (dict(param="volume", value=0), dict(param="mute", value=True), dict(param="mute", value=False),
                       dict(param="arm", value=True)):
            live.do("setParam", **live.meant(1), **intent)
            live.run(.2)
        self.assertEqual(self.said(live), [])
        for index in (0, 1, 2):  # Every switch leaves another sound behind, however fast they come.
            live.do("selectPatch", **live.meant(index))
            live.run(.1)
        self.assertEqual(self.said(live), self.EVERYWHERE * 3)

    def test_a_stop_ends_them_once_whoever_stops(self):
        live = self.set("Piano", "Organ")
        manager = live.live.manager
        manager.osc_server.add_handler("/live/song/stop_playing", lambda args: manager.song.stop_playing())  # As AbletonOSC does
        live.do("selectPatch", **live.meant(0))
        for name, stop in (("in Live", live.song.stop), ("on the phone", lambda: live.do("stop")), ("panic", lambda: live.do("panic"))):
            with self.subTest(name):
                live.song.begin(0.0)
                live.run(1)
                self.assertEqual(self.said(live), [])
                live.do("selectPatch", **live.meant(1 if live.song.tracks[0].arm else 0))  # A moment before, and it doesn't count.
                live.run(.2)
                self.said(live)
                stop()
                live.run(3)
                self.assertEqual(self.said(live), self.EVERYWHERE)
        live.do("panic")
        live.do("panic")  # Live stands still already, and whoever taps it twice means it.
        live.run(1)
        self.assertEqual(self.said(live), self.EVERYWHERE * 2)

    def test_a_tap_works_also_when_live_does_not_take_them(self):
        """They are an extra. No sound, no stop and no song may fail because of them, but Panic has to say it."""
        live = self.set("Piano", "Organ")
        live.do("selectPatch", **live.meant(0))
        live.run(.2)
        with patch.object(type(live.live.manager), "_send_midi", side_effect=AttributeError("_send_midi")):
            live.do("selectPatch", **live.meant(1))
            live.run(.2)
            self.assertEqual(([t.arm for t in live.song.tracks], live.rig.performance.error), ([False, True], ""))
            live.song.begin(0.0)
            live.run(1)
            live.song.stop()
            live.run(.08)
            self.assertFalse(live.rig.get_snapshot()["is_playing"])
            live.run(1)
            self.assertEqual(live.rig.performance.script_health()["faults"], 2)
            live.do("panic")
            live.run(.2)
            self.assertIn("couldn't complete", live.rig.performance.error)
        live.survived = 3

    def test_messages_that_live_did_not_take_go_out_with_the_next_stop(self):
        live = self.set("Piano")
        live.song.begin(0.0)
        live.run(1)
        with patch.object(type(live.live.manager), "_send_midi", side_effect=AttributeError("_send_midi")):
            live.song.stop()
            live.run(.1)
        live.song.begin(0.0)
        live.run(.1)
        live.song.stop()
        live.run(.1)
        self.assertEqual(self.said(live), self.EVERYWHERE)
        live.survived = 1

    def test_live_is_left_alone_while_third_hand_is_closed(self):
        live = self.set("Piano")
        live.rig = None
        live.run(8)
        live.song.begin(0.0)
        live.run(1)
        live.song.stop()
        live.run(1)
        live.open()
        live.run(3)
        self.assertEqual(self.said(live), [])

    @unittest.skipUnless(hasattr(stagerig_take.Take, "_end_notes"), "Needs the takes that end their notes")
    def test_a_redo_ends_them_once(self):
        stage = test_bridge.Stage(self)
        stage.record(0.0, end=8.0, quiet=0.0, bars=1)
        for state in ("playing", "review"):
            stage.until(state).run(.7)
            stage.live.manager.midi = []
            stage.take("redo", 1)
            stage.until("countIn").run(.5)
            self.assertEqual(stage.live.manager.midi, self.EVERYWHERE)


class TransportTests(MixerCase):
    """Tempo, meter, key, cues, the click, the view and the transport come from Live by themselves."""

    def test_one_question_a_second_is_enough(self):
        live = self.set("Piano", "Organ")
        live.run(3)
        live.sent.clear()
        live.run(30)
        self.assertEqual(set(live.sent), {("/stagerig/stat*",)})
        self.assertEqual(len(live.sent), 30)

    def test_a_set_in_which_nothing_happens_is_silent(self):
        """The script answers once a second. It says nothing on its own, reads no list again and needs no more listeners."""
        live, heard = Set(self, ["Piano"]), []
        live.run(2)
        live.song.cue_points = [Cue(live.live, "Verse", 16.0)]
        live.song.changed("cue_points")
        live.song.place(8.0)
        live.song.put("session_automation_record", False)
        live.run(1)
        arrive, before = live.arrive, self.listeners(live)
        live.arrive = lambda address, args: (heard.append(address), arrive(address, args))
        live.run(10)
        self.assertEqual({address: heard.count(address) for address in heard},
                         dict.fromkeys(("/stagerig/stat_script", "/stagerig/status", "/stagerig/stat_shift", "/stagerig/stat_take",
                                        "/stagerig/stat_song", "/stagerig/stat_follow", "/stagerig/stat_live"), 10))
        self.assertEqual(self.listeners(live), before)
        self.assertEqual(before[2:], [1, 1, 1])  # The view, and name and time of the cue

    def test_the_phones_hear_of_every_change_in_live_at_once_and_of_nothing_else(self):
        live, told = self.set("Piano", "Organ"), []
        song, piano = live.song, live.song.tracks[0]
        piano.devices.insert(0, pitch(live.live, 2, "Third Hand Pitch (key +2, octave +0)"))
        piano.changed("devices")
        live.run(3)
        live.rig._schedule_broadcast = lambda immediate=False: told.append(live.live.now)
        live.run(5)
        self.assertEqual(told, [])
        for name, change, wait in (
                ("the view", lambda: live.live.app.view.put("focused_document_view", "Session"), .2),
                ("tempo", lambda: song.put("tempo", 90.0), .2), ("the click", lambda: song.put("metronome", True), .2),
                ("the key", lambda: song.put("root_note", 5), .2),
                ("a cue", lambda: (setattr(song, "cue_points", [Cue(live.live, "Verse", 16.0)]), song.changed("cue_points")), .2),
                ("the position", lambda: song.place(16.0), .2), ("a fader", lambda: piano.mixer_device.volume.put("value", .5), .2),
                ("Automation Arm", lambda: song.put("session_automation_record", False), .2),
                ("a lane that is off", lambda: piano.mixer_device.volume.turn(2), .2),
                ("a track that is gone", lambda: song.delete_track(1), .2),
                ("our effect", lambda: piano.devices[0].parameters[1].put("value", 3), 1.2)):  # Live is asked for it once a second.
            with self.subTest(name):
                live.run(1.5)
                told.clear()
                change()
                live.run(wait)
                self.assertTrue(told)
                live.run(1.2)
                told.clear()
                live.run(3)
                self.assertEqual(told, [])
        song.put("record_mode", True)
        live.run(.2)
        self.assertTrue(told)

    def test_a_big_set_costs_no_more_while_nothing_happens(self):
        """How often the script asks Live for something. Every few seconds it looks at the groups, which have no listener."""
        spent = []
        for tracks in (2, 60):
            live = self.set(*("Track %d" % n for n in range(tracks)))
            live.run(3)
            seconds = []
            for _ in range(3):
                before = live.live.touches
                live.run(1)
                seconds.append(live.live.touches - before)
            spent.append(min(seconds))
            self.assertLess(max(seconds) - min(seconds), 4 * tracks + 20)
        self.assertEqual(spent[0], spent[1])

    def listeners(self, live):
        """How many there are for each thing that the transport listens to: tempo, position, view, cues."""
        things = [(live.song, "tempo"), (live.song, "current_song_time"), (live.live.app.view, "focused_document_view"),
                  *((cue, what) for cue in live.song.cue_points for what in ("name", "time"))]
        return [len(thing.watchers.get(what, ())) for thing, what in things]

    def test_what_changes_in_live_shows_at_once(self):
        live = self.set("Piano")
        song, view = live.song, live.live.app.view
        for change, key, value in ((lambda: song.put("tempo", 97.5), "tempo", 97.5),
                                   (lambda: song.meters.update({0.0: (6, 8)}) or song.changed("signature_numerator"), "beats_per_bar", 3),
                                   (lambda: song.put("metronome", True), "metronome", True),
                                   (lambda: setattr(song, "root_note", 9) or song.changed("root_note"), "key", "A Major"),
                                   (lambda: setattr(song, "scale_name", "Minor") or song.changed("scale_name"), "key", "A Minor"),
                                   (lambda: song.put("record_mode", True), "recording", True),
                                   (lambda: song.stop(), "is_playing", False)):
            with self.subTest(key=key, value=value):
                change()
                live.run(.08)
                self.assertEqual(live.rig.get_snapshot()[key], value)
        for seen, view_name in (("Session", "session"), ("Arranger", "arrangement")):
            view.put("focused_document_view", seen)
            live.run(.08)
            self.assertEqual(live.rig.get_snapshot()["live"]["view"], view_name)
        self.assertEqual(live.live.errors, [])

    def test_twenty_packets_a_second_are_enough_for_what_changes_all_the_time(self):
        live, heard = self.set("Piano"), []
        arrive = live.arrive
        live.arrive = lambda address, args: (heard.append(address), arrive(address, args))
        for n in range(100):  # Somebody turns the tempo and drags the playhead.
            live.song.put("tempo", 60 + n / 10)
            live.song.place(n / 10)
            live.run(.01)
        live.run(.1)
        for address in ("/stagerig/stat_live", "/stagerig/position"):
            self.assertTrue(15 <= heard.count(address) <= 23, (address, heard.count(address)))
        state = live.rig.get_snapshot()
        self.assertEqual((round(state["tempo"], 3), round(state["song_time"], 3)), (69.9, 9.9))

    def test_a_fact_that_is_missing_leaves_the_others(self):
        """A later Live or a later script may leave one out."""
        live = self.set("Piano", missing=("Song.metronome", "Song.scale_name"))
        live.song.put("tempo", 97.5)
        live.run(.1)
        state = live.rig.get_snapshot()
        self.assertEqual((state["tempo"], state["key"]), (97.5, "C"))
        live.rig._receive("/stagerig/stat_live", [1, json.dumps({"tempo": 91.5, "beat": 3.0, "view": "session", "cues": 0})])
        state = live.rig.get_snapshot()
        self.assertEqual((state["tempo"], state["song_time"]), (91.5, 3.0))

    def test_no_listener_fails_when_live_can_not_be_read(self):
        """Its error would go to Live, which writes it into its log each time."""
        live = self.set("Piano")
        touch = live.live.touch

        def refuse(*args, **more):
            if live.live.notifying:
                raise RuntimeError("Not now.")
            return touch(*args, **more)
        live.live.touch = refuse
        live.song.begin(0.0)
        live.song.put("tempo", 97.5)
        live.song.stop()
        for name, value in (("arm", True), ("mute", True), ("name", "Organ")):
            live.song.tracks[0].put(name, value)
        live.song.changed("tracks")
        live.run(1)
        self.assertEqual(live.live.errors, [])

    def test_listeners_are_taken_back_also_from_what_is_deleted(self):
        live = self.set("Piano", "Organ")
        tracks, ears = [live.live.wrap(track) for track in live.song.tracks], []
        before = [len(track.watchers["name"]) for track in live.song.tracks]
        for track in tracks:
            for what in ("name", "something_that_only_a_newer_live_reports"):
                stagerig_live.hear(ears, track, what, print)
        self.assertEqual(len(ears), 2)
        delete(live.song.tracks[0])
        stagerig_live.deafen(ears)
        self.assertEqual((ears, len(live.song.tracks[1].watchers["name"])), ([], before[1]))

    def test_the_playhead_follows_live_while_it_stands_and_at_every_beat_while_it_plays(self):
        live = self.set("Piano")
        for beat in (12.5, 12.75):  # Also by less than a beat
            live.song.place(beat)
            live.run(.08)
            self.assertEqual(live.rig.get_snapshot()["song_time"], beat)
        heard = []
        receive = live.rig._receive
        live.rig._receive = lambda address, args: (heard.append(address), receive(address, args))
        live.song.begin(0.0)
        live.run(8)  # 16 beats at 120 BPM
        self.assertAlmostEqual(live.rig.get_snapshot()["song_time"], 16, delta=.6)
        self.assertTrue(15 <= heard.count("/stagerig/position") <= 18, heard.count("/stagerig/position"))
        live.song.stop()
        live.run(.08)
        state = live.rig.get_snapshot()
        self.assertEqual((state["is_playing"], state["song_time"]), (False, round(live.song.position, 3)))

    def test_cues_come_by_themselves_and_keep_the_order_live_counts_in(self):
        live = Set(self, ["Piano"])

        def shown():
            return [(c["index"], c["name"], c["time"]) for c in live.rig.get_snapshot()["locators"]]
        live.song.cue_points = [Cue(live.live, "Before", 4.0)]
        live.run(2)
        self.assertEqual(shown(), [(0, "Before", 4)])  # It was there when Third Hand came.
        cues = live.song.cue_points = [Cue(live.live, "Verse", 16.0), Cue(live.live, "Intro", 0.0), Cue(live.live, "Verse", 48.0)]
        live.song.changed("cue_points")
        live.run(.1)
        self.assertEqual(shown(), [(1, "Intro", 0), (0, "Verse", 16), (2, "Verse", 48)])
        cues[0].put("time", 64.0)
        live.run(.1)
        self.assertEqual(shown(), [(1, "Intro", 0), (2, "Verse", 48), (0, "Verse", 64)])
        cues[1].put("name", "Start \U0001f3b9")
        live.run(.1)
        self.assertEqual(shown(), [(1, "Start \U0001f3b9", 0), (2, "Verse", 48), (0, "Verse", 64)])
        cues[1].put("name", "Start \ud83c")  # Live can cut an emoji in two. Half of one can't be sent to a phone.
        live.run(.1)
        self.assertEqual(shown()[0], (1, "Start ?", 0))
        self.assertEqual([len(ears) for cue in cues for ears in cue.watchers.values()], [1] * 6)  # None is left behind each time.

    def test_many_cues_come_in_parts_and_a_lost_one_comes_again(self):
        live, parts = self.set("Piano"), []
        arrive = live.arrive

        def drop(address, args):
            if address == "/stagerig/cues":
                parts.append(json.loads(args[1])["part"])
                if len(parts) == 1:
                    return
            arrive(address, args)
        live.arrive = drop
        live.song.cue_points = [Cue(live.live, "Part number %d of a long evening é" % n, 4.0 * n) for n in range(400)]
        live.song.cue_points[7].name = "x" * 9000
        live.song.changed("cue_points")
        live.run(1.2)  # sendto() checks that every packet stays below 8 KB.
        self.assertEqual(max(parts), 3)  # 400 times about 52 letters
        # Live jumps to a cue by its number in the order they were made in.
        self.assertEqual([(c["index"], c["time"]) for c in live.rig.get_snapshot()["locators"]], [(n, 4.0 * n) for n in range(400)])
        live.song.cue_points = []
        live.song.changed("cue_points")
        live.run(.1)
        self.assertEqual((live.rig.get_snapshot()["locators"], live.live.errors), ([], []))

    def test_an_answer_that_comes_late_starts_no_old_questions(self):
        live = Set(self, ["Piano"])
        arrive, start = live.arrive, live.live.now
        live.arrive = lambda address, args: address == "/stagerig/stat_live" and live.live.now < start + .5 or arrive(address, args)
        live.run(4)
        self.assertEqual([address for address, *_ in live.sent if "_listen/" in address or address.endswith("/current_song_time")], [])

    def test_a_script_that_answers_late_ends_the_old_way(self):
        live = Set(self, ["Piano"])
        ears = version_2_1(live)
        answer = stagerig_bridge.Transport(live.live.manager, lambda *_: None)
        live.run(4)
        self.assertEqual(set(ears), {"beat", "record_mode", "metronome", "tempo", "is_playing"})
        self.assertEqual(len([address for address, *_ in live.sent if "/start_listen/" in address]), 5)  # Once is enough.
        live.live.manager.osc_server.handlers["/stagerig/stat_live"] = lambda args: answer._status(live.live.wrap(live.song), args)
        live.run(2)
        self.assertEqual(ears, {})
        live.sent.clear()
        live.run(6)
        self.assertFalse([a for a, *_ in live.sent if a.startswith("/live/song/")])

    def test_lost_packets_and_another_set(self):
        live = self.set("Piano")
        cue, = live.song.cue_points = [Cue(live.live, "Verse", 16.0)]
        live.song.changed("cue_points")
        live.run(.1)
        live.lost = 1.0
        live.song.put("tempo", 88.0)
        live.run(.5)
        live.lost = 0.0
        live.run(1.2)
        self.assertEqual(live.rig.get_snapshot()["tempo"], 88.0)
        live.live.manager.disconnect()
        self.assertEqual([w for thing in (live.song, live.live.app.view, cue) for w in thing.watchers.values() if w], [])
        self.assertEqual(self.listeners(live), [0] * 5)


if __name__ == "__main__":
    unittest.main()
