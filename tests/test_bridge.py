"""What happens inside Live, played through on a stand-in for Live with a clock of its own."""

import itertools
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import cover
from server import osc_decode
import stagerig_bridge
import stagerig_songs
from tests.fake_live import LIVE_11, Device, FakeLive, Manager, Mixer, Routing, Song, Track

PLAYED = [(b, 0.5, 60) for b in range(0, 400)]  # The player plays on every beat.


class Stage:
    """Live with the bridge in it, and Third Hand, which asks for the state once a second."""

    LIVE = FakeLive

    def __init__(self, test, notes=PLAYED, **options):
        self.live = live = self.LIVE(**options)
        self.states, self.answers, self.clips, self.number = [], {}, [], 0
        self.sounds, self.stems = {}, {}
        live.played = list(notes)
        clock = patch.object(time, "perf_counter", lambda: live.now)
        network = patch.object(stagerig_bridge.socket, "socket", lambda *_: self)
        for patcher in (clock, network, patch.dict(sys.modules, Live=live.module)):
            patcher.start()
            test.addCleanup(patcher.stop)
        live.receive = self.receive
        self.keys = live.track("Keys", armed=True)
        self.keys.devices.append(Device(live, "Piano"))
        self.song = live.song
        self.song.view.selected_track = self.keys
        self.attach()
        self.asked = live.now - 2
        self.run(.03)

    def attach(self):
        make = stagerig_bridge.Take
        with patch.object(stagerig_bridge, "Take", lambda *args: setattr(self, "part", make(*args)) or self.part):
            stagerig_bridge.attach(self.live.manager)

    def restart(self, seconds=1):
        """As Live does it when a MIDI device comes or goes. Third Hand notices it and asks for everything again."""
        if self.live.manager.osc_server.open:
            self.live.manager.disconnect()
        self.live.timers.clear()
        self.live.manager = Manager(self.live)
        self.attach()
        for what in ("stat*", "t*kes"):
            self.live.ask("/stagerig/" + what)
        self.run(seconds)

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
            self.view = args.pop()
            # Repeated reports differ in the time to wait only.
            if not self.states or self.states[-1][:4] + self.states[-1][5:] != args[1:5] + args[6:]:
                self.states.append(args[1:])
        elif address == "/stagerig/clips":
            self.clips.append(json.loads(args[1]))
        elif address == "/stagerig/sound":
            self.sounds[args[1]] = args[2] and json.loads(args[2])
        elif address == "/stagerig/stems":
            assert args[0] == 1 and len(args[3]) < 7800, args
            self.stems.setdefault(args[1], {})[args[2]] = json.loads(args[3])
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

    def ours(self, name="Third Hand sound"):
        return [t for t in self.song.tracks if t.name == name]

    def parts(self, number):
        """What Third Hand hears about the parts of a sound, asked one by one."""
        self.stems.pop(number, None)
        for place in range((self.sounds.get(number) or self.sound(number)).get("parts", 0)):
            self.live.ask("/stagerig/stems", number, place)
        self.run(.05)
        return [part for _, part in sorted(self.stems.get(number, {}).items())]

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

    def finish_late(self, clip, place, end, **so_far):
        """Live goes on writing this clip for half a second after the stop. so_far: what a script sees of it meanwhile.
        end: what the stand-in calls when the recording of a track or a slot ends"""
        ends = getattr(place, end)

        def late():
            ends()
            whole = dict(is_recording=False, **{name: getattr(clip, name) for name in so_far})
            setattr(place, end, lambda: None)
            self.live.queue.append((self.live.steps + 50, lambda: [setattr(clip, *row) for row in whole.items()]))
            for row in dict(so_far, is_recording=True).items():
                setattr(clip, *row)
        setattr(place, end, late)


class StageCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()  # For the files with the played notes
        self.addCleanup(folder.cleanup)
        patcher = patch.object(tempfile, "tempdir", folder.name)
        patcher.start()
        self.addCleanup(patcher.stop)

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
                        dict(resampling=("Ausgang",)), dict(missing=("Routing.category",)), dict(warps=False),
                        dict(missing=LIVE_11, seek_moves_resume=True, record_starts=False)):
            with self.subTest(**options):
                stage = self.stage(**options)
                drums = stage.live.track("Drums", armed=True)
                number = self.filmed(stage)
                stage.until("recording", 40)
                sound, began = stage.ours()[0], stage.live.now
                self.assertEqual((sound.arm, sound.mute, sound.current_monitoring_state), (True, False, 2))
                self.assertIn(sound.input_routing_type.display_name, ("Resampling", "Ausgang"))
                self.assertTrue(stage.keys.arm and drums.arm)
                self.assertIs(stage.song.view.selected_track, stage.keys)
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
                self.assertTrue(stage.run(.3, lambda: not stage.ours()))
                self.assertFalse(stage.song.step_open)  # What the player does next is a step of its own in Live's Undo.
                self.assertEqual(stage.sound(number), "")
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

    def test_the_file_is_read_when_live_has_finished_it(self):
        stage = self.stage()
        number = stage.record(4.0, film=(1,))
        stage.until("recording").run(3)
        (track,) = stage.ours()
        stage.finish_late(track.writing, track, "record_ends", end_time=5.0)
        stage.take("stop")
        stage.until("review").run(.1)
        self.assertAlmostEqual(stage.sound(number)["end"], 10, delta=.2)
        stage = self.stage()
        stage.record(4.0, film=(1,))
        stage.until("recording").run(3)
        stage.take("stop")
        self.assertTrue(stage.run(.2, lambda: stage.states[-1][1] == "playing"))  # And not a moment later.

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

    def test_a_track_that_did_not_come_or_has_no_name_is_not_ours(self):
        def refuse(track, name, value, put=Track.put):
            if name == "name":
                raise RuntimeError("Live said no.")
            put(track, name, value)

        nothing = patch.multiple(Song, create_audio_track=lambda song, index: None, create_midi_track=lambda song, index: None)
        for patcher in (nothing, patch.object(Track, "put", refuse)):
            stage = self.stage()
            with patcher:
                number = self.filmed(stage)
                stage.until("review", 40)
            self.assertEqual(stage.sound(number)["why"], "Live has no room for another track.")
            self.assertEqual([(t.name, t.arm, t.mute) for t in stage.song.tracks], [("Keys", True, False)])
            self.assertTidy(stage)
            with patcher:  # Now a copy of the take needs a track. Live's own lane has to do.
                stage.take("redo", 0, 0)
                stage.until("recording")
            self.assertEqual([(t.name, t.arm, t.mute) for t in stage.song.tracks], [("Keys", True, False)])

    def test_a_sound_without_a_file_says_so(self):
        stage = self.stage()
        number = self.filmed(stage)
        stage.until("recording", 40).run(1)
        stage.ours()[0].writing.file = ""
        stage.until("review")
        self.assertEqual(stage.sound(number).get("why"), "Live recorded no sound.")

    def test_a_file_with_another_name_is_still_known_as_ours(self):
        stage = self.stage()
        number = self.filmed(stage)
        stage.until("recording", 40).run(1)
        stage.ours()[0].writing.file = "C:/Set/Samples/Recorded/2-Audio 0001.wav"
        stage.until("review")
        self.assertTrue(stage.sound(number)["file"].endswith("2-Audio 0001.wav"))
        stage.live.ask("/stagerig/sound", number, 1)
        stage.run(.3)
        self.assertEqual(stage.ours(), [])

    def test_a_restart_before_third_hand_has_the_file_leaves_no_track(self):
        stage = self.stage()
        self.filmed(stage)
        stage.until("review", 40)
        stage.restart()
        self.assertEqual([t.name for t in stage.song.tracks], ["Keys"])

    def test_an_armed_track_that_an_older_version_has_left_goes(self):
        for armed, left in ((True, []), (False, ["StageRig sound"])):  # Those made no mark. So nobody knows whose it is.
            stage = self.stage()
            old = stage.live.track("StageRig sound", audio=True, armed=armed)
            stage.live.clip(old, 0.0, 8.0, "StageRig sound", "C:/Set/Samples/Recorded/StageRig sound-1.wav")
            stage.restart()
            self.assertEqual([t.name for t in stage.song.tracks], ["Keys"] + left)

    def test_only_the_last_four_sounds_wait_for_third_hand(self):
        stage = self.stage()
        numbers = []
        for _ in range(5):
            numbers.append(stage.record(0.0, end=2.0, quiet=0.0, film=(1,)))
            stage.until("recording").until("review")
        folder = Path(tempfile.gettempdir())
        self.assertEqual(([bool(stage.sound(n)) for n in numbers], len(list(folder.glob("stagerig-notes-*")))),
                         ([False, True, True, True, True], 4))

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

    @patch("stagerig_take.log")
    def test_two_errors_in_a_row_after_a_take_do_not_cost_its_sound(self, _log):
        stage = self.stage()
        stage.song.loop = True
        number = self.filmed(stage)
        stage.until("playing", 40)
        with patch.object(Song, "put", side_effect=RuntimeError("Live said no.")):
            stage.until("idle").run(1)
        self.assertEqual((bool(stage.sound(number)["file"]), len(stage.ours())), (True, 1))
        stage.live.ask("/stagerig/sound", number, 1)
        stage.run(.3)
        self.assertEqual(stage.ours(), [])

    def test_what_the_player_puts_on_the_track_stays(self):
        stage = self.stage()
        stage.live.track("Third Hand sound")  # A MIDI track that only has the name
        number = self.filmed(stage)
        stage.until("review", 40)
        self.assertEqual(len(stage.ours()), 2)
        stage.live.clip(stage.ours()[1], 200.0, 208.0, "Guitar", "C:/Mine/guitar.wav")
        stage.live.ask("/stagerig/sound", number, 1)
        stage.run(.3)
        self.assertEqual([len(track.arrangement_clips) for track in stage.ours()], [0, 2])
        self.filmed(stage)  # So it is the player's now, and the next take makes one of its own.
        stage.until("recording", 40)
        self.assertEqual([t.arm for t in stage.ours()], [False, False, True])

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


class PartTests(StageCase):
    """Next to the whole mix, each instrument, the song and the effects are recorded on their own."""

    def band(self, **options):
        """Keys and a voice that are played, a song, a pad that plays along, and two effects, of which one is used."""
        stage = self.stage(**options)
        live, song = stage.live, stage.song
        song.return_tracks = [live.track(name, audio=True) for name in ("A-Reverb", "B-Delay")]
        song.tracks = [t for t in song.tracks if t.name == "Keys"]
        for track in [stage.keys] + song.return_tracks:
            track.mixer_device = Mixer(live, 2)
        stage.keys.mixer_device.sends[0].value = .5
        self.voice, self.backing = live.track("Voice", audio=True, armed=True), live.track("Song", audio=True)
        self.pad = live.track("Pad")
        self.pad.devices.append(Device(live, "Analog"))
        live.clip(self.backing, 0.0, 200.0, "song", "C:/song.wav")
        live.clip(self.pad, 64.0, 80.0, "pad")
        return stage

    def filmed(self, stage, until="playing"):
        self.number = stage.record(64.0, end=72.0, limit=80.0, quiet=0.0, bars=1, film=(1,))
        stage.until("recording", 40).run(.1)
        self.routes = [(getattr(t.input_routing_type.attached_object, "name", ""), t.input_routing_channel.display_name)
                       for t in stage.song.tracks if t.name.startswith("Third Hand ")]
        if until:
            stage.until(until, 40)
        return stage.sound(self.number)

    def names(self, stage):
        return [(part["kind"], part["name"]) for part in stage.parts(self.number)]

    def test_every_sound_of_the_take_is_recorded_once_behind_its_fader(self):
        for options in (dict(), dict(delay=3, arms_new=False),
                        dict(missing=LIVE_11, record_starts=False, seek_moves_resume=True)):
            with self.subTest(**options):
                stage = self.band(**options)
                before = [(t.name, t.arm, t.mute) for t in stage.song.tracks]
                mix = self.filmed(stage)
                self.assertEqual(self.routes, [("", "")] + [(name, "Post Mixer") for name in (
                    "Keys", "Voice", "Song", "Pad", "A-Reverb")])
                parts = stage.parts(self.number)
                self.assertEqual([(p["kind"], p["name"], p["gain"]) for p in parts],
                                 [("played", "Keys", 1), ("played", "Voice", 1), ("backing", "Song", 1),
                                  ("backing", "Pad", 1), ("return", "A-Reverb", 1)])
                self.assertEqual(len({mix["file"]} | {p["file"] for p in parts}), 6)
                self.assertEqual({key: parts[0][key] for key in ("rate", "warped", "marker")},
                                 {key: mix[key] for key in ("rate", "warped", "marker")})
                self.assertAlmostEqual(parts[0]["start"], mix["start"], places=3)
                stage.until("review").run(1)
                self.assertEqual(len(stage.ours("Third Hand part")), 5)  # Until Third Hand has the files.
                self.assertTrue(all(t.mute and not t.arm for t in stage.ours("Third Hand part")))
                stage.live.ask("/stagerig/sound", self.number, 1)
                stage.run(.5)
                self.assertEqual([(t.name, t.arm, t.mute) for t in stage.song.tracks], before)
                self.assertEqual(stage.parts(self.number) if stage.sound(self.number) else [], [])
                self.assertTidy(stage)

    def test_a_group_is_recorded_behind_its_own_effects_and_only_once(self):
        stage = self.band()
        inner, outer = (stage.live.track(name, group=True) for name in ("Layers", "Band"))
        inner.group_track, inner.output_routing_type = outer, Routing(stage.live, "Band", 5)
        for track in (stage.keys, self.pad):
            track.group_track, track.output_routing_type = inner, Routing(stage.live, "Layers", 5)
        self.backing.group_track = outer  # It goes past the effects of its group.
        outer.mixer_device.sends[1].value = .1
        parts = [("played", "Band"), ("played", "Voice"), ("backing", "Song"), ("return", "A-Reverb"), ("return", "B-Delay")]
        self.filmed(stage)
        self.assertEqual(self.names(stage), parts)
        stage.until("review")
        self.pad.arm, stage.keys.arm = True, False  # Now what plays along comes first in the group.
        stage.live.clip(stage.keys, 64.0, 80.0, "piano")
        self.filmed(stage)
        self.assertEqual(self.names(stage), parts)

    def test_what_nobody_hears_is_no_part(self):
        stage = self.band()
        self.voice.muted_via_solo = True
        self.pad.arrangement_clips[0].muted = True
        self.backing.output_routing_type = Routing(stage.live, "Sends Only", 6)
        self.backing.mixer_device.sends[1].automation_state = 1  # It opens later in the song.
        other = stage.live.track("Another song", audio=True)
        other.mute = True
        stage.live.clip(other, 0.0, 200.0, "other", "C:/other.wav")
        for name, start in (("Early", 54.0), ("Late", 80.0)):
            stage.live.clip(stage.live.track(name, audio=True), start, start + 10, name, "C:/%s.wav" % name)
        midi = stage.live.track("Midi")
        midi.has_audio_output = False
        stage.live.clip(midi, 0.0, 200.0, "notes")
        self.filmed(stage)
        self.assertEqual(self.names(stage), [("played", "Keys"), ("return", "A-Reverb"), ("return", "B-Delay")])
        stage.song.return_tracks[0].mute = True
        self.filmed(stage)
        self.assertEqual(self.names(stage), [("played", "Keys"), ("return", "B-Delay")])
        stage = self.band()
        stage.song.return_tracks[0].mixer_device.sends[1].value = .3  # One effect feeds the other.
        self.voice.arm, self.voice.current_monitoring_state = False, 0  # A microphone that is always on
        self.pad.can_be_armed, self.pad.current_monitoring_state = False, 0  # Its track is frozen.
        self.filmed(stage)
        self.assertEqual(self.names(stage)[1:], [("played", "Voice"), ("backing", "Song"), ("backing", "Pad"),
                                                 ("return", "A-Reverb"), ("return", "B-Delay")])

    def test_a_live_without_the_place_behind_the_fader_gives_its_factor(self):
        for untapped, place, gain in (((), "Post Mixer", 1), (("Post Mixer",), "Post FX", .5)):
            with self.subTest(place):
                stage = self.band(untapped=untapped)
                stage.keys.mixer_device.volume.value = .7  # -6 dB
                self.filmed(stage)
                self.assertEqual({channel for _, channel in self.routes}, {"", place})
                self.assertAlmostEqual(stage.parts(self.number)[0]["gain"], gain, delta=.01)

    def test_without_all_parts_there_is_only_the_whole_mix(self):
        """A mix that lacks an instrument would be worse than the one of the room."""
        def crowded(stage):
            for number in range(5):
                stage.live.clip(stage.live.track("Loop %d" % number, audio=True), 60.0, 90.0, "loop", "C:/loop.wav")

        def silent(stage):
            stage.keys.devices.clear()  # Live doesn't offer it as an input.

        cases = (("Live has no room for another track.", dict(most_tracks=7), None), ("10 tracks sound at once.", {}, crowded),
                 ("Live can't record its own output.", {}, silent),
                 ("Live can't record its own output.", dict(untapped=("Post Mixer", "Post FX")), None))
        for why, options, change in cases:
            with self.subTest(why=why, **options):
                stage = self.band(**options)
                if change:
                    change(stage)
                report = self.filmed(stage)
                self.assertEqual((report.get("alone"), "parts" in report, bool(report["file"])), (why, False, True))
                self.assertEqual((len(stage.ours()), stage.ours("Third Hand part")), (1, []))
                self.assertEqual(stage.path(), ["idle", "countIn", "recording", "playing"])
                self.assertEqual([t.name for t in stage.song.tracks if t.can_be_armed and t.arm], ["Keys", "Voice"])
                stage.until("review")
                self.assertTidy(stage)

    def test_what_the_player_puts_on_the_track_of_a_part_meanwhile_stays(self):
        stage = self.band()
        stage.keys.devices.clear()  # Then Live gets a second to offer it, and after that the parts are given up.
        stage.record(64.0, end=72.0, quiet=0.0, bars=1, film=(1,))
        self.assertTrue(stage.run(1, lambda: len(stage.ours("Third Hand part")) == 4))
        stage.live.clip(stage.ours("Third Hand part")[1], 200.0, 208.0, "Guitar", "C:/Mine/guitar.wav")
        stage.until("recording", 40)
        self.assertEqual([c.name for t in stage.ours("Third Hand part") for c in t.arrangement_clips], ["Guitar"])

    def test_live_gets_a_moment_after_every_track_that_comes_or_goes(self):
        for all_of_them in (True, False):
            with self.subTest(all_of_them=all_of_them):
                stage = self.band()
                if not all_of_them:
                    stage.keys.devices.clear()
                counts = [len(stage.song.tracks)]
                number = stage.record(64.0, end=72.0, quiet=0.0, bars=1, film=(1,))
                stage.run(9, lambda: counts.append(len(stage.song.tracks)))
                stage.until("review").live.ask("/stagerig/sound", number, 1)
                stage.run(1, lambda: counts.append(len(stage.song.tracks)))
                self.assertEqual((max(counts) - counts[0], counts[-1]), (6, counts[0]))
                self.assertLessEqual(max(abs(one - other) for one, other in zip(counts, counts[1:])), 1)

    def test_a_sound_that_comes_in_during_the_take_belongs_to_it(self):
        for moment in ("a track", "an effect"):
            with self.subTest(moment=moment):
                stage = self.band()
                bass = stage.live.track("Bass")
                bass.devices.append(Device(stage.live, "Analog"))
                self.filmed(stage, until="")
                if moment == "a track":
                    stage.keys.arm, bass.arm = False, True
                else:
                    self.pad.mixer_device.sends[1].value = .4
                stage.until("playing", 40)
                report = stage.sound(self.number)
                self.assertIn("came in during the take", report.get("alone", ""))
                self.assertNotIn("parts", report)

    def test_the_parts_go_with_a_take_that_comes_to_nothing(self):
        stage = self.band()
        for wait in (.02, .04, .06, .1, 1):
            with self.subTest(wait=wait):
                before = [t.name for t in stage.song.tracks]
                stage.record(64.0, end=72.0, bars=2, film=(1,))
                stage.run(wait)
                stage.take("stop")
                stage.until("idle").run(1)
                self.assertEqual([t.name for t in stage.song.tracks], before)
                self.assertEqual([t.arm for t in stage.song.tracks], [True, True, False, False])
                self.assertTidy(stage)

    def test_a_redo_uses_the_tracks_again(self):
        stage = self.band()
        self.filmed(stage, until="review")
        first = self.number, stage.parts(self.number)
        stage.keys.arm = False  # So each track gets another source than before.
        self.number = stage.take("redo", 0, 1)
        stage.until("recording", 40)
        self.assertEqual([(t.input_routing_type.attached_object.name, t.input_routing_channel.display_name)
                          for t in stage.ours("Third Hand part") if t.arm],
                         [(name, "Post Mixer") for name in ("Voice", "Song", "Pad")])
        stage.until("review", 40)
        self.assertEqual(len(stage.ours("Third Hand part")), 5)
        self.assertEqual(self.names(stage), [("played", "Voice"), ("backing", "Song"), ("backing", "Pad")])
        self.assertFalse({p["file"] for p in first[1]} & {p["file"] for p in stage.parts(self.number)})
        self.assertEqual(stage.parts(first[0]), first[1])

    def test_a_restart_goes_on_with_the_tracks_of_this_take_only(self):
        stage = self.band()
        self.filmed(stage, until="review")
        files = {p["file"] for p in stage.parts(self.number)}
        self.voice.arm, self.pad.mute = False, True  # So the redo needs fewer tracks. The others are still there.
        self.number = stage.take("redo", 0, 1)
        stage.until("recording", 40)
        stage.restart()
        stage.take("stop")  # What is left of the first one there is longer.
        stage.until("review", 40)
        self.assertEqual(self.names(stage), [("played", "Keys"), ("backing", "Song"), ("return", "A-Reverb")])
        self.assertFalse(files & {p["file"] for p in stage.parts(self.number)})
        stage.live.ask("/stagerig/sound", self.number, 1)
        stage.run(.5)
        self.assertEqual(stage.ours() + stage.ours("Third Hand part"), [])
        self.assertTidy(stage)

    def test_a_restart_after_the_mix_was_deleted_in_live_ends_the_parts(self):
        stage = self.band()
        self.filmed(stage, until="")
        stage.song.delete_track(stage.song.tracks.index(stage.ours()[0]))
        stage.restart()
        stage.until("review", 40).run(.5)
        self.assertEqual((stage.sound(self.number), stage.ours("Third Hand part")), ("", []))
        self.assertTidy(stage)

    def test_a_restart_while_the_tracks_are_prepared_leaves_none_behind(self):
        for at in range(3, 30, 2):
            with self.subTest(at=at):
                stage = self.band()
                before = [(t.name, t.arm, t.mute) for t in stage.song.tracks]
                stage.record(64.0, end=72.0, bars=1, film=(1,))
                stage.run(at / 100)
                stage.restart()
                stage.take("stop")
                stage.run(2)
                self.assertEqual([(t.name, t.arm, t.mute) for t in stage.song.tracks], before)
                self.assertTidy(stage)

    def test_a_question_for_a_part_that_is_not_there_has_no_answer(self):
        stage = self.band()
        first = self.filmed(stage, until="review") and self.number
        stage.live.ask("/stagerig/sound", first, 1)  # Third Hand has these files.
        self.filmed(stage)
        for args in ((self.number, 99), (self.number, -1), (self.number + 1, 0), (first, 0), (self.number,), ()):
            stage.live.ask("/stagerig/stems", *args)
        answers = []
        stage.live.receive = lambda address, args, way: answers.append((address, args[0]))
        stage.run(.1)
        self.assertNotIn(("/stagerig/stems", 1), answers)
        self.assertEqual(stage.live.errors, [])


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

    def test_a_track_that_is_silent_since_the_session_is_heard_in_its_take(self):
        stage = self.stage()
        stage.keys.playing = "stopped"  # Somebody stopped its clip there. It doesn't follow the Arrangement by itself again.
        stage.record(0.0, end=8.0, quiet=0.0)
        stage.until("review", 40).run(.1)
        self.assertIn(stage.keys.arrangement_clips[0], stage.live.heard)
        self.assertFalse(stage.song.back_to_arranger)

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

    def test_a_count_in_that_is_too_short_in_live_is_explained_once_and_never_counted_twice(self):
        silent = "Live has no count-in. Choose 2 bars in the menu next to Live's metronome."
        short = "Live counts in for only 1 bar. Choose 4 bars in the menu next to Live's metronome."
        link = "Live has no count-in while Link is on, so the bars before the take are silent. Turn Link off to hear it."
        for own, bars, with_link, told in ((0, 2, False, silent), (1, 4, False, short), (4, 2, True, link), (2, 2, False, ""),
                                           (4, 2, False, ""), (0, 0, False, ""), (0, 0, True, "")):
            with self.subTest(own=own, bars=bars, link=with_link):
                stage = self.stage(count_in=own, link=with_link)
                stage.record(0.0, bars=bars)
                began = stage.live.now
                stage.until("countIn")
                self.assertEqual(stage.states[-1][5], told)
                self.assertAlmostEqual(stage.states[-1][4], 2 * max(bars, 0 if with_link else own), delta=.1)
                stage.until("recording")
                self.assertAlmostEqual(stage.live.now - began, 2 * max(bars, 0 if with_link else own), delta=.2)
                self.assertEqual(stage.states[-1][5], "")
                stage.run(1)
                stage.take("stop")
                stage.until("review")
                stage.take("redo", bars)
                stage.until("countIn")
                self.assertEqual(stage.states[-1][5], "")

    def test_with_link_live_may_wait_a_bar_for_the_others_before_it_records(self):
        for link, end in ((True, "recording"), (False, "idle")):
            with self.subTest(link=link):
                stage = self.stage(link=link)
                begin, asked = stage.song.begin, []

                def wait(beat):
                    if not asked:
                        stage.live.queue.append((stage.live.steps + 350, lambda: begin(beat)))
                    asked.append(beat)
                stage.song.begin = wait
                stage.record(4.0)
                stage.until("countIn").until(end, 6)
                self.assertEqual(stage.states[-1][5], "" if link else "Live didn't start recording.")

    def test_a_count_in_that_changed_and_is_still_too_short_is_explained_again(self):
        stage, told = self.stage(count_in=0), []
        for own in (0, 1, 1, 4, 0):
            stage.live.count_in = own
            stage.record(0.0, bars=2)
            stage.until("countIn").run(.1)
            told.append(stage.states[-1][5].partition(" Choose")[0])
            stage.take("stop")
            stage.until("idle").run(.2)
        self.assertEqual(told, ["Live has no count-in.", "Live counts in for only 1 bar.", "", "", "Live has no count-in."])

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
                stage.until("idle").run(3)
                self.assertFalse(stage.song.record_mode)
                self.assertEqual((stage.states[-1][5], stage.song.running), ("", playing))  # He knows what he did.
        with self.subTest("he starts Live in the silent bars"):
            stage = self.stage()
            stage.song.loop = True
            stage.record(0.0, bars=2)
            stage.until("countIn").run(1)
            stage.song.begin(0.0)
            stage.until("idle").run(3)
            self.assertEqual((stage.states[-1][5], stage.song.running, stage.song.record_mode, stage.song.loop),
                             ("", True, False, True))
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
                stage.live.played = [(b, .5, 72) for b in range(20)]
                stage.take("redo", 0)
                stage.until("recording").until("review").run(.5)
                kept = [t for t in stage.song.tracks if t.name == "Third Hand kept"]
                self.assertEqual([[(c.name, c.start_time, round(c.end_time)) for c in t.arrangement_clips] for t in kept],
                                 [[("old", 0.0, 16)],  # Once, whole, and not what lies behind the take.
                                  [(track.name, 4.0, 8)]])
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
        failed = "Couldn't keep a copy of the old clip on Keys. Nothing was recorded."
        full = "Live has no room to keep the old clip on Keys. Delete a track you don't need, then try again."
        for options, why in (({"copies": "raise"}, failed), ({"copies": "silent"}, failed), ({"most_tracks": 1}, full)):
            with self.subTest(**options):
                stage = self.stage(**options)
                old = stage.live.clip(stage.keys, 0.0, 16.0, "old")
                stage.record(0.0)
                stage.run(1)
                self.assertEqual(stage.states[-1][1:2] + stage.states[-1][5:], ["idle", why])
                self.assertEqual(stage.keys.arrangement_clips, [old])
                self.assertEqual(len(stage.song.tracks), 1)
                self.assertTrue(stage.keys.arm)
                self.assertTidy(stage)

    def test_a_copy_that_is_not_like_the_old_clip_is_no_copy(self):
        duplicate = Track.duplicate_clip_to_arrangement
        for name, change in (("a note less", lambda c: c.notes.pop()), ("too short", lambda c: setattr(c, "end_time", 15.0)),
                             ("too late", lambda c: setattr(c, "start_time", 1.0))):
            with self.subTest(name):
                stage = self.stage()
                old = stage.live.clip(stage.keys, 0.0, 16.0, "old", notes=[(2.0, 1.0, 60), (4.0, 1.0, 62)])
                with patch.object(Track, "duplicate_clip_to_arrangement", lambda *args: change(duplicate(*args))):
                    stage.record(0.0)
                    stage.run(1)
                self.assertEqual(stage.states[-1][5], "Couldn't keep a copy of the old clip on Keys. Nothing was recorded.")
                self.assertEqual(stage.keys.arrangement_clips, [old])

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

    def test_what_the_player_chooses_during_the_playback_stays(self):
        stage = self.stage()
        stage.keys.current_monitoring_state = 0
        stage.record(0.0, end=8.0, quiet=0.0)
        stage.until("playing").run(1)
        stage.keys.current_monitoring_state = 2
        stage.until("review").run(.5)
        self.assertEqual(stage.keys.current_monitoring_state, 2)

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
                    told = []
                    stage.part.stepped = lambda told=told: told.append(1)
                    stage.take("keep", 1, 0)
                    stage.until("idle").run(1)
                    guides = [c.start_time for t in stage.song.tracks if t.name == "Third Hand sync"
                              for c in t.arrangement_clips]
                    self.assertEqual((guides, len(told)), ([4.0] * there, 1 + there))  # The first one: what was borrowed.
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
                stage.live.manager.midi.clear()  # The end of the recording has sent them too.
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
        self.assertEqual(stage.keys.arrangement_clips, [])
        self.assertTidy(stage)

    @patch("stagerig_take.log")
    def test_any_single_failure_inside_live_ends_tidy(self, _log):
        """Whatever Live refuses, and whenever: recording ends up off, settings are back, and the take is not lost."""
        def play_through(stage):
            stage.live.clip(stage.keys, 0.0, 16.0, "old")
            stage.song.loop, stage.keys.current_monitoring_state = True, 0
            stage.run(.05)
            stage.live.touches = 0
            stage.record(0.0, end=4.0, quiet=0.0)
            stage.run(6.5)
            stage.take("keep", 0, 0)
            stage.run(.1)
            if stage.answers[stage.number] != 1:  # The tap itself met the error, so the take is still open. The player taps again.
                stage.take("keep", 0, 0)
            stage.run(1.4)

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

    @patch("stagerig_take.log")
    def test_another_set_ends_it_quietly(self, _log):
        stage = self.stage()
        stage.record(0.0)
        stage.until("recording").run(1)
        stage.live.close_set()
        stage.run(3)
        self.assertEqual(stage.live.errors, [])
        self.assertEqual(stage.states[-1][1], "idle")
        stage.live.song = stage.song = Song(stage.live)
        stage.keys = stage.live.track("Keys", armed=True)
        stage.song.begin(0.0)
        number = stage.record(8.0)
        stage.run(1)
        # Nothing of the old set is left over that would stop the player here.
        self.assertEqual((stage.answers[number], stage.song.running), ("Stop playback first.", True))
        stage.tap("/stagerig/locate", 32.0)
        stage.run(.1)
        self.assertAlmostEqual(stage.song.position, 32, delta=.3)  # He taps a bar, and Live goes on from there.
        stage.song.stop()
        stage.record(8.0, end=12.0, quiet=0.0)
        stage.until("playing").until("review").run(.5)
        self.assertTidy(stage)

    @patch("stagerig_take.log")
    def test_what_two_errors_in_a_row_have_left_comes_back_with_the_next_start(self, _log):
        stage = self.stage()
        stage.song.loop = True
        number = stage.record(0.0)
        stage.until("recording").run(2)
        put = stage.song.put
        stage.song.put = Mock(side_effect=RuntimeError("Live said no."))
        stage.song.stop()
        stage.song.record(False)
        stage.run(1)
        self.assertEqual((stage.states[-1][1], stage.song.loop), ("idle", False))
        stage.song.put = put
        stage.restart()
        stage.run(1)
        self.assertEqual((stage.states[-1][:2], stage.song.loop), ([number, "review"], True))
        self.assertTidy(stage)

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
