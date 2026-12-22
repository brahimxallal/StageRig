"""Synthetic controller and Live objects only. No UDP ports, hardware, or user data."""

import re
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from performance import Performance
from stagerig_bridge import attach


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.rig = Obj(
            tempo=120, is_playing=False, connected=True, lock=threading.RLock(),
            send_osc=lambda *message: self.sent.append(message),
            last_rx_mono=time.monotonic(), last_track_sig=("Keys", "Piano"),
            raw_tracks={0: {"arm": False}, 1: {"arm": True}},
            device_params={(1, 0): {"names": ["Space"]}},
            _schedule_broadcast=Mock(),
        )
        self.p = Performance(self.rig)
        self.addCleanup(self.p.reset)

    def test_metadata_and_groups(self):
        receive = self.p.receive
        self.assertFalse(receive("/live/song/get/is_playing", [1]))
        self.assertFalse(receive("/live/song/get/track_names", ["Keys", "Piano"]))
        self.assertTrue(receive("/live/song/get/track_data", [None, 0]))
        self.assertEqual(self.rig.raw_tracks[1]["group"], "Keys")
        self.assertFalse(receive("/live/song/get/track_data", [None]))
        self.assertTrue(receive("/live/song/get/track_data", [None, None]))
        self.assertEqual(self.rig.raw_tracks[1]["group"], "")
        receive("/live/application/get/version", [12, 3])
        receive("/live/song/get/root_note", [9])
        receive("/live/song/get/scale_name", ["Minor"])
        receive("/live/song/get/signature_numerator", [6])
        receive("/live/song/get/signature_denominator", [8])
        receive("/live/song/get/beat", [17])
        state = self.p.snapshot()
        self.assertEqual(state["key"], "A Minor")
        self.assertEqual(state["song_time"], 17)
        self.assertEqual(state["live_version"], "12.3")
        self.assertEqual(state["beats_per_bar"], 3)

    def test_duplicate_locator_names_preserve_osc_index(self):
        self.p.sync()
        self.assertIn(("/live/song/start_listen/beat",), self.sent)
        self.assertTrue(self.p.receive("/live/song/get/cue_points", ["A", 0, "A", 32]))
        self.assertFalse(self.p.receive("/live/song/get/cue_points", ["A", 0, "A"]))
        self.assertFalse(self.p.receive("/live/song/get/cue_points", ["A", float("nan")]))
        self.p.perform({"type": "jumpLocator", "index": 1})
        self.assertIn(("/live/song/cue_point/jump", 1), self.sent)
        self.assertTrue(self.p.receive("/live/song/get/cue_points", []))
        with self.assertRaises(ValueError):
            self.p.perform({"type": "jumpLocator", "index": 0})
        self.assertFalse(self.p.perform({"type": "configure"}))

    def test_studio_seek_never_toggles_locators(self):
        self.p.receive("/live/song/get/cue_points", ["Outro", 48, "Intro", 0, "Verse", 16])
        self.assertEqual([c["index"] for c in self.p.locators], [1, 2, 0])
        self.p.perform({"type": "jumpLocator", "index": 1})
        self.p.jump_section(34.25)
        self.assertEqual(self.sent, [("/live/song/cue_point/jump", 1),
                                     ("/live/song/set/current_song_time", 34.25)])
        for position in [None, "3", True, float("nan"), -1, 1576801]:
            with self.assertRaises(ValueError):
                self.p.jump_section(position)
        self.p.recording = True
        with self.assertRaises(ValueError):
            self.p.jump_section(0)
        self.assertEqual(len(self.sent), 2)

    @patch("performance.threading.Timer")
    def test_retake_uses_original_marker_without_global_undo(self, timer):
        self.p.receive("/live/song/get/current_song_time", [15.25])
        self.p.perform({"type": "recordTake", "bars": 0})
        self.assertEqual(self.p.take, "recording")
        self.p.receive("/live/song/get/record_mode", [1])
        self.p.receive("/live/song/get/beat", [46])
        self.p.perform({"type": "stopTake"})
        self.assertEqual(self.p.take, "review")
        self.p.perform({"type": "retake", "bars": 0})
        self.assertEqual(self.sent[-1], ("/live/song/set/current_song_time", 15.25))
        timer.call_args.args[1]()
        self.assertEqual(self.sent[-1], ("/live/song/get/current_song_time",))
        self.p.receive("/live/song/get/current_song_time", [15.25])
        self.assertEqual(self.sent[-3], ("/live/song/set/record_mode", 1))
        self.assertEqual(self.sent[-2], ("/live/song/continue_playing",))
        self.p.perform({"type": "stopTake"})
        self.p.perform({"type": "keepTake"})
        self.assertEqual(self.p.take, "idle")
        self.assertNotIn(("/live/song/undo",), self.sent)
        with self.assertRaises(ValueError):
            self.p.perform({"type": "retake"})

    @patch("performance.threading.Timer")
    def test_retake_refuses_unconfirmed_or_cancelled_seek(self, timer):
        for reason in ("wrong", "late", "panic"):
            self.p.take = "review"
            self.p.perform({"type": "retake", "bars": 0})
            timer.call_args.args[1]()
            if reason == "late":
                self.p._record_deadline = 1.0
                self.p.poll()
            elif reason == "panic":
                self.p.panic()
            self.p.receive("/live/song/get/current_song_time", [4 if reason == "wrong" else 0])
            self.assertNotIn(("/live/song/set/record_mode", 1), self.sent)
            self.assertEqual(self.p.take, "idle" if reason == "panic" else "review")

    @patch("performance.threading.Timer")
    def test_delayed_start_is_cancelled_on_panic_set_switch_or_disarm(self, timer):
        for action in ("panic", "reset", "disarm"):
            self.p.perform({"type": "recordTake", "bars": 2})
            delay, callback = timer.call_args.args
            self.assertEqual(delay, 4.0)
            self.assertEqual(self.p.take, "countIn")
            if action == "disarm":
                self.rig.raw_tracks[1]["arm"] = False
            else:
                getattr(self.p, action)()
            callback()
            self.assertEqual(self.p.take, "idle")
            self.assertNotIn(("/live/song/set/record_mode", 1), self.sent)

    @patch("performance.threading.Timer")
    def test_respects_live_count_in(self, timer):
        self.p.receive("/stagerig/status", [1, 1, 1, 1, 0, 999])
        self.p.perform({"type": "recordTake", "bars": 2})
        delay, callback = timer.call_args.args
        self.assertEqual(delay, 2.0)
        callback()
        self.assertIn(("/live/song/set/record_mode", 1), self.sent)
        self.p.receive("/live/song/get/record_mode", [1])
        self.p.receive("/stagerig/status", [1, 1, 1, 1, 1, 999])
        self.assertEqual(self.p.take, "countIn")
        self.p.receive("/stagerig/status", [1, 1, 1, 1, 0, 999])
        self.assertEqual(self.p.take, "recording")

    def test_bridge_detection_and_actions(self):
        with self.assertRaises(ValueError):
            self.p.perform({"type": "transpose", "value": 3})
        self.p.poll()
        # Match the pinned OSCServer's wildcard rules.
        probe = next(address for address, *_ in self.sent if address.startswith("/stagerig"))
        self.assertTrue(re.match(probe.replace("*", "[^/]+"), "/stagerig/status"))
        self.p.receive("/stagerig/status", [1, 1, 1, 0, 0, 0])
        self.p.perform({"type": "transpose", "value": -3})
        self.assertEqual(self.sent[-2], ("/stagerig/transpose", -3))
        self.assertEqual(self.sent[-1], ("/live/track/get/devices/name", 1))
        self.assertNotIn((1, 0), self.rig.device_params)
        self.p.receive("/stagerig/transpose", [1, -3])
        self.assertEqual(self.p.snapshot()["transpose"], -3)
        self.p.panic()
        self.assertIn(("/stagerig/panic", 1), self.sent)
        with tempfile.TemporaryDirectory() as folder:
            wav = Path(folder) / "StageRig-0123456789ab.wav"
            wav.touch()
            self.p.import_wav(wav, 123)
            self.assertEqual(self.sent[-1], ("/stagerig/import", wav.name, 123.0))
            with self.assertRaises(ValueError):
                self.p.import_wav(wav, 123)
            self.p.receive("/stagerig/import", [0, "Import failed"])
            self.assertFalse(self.p.snapshot()["importing"])
            self.assertEqual(self.p.snapshot()["performance_error"], "Import failed")

    def test_clapper_prepares_a_single_frame_and_inserts_only_on_keep(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
            self.p.receive("/stagerig/status", [1, 1, 1, 0, 0, 0, 1])
            self.assertEqual(self.rig.send_slots_ok, {0: True, 1: False})
            self.p.receive("/live/song/get/current_song_time", [16.5])
            self.p.perform({"type": "recordTake", "bars": 0, "clapper": True})
            path = Path(folder) / "Music/StageRig/StageRig-sync-48k.wav"
            with wave.open(str(path)) as wav:
                self.assertEqual(wav.getframerate(), 48000)
                self.assertEqual(wav.getnframes(), 1600)
            self.assertEqual(self.p.snapshot()["clap_id"], 0)
            self.p.receive("/live/song/get/record_mode", [1])
            self.p.receive("/live/song/get/record_mode", [1])
            self.assertEqual(self.p.snapshot()["clap_id"], 1)
            self.p.perform({"type": "stopTake"})
            self.assertNotIn(("/stagerig/clapper", 16.5), self.sent)
            self.p.perform({"type": "keepTake"})
            self.assertEqual(self.sent[-1], ("/stagerig/clapper", 16.5))

    def test_demo(self):
        p = Performance(self.rig, demo=True)
        self.assertEqual(p.snapshot()["key"], "D Minor")
        p.perform({"type": "jumpLocator", "index": 2})
        self.assertEqual(p.song_time, 48)
        p.perform({"type": "recordTake", "bars": 0})
        self.assertTrue(p.snapshot()["recording"])
        p.perform({"type": "stopTake"})
        self.assertEqual(p.take, "review")


def pitch(value):
    return Obj(class_name="MidiPitcher", is_active=True,
               parameters=[Obj(original_name="Pitch", is_enabled=True, value=value)])


def track(*devices):
    return Obj(devices=list(devices), has_midi_input=True, arm=True, can_be_armed=True)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.handlers = {}
        self.song = Obj(tracks=[track(pitch(0)), track(pitch(0))], tempo=95,
                        is_playing=False, record_mode=False, session_record=False)
        self.osc = Obj(_remote_addr=("127.0.0.1", 11001), add_handler=self.handlers.__setitem__)
        self.manager = Obj(osc_server=self.osc, song=self.song, _send_midi=Mock())
        attach(self.manager)

    def test_panic_on_control_surface_output_only(self):
        self.osc._remote_addr = ("192.0.2.1", 11001)
        self.assertIsNone(self.handlers["/stagerig/panic"]([1]))
        self.manager._send_midi.assert_not_called()
        self.osc._remote_addr = ("127.0.0.1", 11001)
        self.handlers["/stagerig/panic"]([1])
        self.assertEqual(self.manager._send_midi.call_count, 32)
        for channel in range(16):
            self.manager._send_midi.assert_any_call((0xB0 | channel, 64, 0))
            self.manager._send_midi.assert_any_call((0xB0 | channel, 123, 0))

    def test_native_pitch_all_or_none_and_insert_on_supported_live(self):
        first, second = self.song.tracks
        second.devices = [Obj(class_name="PluginDevice", name="Pitch")]
        transpose = self.handlers["/stagerig/transpose"]
        self.assertEqual(transpose([-2])[0], 0)
        self.assertEqual(first.devices[0].parameters[0].value, 0)
        second.insert_device = lambda name, idx: second.devices.insert(idx, pitch(0))
        self.assertEqual(transpose([-2]), (1, -2))
        self.assertEqual(self.handlers["/stagerig/status"]([])[5], -2)
        self.assertEqual(second.devices[1].class_name, "PluginDevice")
        self.assertEqual(transpose([99])[0], 0)
        self.assertEqual(first.devices[0].parameters[0].value, -2)

    def test_import_new_track_only_rollback_on_failure(self):
        importer = self.handlers["/stagerig/import"]
        self.song.tracks[0].create_audio_clip = Mock()
        self.song.create_audio_track = lambda i: self.song.tracks.append(
            Obj(arrangement_clips=[], create_audio_clip=Mock(side_effect=RuntimeError())))
        self.song.delete_track = self.song.tracks.pop
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
            wav = Path(folder) / "Music/StageRig/StageRig-abcdef012345.wav"
            wav.parent.mkdir(parents=True)
            wav.touch()
            self.assertEqual(importer([str(wav), 120])[0], 0)
            self.assertEqual(importer([wav.name, 120])[0], 0)
            self.assertEqual(len(self.song.tracks), 2)
            self.assertEqual(self.song.tempo, 95)
            self.song.is_playing = True
            self.assertEqual(importer([wav.name, 120])[0], 0)
            self.song.is_playing = False
            self.song.create_audio_track = lambda i: None
            self.assertEqual(importer([wav.name, 120])[0], 0)
            self.assertFalse(hasattr(self.song.tracks[-1], "name"))
            self.song.create_audio_track = lambda i: self.song.tracks.append(Obj(create_audio_clip=Mock()))
            self.assertEqual(importer([wav.name, 120]), (1,))
            self.song.tracks[-1].create_audio_clip.assert_called_once_with(str(wav), 0.0)
            self.assertEqual(self.song.tempo, 120)
            self.song.tracks[0].create_audio_clip.assert_not_called()
            guide = wav.with_name("StageRig-sync-48k.wav")
            guide.touch()
            self.assertEqual(self.handlers["/stagerig/clapper"]([8.0]), (1,))
            self.song.tracks[-1].create_audio_clip.assert_called_once_with(str(guide), 8.0)
            self.assertTrue(self.song.tracks[-1].mute)
            self.assertEqual(self.song.tempo, 120)


class ReceiverTests(unittest.TestCase):
    def test_group_routing_empty_track_to_rack_and_moved_macros(self):
        import server

        rig = server.RigController.__new__(server.RigController)
        rig.lock = threading.RLock()
        rig.connected = True
        rig.tempo = 120
        rig.last_track_sig = None
        rig.raw_tracks, rig.device_params, rig.data = {}, {}, {}
        rig.listened_tracks = set()
        rig.performance = Performance(rig)
        rig._schedule_broadcast = Mock()
        rig.send_osc = Mock()
        rig.recv_sock = Mock()

        def deliver(packets):
            pending = iter(packets)

            def recv(n):
                packet = next(pending, None)
                if packet is None:
                    rig._running = False
                    packet = ("/live/test", "ok")
                return server.osc_encode(*packet), ("127.0.0.1", 0)

            rig.recv_sock.recvfrom.side_effect = recv
            rig._running = True
            with patch.object(server, "obs"):
                rig._recv_loop()

        deliver([
            ("/live/song/get/track_names", "Keys", "Piano"),
            ("/stagerig/status", 1, 1, 1, 0, 0, 999, 0),
            ("/live/track/get/can_be_armed", 0, 0),
            ("/live/track/get/has_midi_input", 0, 0),
            ("/live/track/get/can_be_armed", 1, 1),
            ("/live/track/get/has_midi_input", 1, 1),
            ("/live/song/get/track_data", -1, 0),
            ("/live/track/get/devices/name", 1),
            ("/live/track/get/devices/name", 1, "Rack"),
            ("/live/track/get/devices/can_have_chains", 1, 1),
        ])
        rig.send_osc.assert_any_call("/live/song/start_listen/beat")
        rig.send_osc.assert_any_call("/live/track/get/devices/can_have_chains", 1)
        self.assertFalse(any(c.args[0] == "/live/track/get/send" for c in rig.send_osc.call_args_list))
        self.assertFalse(any(c.args == ("/live/track/get/input_routing_type", 0)
                             for c in rig.send_osc.call_args_list))
        self.assertEqual(rig.raw_tracks[1]["group"], "Keys")

        def params(device):
            return [("/live/device/get/parameters/" + name, 1, device, *data)
                    for name, data in [("name", ("Device On", "Space")), ("value", (1, 56)),
                                       ("min", (0, 0)), ("max", (1, 127))]]

        deliver(params(0))
        self.assertEqual(rig._build_buses_and_tracks()[1][0]["macros"][0]["value"], 56)
        deliver([("/live/track/get/devices/name", 1, "Pitch", "Rack"),
                 ("/live/track/get/devices/can_have_chains", 1, 0, 1)])
        self.assertNotIn((1, 0), rig.device_params)
        for prop in ("name", "value", "min", "max"):
            rig.send_osc.assert_any_call("/live/device/get/parameters/" + prop, 1, 1)
        deliver(params(1))
        macro = rig._build_buses_and_tracks()[1][0]["macros"][0]
        self.assertEqual(macro, {"name": "Space", "device": 1, "param": 1,
                                 "min": 0, "max": 127, "value": 56})


if __name__ == "__main__":
    unittest.main()
