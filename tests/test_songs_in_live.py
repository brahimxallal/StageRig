"""Run the two song parts against Live's delayed transport and real object handles."""

import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from . import fake_live as fake
except ImportError:
    import fake_live as fake

from live_songs import LiveSongs
from stagerig_songs import KEY, Songs, clip_mark, show_takes


class Audio(fake.Clip):
    READ = fake.Clip.READ + ("warping", "looping", "loop_start", "warp_markers", "gain", "pitch_coarse")
    WRITE = fake.Clip.WRITE + ("warping", "looping")

    def __init__(self, live, track, path, start=0):
        super().__init__(live, track, start, start + live.song.tempo / 2, file=path)
        self.warping = self.looping = True
        self.loop_start = self.pitch_coarse = 0
        self.gain = 0.4
        self.warp_markers = [SimpleNamespace(beat_time=i, sample_time=i / 2) for i in (0, 60)]


    def copy(self, track, start, end):
        clip = Audio(self.live, track, self.file, start)
        clip.warping, clip.looping, clip.end_time = self.warping, self.looping, end
        return clip


class Slot(fake.Thing):
    """A slot of the Session. Live 12.0 and 12.1 add files only there."""
    READ, CALL = ("clip", "has_clip"), ("create_audio_clip", "delete_clip")

    def __init__(self, live, track):
        super().__init__(live)
        self.track, self.clip = track, None

    has_clip = property(lambda self: self.clip is not None)

    def create_audio_clip(self, path):
        self.live.imports += 1
        self.clip = Audio(self.live, self.track, path)
        if self.live.failure == "import":
            raise RuntimeError()

    def delete_clip(self):
        self.clip = None


class Channel(fake.Track):
    READ = fake.Track.READ + ("output_routing_type", "output_routing_channel", "muted_via_solo", "clip_slots",
                              "playing_slot_index")
    CALL = fake.Track.CALL + ("get_data", "set_data")
    get_data = fake.Song.get_data

    def __init__(self, live, name, **options):
        super().__init__(live, name, **options)
        self.data, self.clip_slots, self.playing_slot_index = {}, [Slot(live, self)], -1
        self.output_routing_type = self.output_routing_channel = SimpleNamespace(display_name="Main")
        self.muted_via_solo = False

    def create_audio_clip(self, path, beat):
        self.live.imports += 1
        clip = Audio(self.live, self, path, beat)
        self.arrangement_clips.append(clip)
        if self.live.failure == "import":
            raise RuntimeError()
        if self.live.failure == "cut":
            clip.end_time -= 3
        if self.live.failure == "long":
            clip.end_time += 3

    def set_data(self, key, value):
        if self.live.failure == "claim":
            raise RuntimeError()
        self.data[key] = value


class View(fake.Thing):
    READ = WRITE = ("selected_track",)

    def put(self, name, value):
        self.selected_track = value.thing


class Set(fake.Song):
    READ = fake.Song.READ + ("view", "master_track")
    WRITE = fake.Song.WRITE + ("signature_numerator", "signature_denominator", "back_to_arranger")
    CALL = fake.Song.CALL + ("stop_all_clips",)

    def stop_all_clips(self, quantized):
        self.live.stopped_clips += 1
        for track in self.tracks:
            track.playing_slot_index = -1

    def __init__(self, live):
        super().__init__(live)
        self.view = View(live)
        self.master_track = SimpleNamespace(mixer_device=SimpleNamespace(song_tempo=SimpleNamespace(automation_state=0)))

    def put(self, name, value):
        if name.startswith("signature_"):
            meter = list(self.at(self.meters))
            meter[int(name.endswith("denominator"))] = value
            self.meters[self.position] = tuple(meter)
        elif self.live.failure == "cue" and name in ("current_song_time", "start_time"):
            return
        elif self.live.failure == "speed" and name == "tempo" and value != 120:
            return
        else:
            super().put(name, value)

    def add_track(self, audio):
        if len(self.tracks) >= self.live.most_tracks:
            return super().add_track(audio)
        track = self.live.track("New", audio=audio, armed=True)
        for other in self.tracks[:-1]:
            other._arm = False
        self.view.selected_track = track
        self.changed("tracks")
        if self.live.failure == "create":
            raise RuntimeError()
        return track


class Stage(fake.FakeLive):
    def __init__(self):
        super().__init__(delay=2)
        self.song = Set(self)
        self.imports, self.stopped_clips, self.failure = 0, 0, ""
        self.song.view.selected_track = self.track("Keys", armed=True)

    def track(self, name, **options):
        track = Channel(self, name, **options)
        self.song.tracks.append(track)
        return track


class Takes:
    state = "idle"

    def __init__(self, stage):
        self.stage, self.notes = stage, []

    def takes(self):
        return self.notes

    def leave(self):
        self.state = "idle"

    def show(self, file):
        if self.stage.failure == "takes" and file.endswith("2.wav"):
            raise RuntimeError()
        show_takes(self.stage.manager.song, self.notes, file)


class Switching(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.enter(patch.dict(os.environ, HOME=home.name, USERPROFILE=home.name))
        self.folder = Path(home.name) / "Music" / "Third Hand"
        self.folder.mkdir(parents=True)
        self.enter(patch("stagerig_songs.log"))
        self.stage = Stage()
        self.enter(patch("stagerig_songs.time.perf_counter", lambda: self.stage.now))
        self.song = self.stage.song
        self.keys = self.song.tracks[0]
        self.takes = Takes(self.stage)
        self.number, self.sent = 0, []
        self.part = Songs(self.stage.manager, lambda *args: self.sent.append(args), self.takes)
        for n in range(1, 5):
            (self.folder / self.version(n)["file"]).write_bytes(bytes(16))

    def enter(self, context):
        context.start()
        self.addCleanup(context.stop)

    def version(self, n):
        n = int(n)
        bpm = 120 if n != 2 else 96
        return dict(id=str(n), file="StageRig-%012x.wav" % n, title="曲 %s" % n, bytes=16,
                    seconds=30, bpm=bpm, beats=bpm / 2, meter=[3 if n == 2 else 4, 4],
                    key="C", artist="", revision="0" * 10)

    def by_file(self, file):
        return str(int(file[9:21], 16))

    def status(self):
        return json.loads(self.part.handlers()["/stagerig/stat_song"](self.stage.manager.song, [])[1])

    def ask(self, op="load", n=1, **kw):
        self.number += 1
        data = dict(self.version(n), do=op, session=self.part.session, plays=self.part.plays, agree="", keep=[])
        data.update(kw)
        return self.part.handlers()["/stagerig/song"](self.stage.manager.song, [self.number, json.dumps(data)])

    def tick(self, count=1):
        for _ in range(count):
            self.stage.run()
            self.part.step()
        self.assertFalse(self.stage.errors)

    def finish(self, expected=""):
        for _ in range(400):
            self.tick()
            if self.status()["work"] is None:
                break
        self.assertIsNone(self.status()["work"])
        result = self.status()["done"][-1]
        self.assertEqual(result[1], expected)
        return result[2]

    def load(self, n=1, expected="", op="load", **kw):
        self.ask(op, n, **kw)
        return self.finish(expected)

    def drop(self, n=1, name="Audio"):
        track = self.stage.track(name, audio=True)
        track.arrangement_clips.append(Audio(self.stage, track, self.version(n)["file"]))
        return track

    def test_load_prepare_switch_back_and_restart(self):
        self.load()
        one = self.song.tracks[-1]
        self.assertEqual(one.name, "Third Hand: 曲 1")
        self.assertTrue(self.keys.arm)
        self.assertIs(self.song.view.selected_track, self.keys)
        self.assertFalse(one.arm)
        self.assertFalse(one.arrangement_clips[0].warping)
        self.assertFalse(one.arrangement_clips[0].looping)
        self.load(2, op="prepare")
        two = self.song.tracks[-1]
        self.load(3, op="prepare")
        self.assertTrue(two.mute)
        self.song.place(32)
        self.song.meters[16] = (5, 4)
        self.load(2)
        self.assertEqual(self.song.meters[0], (3, 4))
        self.assertEqual(self.song.meters[16], (5, 4))
        self.assertEqual(self.song.tempo, 96)
        self.assertEqual(self.song.marker, 0)
        self.assertEqual([t for t in self.song.tracks[1:] if not t.mute], [two])
        self.load()
        self.assertEqual(len(self.song.tracks), 4)
        self.assertEqual(self.song.tempo, 120)
        self.assertFalse(self.stage.starts)
        one.name = "Renamed"
        self.part.close()
        self.part = Songs(self.stage.manager, lambda *a: None, self.takes)
        self.assertEqual(self.status()["active"]["file"], self.version(1)["file"])
        self.load(op="close")
        self.assertIsNone(self.status()["active"])
        self.assertTrue(all(t.mute for t in self.song.tracks[1:]))

    def test_cancel_before_and_after_import(self):
        self.ask()
        self.tick()
        self.assertEqual(self.status()["work"][2], "import")
        self.ask("cancel", about=1)
        self.finish("cancelled")
        self.assertEqual(self.stage.imports, 0)
        self.ask()
        self.tick(2)
        self.ask("cancel", about=3)
        self.finish("cancelled")
        self.assertTrue(self.song.tracks[-1].mute)
        self.load()
        self.assertEqual(self.stage.imports, 1)

    def test_cancel_first_and_replay_after_history_rolls(self):
        self.ask("cancel", about=2)
        self.ask()
        self.tick()
        self.assertEqual(self.stage.imports, 0)
        for _ in range(70):
            self.load(op="close")
        self.number = 1
        self.ask()
        self.tick(10)
        self.assertEqual(len(self.status()["done"]), 8)
        self.assertEqual(self.stage.imports, 0)

    def test_creation_failures_restore_arm_selection_and_book(self):
        for failure, code in (("create", "failed"), ("claim", "failed"), ("import", "import"),
                              ("cut", "cut"), ("long", "cut")):
            with self.subTest(failure=failure):
                self.stage.failure = failure
                self.load(expected=code)
                self.assertEqual(self.song.tracks, [self.keys])
                self.assertTrue(self.keys.arm)
                self.assertIs(self.song.view.selected_track, self.keys)
                self.assertEqual(json.loads(self.song.data.get(KEY, "{}")).get("tokens", []), [])

    def test_replaced_track_during_import_is_left_alone(self):
        self.ask()
        self.tick()
        self.song.delete_track(1)
        player = self.stage.track("Audio", audio=True)
        self.assertEqual(self.finish("check"), "gone")
        self.assertEqual(self.song.tracks, [self.keys, player])
        self.assertFalse(player.mute)

    def test_take_or_transport_wins_even_inside_switch(self):
        self.load()
        self.song.place(16)
        self.load(2, op="prepare")
        self.ask(n=2)
        self.tick()
        self.takes.state = "countIn"
        self.finish("take")
        self.assertEqual(self.takes.state, "countIn")
        self.assertFalse(self.song.tracks[1].mute)
        self.assertTrue(self.song.tracks[2].mute)
        self.assertEqual(self.song.position, 16)

    def test_busy_and_start_counter(self):
        self.song.record_mode = True
        self.tick(55)
        self.assertFalse(self.status()["free"])
        self.load(expected="take")
        self.song.record_mode = False
        self.ask()
        self.song.begin(0)
        self.song.stop()
        self.finish("played")
        self.assertEqual(self.status()["plays"], 1)
        self.assertEqual(len(self.song.tracks), 1)

    def test_a_song_joins_the_set_while_live_plays(self):
        self.load()
        one = self.song.tracks[-1]
        self.song.begin(8)
        self.tick(3)
        for state in ("idle", "playing"):   # also while a take is being played back
            self.takes.state, self.takes.jobs = state, ["play back"] * (state == "playing")
            self.load(2 if state == "idle" else 3, op="prepare")
            new = self.song.tracks[-1]
            self.assertTrue(self.song.running)
            self.assertEqual((len(self.stage.starts), self.song.tempo, one.mute, new.mute), (1, 120, False, True))
            self.assertTrue(self.keys.arm)
            self.assertIs(self.song.view.selected_track, self.keys)
        self.takes.state, self.takes.jobs = "recording", []
        self.load(4, "take", op="prepare")
        self.assertTrue(self.status()["take"])
        self.takes.state = "idle"
        # Nothing the player hears or has goes away for it.
        self.stage.most_tracks = len(self.song.tracks)
        self.load(4, "room", op="prepare")
        self.assertTrue(self.song.running)

    def test_a_full_set_plays_on(self):
        self.load()
        self.song.begin(8)
        self.stage.most_tracks = len(self.song.tracks)
        self.load(2, "room", play=True)
        self.tick(5)
        self.assertTrue(self.song.running)
        self.assertEqual(self.status()["active"]["file"], self.version(1)["file"])

    def test_the_song_that_is_heard_stays_as_the_player_set_it(self):
        self.load()
        clip = self.song.tracks[-1].arrangement_clips[0]
        self.song.begin(8)
        clip.muted = clip.looping = True
        self.load(op="prepare")
        self.assertTrue(clip.muted and clip.looping and self.song.running)
        self.load(play=True)                             # The player's own Play puts it right.
        self.assertFalse(clip.muted or clip.looping)

    def test_a_loop_of_the_song_before_does_not_hold_the_next_one(self):
        self.load()
        self.song.loop = True
        self.load(play=True)                             # The player loops this very song. That stays.
        self.assertTrue(self.song.loop)
        self.load(2, play=True)
        self.assertFalse(self.song.loop)
        self.song.loop, self.stage.failure = True, "cue"
        self.load(3, "cue", play=True)
        self.assertTrue(self.song.loop)

    def test_play_switches_a_running_set(self):
        self.load()
        self.song.begin(8)
        self.tick(3)
        self.ask(n=2, play=True)
        while not self.stage.imports > 1:
            self.tick()
            self.assertTrue(self.song.running)          # the music goes on until the new song is there
        self.finish()
        self.tick(5)
        self.assertTrue(self.song.running)
        self.assertEqual((self.stage.starts[-1][0], self.song.tempo), (0, 96))
        self.assertEqual([t.mute for t in self.song.tracks[1:]], [True, False])
        self.assertEqual(self.status()["active"]["file"], self.version(2)["file"])
        # A song that was used longest ago makes room, but only once Live stands still.
        self.stage.most_tracks = 3
        self.load(3, play=True)
        self.tick(5)
        self.assertEqual((self.song.running, len(self.song.tracks)), (True, 3))
        self.assertEqual(self.status()["active"]["file"], self.version(3)["file"])
        # Stop without Play: the next song waits at bar 1.
        self.load(2, stop=True)
        self.tick(5)
        self.assertEqual((self.song.running, self.song.position), (False, 0))

    def test_play_while_stopped_and_what_it_leaves_alone(self):
        self.load(play=True)
        self.tick(5)
        self.assertTrue(self.song.running)
        self.takes.state = "recording"
        self.load(2, "take", play=True)
        self.assertTrue(self.song.running)
        self.assertEqual(self.status()["active"]["file"], self.version(1)["file"])
        self.takes.state = "idle"
        self.stage.failure = "speed"
        self.load(2, "switch", play=True)
        self.tick(5)
        self.assertFalse(self.song.running)              # a song that didn't switch never starts
        self.assertEqual(self.status()["active"]["file"], self.version(1)["file"])

    def test_loops_of_the_session_stop_for_a_song(self):
        self.keys.playing_slot_index, self.song.back_to_arranger = 0, True
        self.load(play=True)
        self.tick(5)
        self.assertEqual(self.stage.stopped_clips, 1)
        self.assertFalse(self.song.back_to_arranger)
        self.assertTrue(self.song.running)
        # Also when they were stopped before the tap: nothing of the Arrangement is heard while this is lit.
        self.keys.playing_slot_index, self.song.back_to_arranger = -2, True
        self.load(2, play=True)
        self.tick(5)
        self.assertFalse(self.song.back_to_arranger)

    def test_older_live_12_adds_a_song_through_the_session(self):
        self.stage.missing = {"Channel.create_audio_clip"}
        self.tick(51)
        self.assertTrue(self.status()["clip"])
        self.load()
        track = self.song.tracks[-1]
        self.assertEqual([c.start_time for c in track.arrangement_clips], [0])
        self.assertFalse(track.clip_slots[0].has_clip)
        self.assertFalse(track.arrangement_clips[0].warping or track.arrangement_clips[0].looping)
        self.song.begin(0)
        self.tick(3)
        self.load(2, play=True)
        self.tick(5)
        self.assertEqual((self.song.running, self.song.tempo), (True, 96))
        self.stage.failure = "import"
        self.load(3, "import", op="prepare")
        self.assertEqual(len(self.song.tracks), 3)       # and nothing half-finished stays behind

    def test_refused_request_and_cancel_cannot_change_the_set(self):
        for bad in (dict(file="../recording.wav"), dict(meter=[4, True]), dict(plays=.5),
                    dict(keep=["bad"]), dict(agree="skip"), dict(bpm=float("nan"))):
            with self.assertRaises(ValueError):
                self.ask(**bad)
        self.load(expected="file", bytes=17)
        self.assertEqual(len(self.song.tracks), 1)

    def test_wrong_recording_or_automation_needs_consent(self):
        self.stage.clip(self.keys, 0, 8)
        detail = self.load(expected="other")
        self.assertEqual(detail["music"], ["Keys"])
        self.load(agree="other")
        other = self.stage.track("Bass")
        self.stage.clip(other, 2, 6)
        self.load(2, expected="other")
        self.drop(3)
        self.load(2, expected="double", agree="other")

    def test_changed_take_is_not_a_known_recording(self):
        clip = self.stage.clip(self.keys, 0, 8)
        note = dict(track="Keys", start=0, end=8, song=self.version(1)["file"], mark=clip_mark(clip))
        self.takes.notes.append(note)
        self.load(2)
        self.assertTrue(clip.muted)
        self.load()
        self.assertFalse(clip.muted)
        clip.notes = [(0, 1, 67)]
        self.load(2, expected="other")
        self.assertFalse(clip.muted)

    def test_rollback_on_failed_switch_and_review_survives(self):
        self.load()
        self.song.place(16)
        self.load(2, op="prepare")
        self.takes.state = "review"
        self.stage.failure = "speed"
        self.load(2, "switch")
        self.assertEqual(self.takes.state, "review")
        self.assertEqual(self.song.position, 16)
        self.assertEqual(self.song.meters[0], (4, 4))
        self.assertEqual(self.status()["active"]["file"], self.version(1)["file"])
        self.stage.failure = "takes"
        self.load(2, "uncertain")
        self.assertEqual(self.status()["active"]["file"], self.version(1)["file"])

    def test_manual_placement_and_track_limit(self):
        track = self.drop()
        self.stage.missing = {"Channel.create_audio_clip", "Slot.create_audio_clip", "Set.start_time"}
        self.tick(51)
        self.assertFalse(self.status()["clip"])
        self.load(expected="found")
        self.load(op="place")
        self.assertFalse(track.mute)
        self.load(op="close")
        self.stage.missing = set()
        self.stage.most_tracks = 2
        self.tick(51)
        self.load(2, "room")
        self.assertIn(track, self.song.tracks)

    def test_manual_takeover_restores_player_track_on_cue_failure(self):
        track = self.drop()
        self.song.place(20)
        self.stage.failure = "cue"
        self.load(op="place", expected="cue")
        self.assertFalse(track.data.get(KEY))
        self.assertTrue(track.arrangement_clips[0].warping)
        self.assertTrue(track.arrangement_clips[0].looping)
        self.assertFalse(track.mute)

    def test_old_track_name_is_not_proof_of_ownership(self):
        track = self.drop(name="Third Hand cover")
        self.load(expected="found")
        self.assertFalse(track.data)
        self.assertTrue(track.arrangement_clips[0].warping)

    def test_place_rejects_other_material_and_duplicates(self):
        track = self.drop()
        track.clip_slots.append(SimpleNamespace(has_clip=True))
        self.load(op="place", expected="shared")
        track.clip_slots.clear()
        self.load(op="place")
        copy = self.drop()
        copy.data = dict(track.data)
        self.load(expected="two")
        self.assertFalse(track.mute or copy.mute)

    def test_player_changes_target_mid_switch(self):
        self.load()
        self.load(2, op="prepare")
        self.ask(n=2)
        self.tick()
        self.song.tracks[2].arrangement_clips[0].start_time = 8
        self.finish("check")
        self.assertFalse(self.song.tracks[1].mute)
        self.assertTrue(self.song.tracks[2].mute)

    def test_new_set_while_importing(self):
        self.ask()
        self.tick()
        old = self.part.session
        self.stage.close_set()
        self.stage.song = Set(self.stage)
        self.stage.track("Keys")
        self.tick()
        self.assertNotEqual(self.part.session, old)
        self.assertIsNone(self.status()["active"])
        self.load(expected="set", session=old)
        self.assertEqual(self.stage.imports, 0)

    def test_panic_mute_and_wrong_tempo(self):
        self.load()
        self.song.back_to_arranger = True
        self.tick(55)
        self.assertEqual(self.status()["active"]["why"], "muted")
        self.song.tracks[-1].mute = True
        self.song.tempos[0] = 99
        self.tick(55)
        self.assertEqual(self.status()["active"]["why"], "tempo")

    def test_follow_rejects_shifted_markers(self):
        self.load()
        clip = self.song.tracks[-1].arrangement_clips[0]
        clip.warp_markers[1].beat_time += 1
        self.load(op="follow", on=True, expected="warp")
        self.assertFalse(clip.warping)
        clip.warp_markers[1].beat_time -= 1
        self.load(op="follow", on=True)
        self.assertTrue(self.status()["active"]["follows"])
        self.load(op="follow", on=False)
        self.assertFalse(clip.warping)

    def test_position_and_last_stopped_packet(self):
        self.load()
        self.song.begin(0)
        self.tick(32)
        self.song.stop()
        self.tick(10)
        positions = [args for address, *args in self.sent if address == "/stagerig/position"]
        self.assertEqual([p[2] for p in positions], [1, 1, 1, 0])

    def test_round_trip_without_a_phone_or_reliable_replies(self):
        queue = []
        pc = LiveSongs(lambda *a: queue.append(a), self, lambda: None, lambda: self.stage.now)
        pc.listed = lambda: ["1", "2"]                   # both are in the open list, so both stay in the set
        def sync():
            pc.receive("/stagerig/stat_song", [1, json.dumps(self.status())])
        sync()
        for request in ("1", "2", "1"):
            pc.perform("chooseSong", dict(id=request, request=str(self.number)))
            address, number, text = queue.pop(0)
            self.number += 1
            for _ in range(2):
                self.part.handlers()[address](self.stage.manager.song, [number, text])
            self.tick(25)
            sync()
            self.assertEqual(pc.active_id(), request)
            self.assertIsNone(pc.state()["next"])
        self.assertEqual(self.stage.imports, 2)
        self.assertFalse(self.stage.starts)

    def test_late_write_failures_restore_cue_and_selection(self):
        self.song.place(12)
        touch = self.stage.touch
        for field in ("selected_track", "current_song_time"):
            def fail_once(thing, kind, name, action, changes=False):
                if kind == "writes" and name == field:
                    self.stage.touch = touch
                    self.stage.break_at = self.stage.touches + 1
                    self.stage.break_late = True
                return touch(thing, kind, name, action, changes)

            self.stage.touch = fail_once
            self.load(expected="failed")
            self.tick(5)
            self.assertEqual(self.stage.broke, ("writes", field))
            self.assertIs(self.song.view.selected_track, self.keys)
            self.assertTrue(self.keys.arm)
            self.assertEqual((self.song.marker, self.song.position), (12, 12))

    def test_track_limit_protects_setlist_takes_and_player_content(self):
        self.load()
        self.load(2, op="prepare")
        self.stage.most_tracks = 3
        spare = self.song.tracks[-1]
        self.load(3, "room", keep=[self.version(2)["file"][9:21]])
        self.takes.notes = [dict(song=self.version(2)["file"])]
        self.load(3, "room", op="prepare")
        self.takes.notes.clear()
        spare.clip_slots.append(SimpleNamespace(has_clip=True))
        self.load(3, "room")
        spare.clip_slots.clear()
        self.load(3)
        self.assertNotIn(spare, self.song.tracks)
        self.assertTrue(self.song.tracks[1].mute)

    def test_missing_or_unreadable_set_notes_never_grant_ownership(self):
        self.song.data[KEY] = '{"v":1,"tokens":42}'
        self.load(expected="data")
        self.assertFalse(self.status()["data"])
        self.stage.missing = {"Set.set_data"}
        self.song.data.clear()
        self.load(expected="data")
        self.assertEqual(self.song.tracks, [self.keys])

    def test_packet_size_counts_utf8_bytes(self):
        self.load()
        state = self.part.told
        state["songs"].extend([["%012x" % n, "ready"] for n in range(2, 305)])
        state["found"] = [["%012x" % n, "曲" * 24, 0.0] for n in range(10)]
        state["done"] = [[n, "other", {"music": ["曲" * 24] * 3, "tempo": False}] for n in range(8)]
        wire = self.part._packet()
        packet = json.loads(wire)
        self.assertLess(len(wire.encode()), 8000)
        self.assertLessEqual(len(packet["songs"]), 200)
        self.assertEqual(len(packet["songs"]) + packet["more"], 304)
        self.assertEqual(packet["songs"][0][1], "on")

    def test_copy_or_lost_ownership_during_import_stops_cleanup(self):
        self.ask()
        self.tick()
        original = self.song.tracks[-1]
        copy = self.stage.track("Copy", audio=True)
        copy.data = original.data.copy()
        self.finish("two")
        self.assertEqual(self.song.tracks, [self.keys, original, copy])
        self.assertFalse(self.stage.imports)

    def test_follow_does_not_reclaim_a_track_after_undo(self):
        self.load()
        track = self.song.tracks[-1]
        self.ask("follow", on=True)
        self.tick()
        track.data.clear()
        self.finish("uncertain")
        self.assertFalse(track.data)
        self.assertFalse(self.part.owns(self.stage.manager.song.tracks[-1]))

    def test_unowned_replacement_before_length_check_is_left_alone(self):
        self.ask()
        self.tick(3)
        track = self.song.tracks[-1]
        track.data.clear()
        self.finish("check")
        self.assertIn(track, self.song.tracks)
        self.assertFalse(track.data)
        self.assertTrue(track.mute)


class Both(unittest.TestCase):
    """The app's side and Live's side, with packets between them that a test can lose or hold back."""
    setUp_live, enter, version, by_file = Switching.setUp, Switching.enter, Switching.version, Switching.by_file
    status, drop = Switching.status, Switching.drop

    def setUp(self):
        self.setUp_live()
        self.stage.clip(self.keys, 200, 216, "riff")    # after the songs end, or Live would ask about it
        self.keys.devices = ["Piano"]
        self.vocal = self.stage.track("Vocal", audio=True)
        self.stage.clip(self.vocal, 100, 120, file="C:/mine/vocal.wav")
        self.vocal.mute = False
        self.mine_of_the_player = self.song.tracks[:]
        self.listed, self.wire, self.lose, self.late, self.asked = [], [], 0, [], 0
        self.pc = self.app()
        self.before = self.player()
        self.settle()

    def test_a_song_with_automation_of_the_player_stays(self):
        self.load(1)
        one = self.track_of(1)
        one.mixer_device.volume.automation_state = 1
        self.load(2)
        self.assertIn(one, self.song.tracks)

    def test_a_changed_song_from_an_older_version_stays(self):
        for what, value, stays in (("pitch_coarse", 2, True), ("gain", .9, True), ("gain", .4, True)):
            with self.subTest(what=what, value=value):
                self.doCleanups()
                self.setUp()
                self.load(1)
                one = self.track_of(1)
                note = json.loads(one.data[KEY])
                del note["set"], note["sound"]
                one.data[KEY] = json.dumps(note)
                setattr(one.arrangement_clips[0], what, value)
                self.step(600)
                self.load(2)
                self.assertEqual(one in self.song.tracks, stays)

    def test_a_second_prepared_list_keeps_the_first(self):
        for ids in (["1", "2"], ["3"]):
            self.pc.perform("prepareInLive", {"ids": ids})
            self.settle()
        self.load(4)
        self.assertEqual(sorted(self.songs()), ["1", "2", "3", "4"])

    def app(self):
        pc = LiveSongs(lambda *a: self.wire.append(a), self, lambda: None, lambda: self.stage.now)
        pc.listed = lambda: list(self.listed)
        return pc

    def player(self):
        """Everything that is the player's."""
        def clip(c):
            return c.start_time, c.end_time, c.muted, c.file, c.name, c.notes, c.warping
        return repr([(t.name, t.mute, t.arm, t.solo, t.devices, t.current_monitoring_state, t.color,
                      t.output_routing_type.display_name, t.input_routing_type.display_name,
                      [clip(c) for c in t.arrangement_clips], [s.has_clip for s in t.clip_slots])
                     for t in self.mine_of_the_player])

    def deliver(self):
        packets, self.wire[:] = self.wire[:], []
        for address, *args in packets:
            if address != "/stagerig/song":
                continue
            if self.lose:
                self.lose -= 1
                continue
            try:
                self.part.handlers()[address](self.stage.manager.song, args)
            except ValueError:
                self.pc.receive(address, [0, args[0]])

    def step(self, count=1):
        for _ in range(count):
            self.deliver()
            self.stage.run()
            self.part.step()
            self.pc.receive("/stagerig/stat_song", [1, json.dumps(self.status())])
            if self.stage.steps % 100 == 0:
                self.pc.poll()
            self.audible()
        self.assertFalse(self.stage.errors)

    def settle(self):
        quiet = 0
        for _ in range(3000):
            self.step()
            quiet = 0 if self.wire or self.part.work or self.pc._out else quiet + 1
            if quiet > 60:
                return
        self.fail("It never came to rest.")

    def tap(self, n, go="play"):
        self.asked += 1
        self.pc.perform("chooseSong", dict(request="t%d" % self.asked, id=str(n), go=go))

    def load(self, n, **kw):
        self.tap(n, **kw)
        self.settle()
        self.assertEqual(self.pc.active_id(), str(n))
        self.assertIsNone(self.pc.state()["next"])

    def cancel(self):
        self.pc.perform("cancelSong", {"request": "t%d" % self.asked})

    def songs(self):
        """The songs that have a track of Third Hand in the set."""
        return sorted(self.by_file(Path(t.arrangement_clips[0].file).name) for t in self.song.tracks
                      if t not in self.mine_of_the_player and t.data)

    def audible(self):
        on = [t.name for t in self.song.tracks if t not in self.mine_of_the_player and t.data and not t.mute]
        self.assertLessEqual(len(on), 1, on)

    def track_of(self, n):
        return next(t for t in self.song.tracks if t.data and t.arrangement_clips
                    and t.arrangement_clips[0].file.endswith(self.version(n)["file"]))

    def only(self, *songs, active):
        self.assertEqual(self.songs(), sorted(str(s) for s in songs))
        self.assertEqual(self.player(), self.before)
        self.assertEqual(self.status()["active"]["file"], self.version(active)["file"])
        self.assertEqual(self.pc.active_id(), str(active))
        self.assertEqual(sorted(self.pc.state()["inLive"]), self.songs())
        self.assertIsNone(self.pc.state()["next"])
        self.assertFalse(self.track_of(active).mute)
        self.assertLessEqual(len(json.loads(self.song.data[KEY])["tokens"]), len(songs))

    def test_the_song_before_is_removed(self):
        self.load(1)
        self.load(2)
        self.only(2, active=2)
        self.load(1)                                     # going back is simply loading it again
        self.only(1, active=1)
        self.assertEqual(self.stage.imports, 3)

    def test_a_third_song_overtakes_the_second(self):
        self.load(1)
        self.tap(2)
        while self.stage.imports < 2:
            self.step()
        self.tap(3)
        self.settle()
        self.only(3, active=3)

    def test_a_failed_import_leaves_the_song_before_as_it_was(self):
        self.load(1)
        one = self.track_of(1)
        self.stage.failure = "import"
        self.tap(2)
        self.settle()
        self.stage.failure = ""
        self.assertEqual(self.songs(), ["1"])
        self.assertIs(self.track_of(1), one)
        self.assertFalse(one.mute)
        self.assertEqual(self.pc.state()["next"]["code"], "import")
        self.assertEqual(self.player(), self.before)

    def test_a_cancelled_song_leaves_with_the_next_switch(self):
        self.load(1)
        self.tap(2)
        while self.stage.imports < 2:
            self.step()
        self.cancel()
        self.settle()
        self.assertEqual((self.pc.active_id(), self.track_of(1).mute), ("1", False))
        self.load(3)
        self.only(3, active=3)

    def test_a_loop_that_was_set_by_hand(self):
        self.load(1)
        self.song.loop, self.song.loop_start, self.song.loop_end = True, 4.0, 8.0
        self.stage.failure = "cue"
        self.tap(2)
        self.settle()
        self.stage.failure = ""
        self.assertEqual(self.songs(), ["1", "2"])       # nothing switched, so nothing is removed
        self.assertFalse(self.track_of(1).mute)
        self.assertTrue(self.song.loop)
        self.load(2)
        self.assertEqual((self.song.loop_start, self.song.loop_end), (4.0, 8.0))
        self.only(2, active=2)

    def test_a_recording_refuses_and_changes_nothing(self):
        self.load(1, go="")
        self.takes.state = "recording"
        tracks = self.song.tracks[:]
        self.tap(2)
        self.settle()
        self.assertEqual(self.song.tracks, tracks)
        self.assertEqual((self.pc.active_id(), self.track_of(1).mute), ("1", False))
        self.assertEqual(self.pc.state()["next"]["code"], "take")
        self.assertEqual(self.player(), self.before)

    def test_a_take_that_starts_during_the_switch_keeps_both(self):
        self.load(1)
        self.tap(2)
        while self.stage.imports < 2:
            self.step()
        self.song.record_mode = True
        self.settle()
        self.assertEqual(self.songs(), ["1", "2"])
        self.assertFalse(self.track_of(1).mute)

    def test_a_preloaded_setlist_stays(self):
        self.pc.perform("prepareInLive", dict(ids=["1", "2", "3"]))
        self.settle()
        self.assertEqual(self.songs(), ["1", "2", "3"])
        self.load(1)
        self.load(2)
        self.only(1, 2, 3, active=2)
        self.load(4)
        self.only(1, 2, 3, 4, active=4)
        self.load(3)
        self.only(1, 2, 3, active=3)
        # Also after Third Hand was closed: the set remembers what was put into it.
        self.pc = self.app()
        self.settle()
        self.load(4)
        self.load(1)
        self.only(1, 2, 3, active=1)

    def test_songs_of_the_open_list_stay(self):
        self.listed = ["1", "2"]
        self.load(1)
        self.load(2)
        self.load(3)
        self.load(4)
        self.only(1, 2, 4, active=4)
        self.listed = []                                 # another list is open now
        self.load(3)
        self.only(3, active=3)

    def test_a_song_with_a_kept_take_stays(self):
        self.load(1)
        self.takes.notes.append(dict(track="Keys", start=40, end=44, mark="x", song=self.version(1)["file"]))
        self.load(2)
        self.only(1, 2, active=2)

    def test_a_track_that_the_player_changed_stays(self):
        def device(t):
            t.devices = ["EQ"]

        def lane(t):
            t.take_lanes = [SimpleNamespace(arrangement_clips=[object()])]

        def slot(t):
            t.clip_slots.append(SimpleNamespace(has_clip=True))

        def volume(t):
            t.mixer_device.volume.value = 0.5

        def pitch(t):
            t.arrangement_clips[0].pitch_coarse = 2

        edits = dict(rename=lambda t: setattr(t, "name", "Mine"), device=device, lane=lane, slot=slot,
                     volume=volume, pitch=pitch, solo=lambda t: setattr(t, "solo", True),
                     arm=lambda t: setattr(t, "arm", True), monitor=lambda t: setattr(t, "current_monitoring_state", 0),
                     colour=lambda t: setattr(t, "color", 7), group=lambda t: setattr(t, "group_track", self.vocal),
                     move=lambda t: setattr(t.arrangement_clips[0], "start_time", 8))
        for name, edit in edits.items():
            with self.subTest(name):
                self.setUp()
                self.load(1)
                one = self.track_of(1)
                edit(one)
                self.load(2)
                self.assertIn(one, self.song.tracks)
                self.assertTrue(one.mute)

    def test_a_song_that_follows_lives_tempo_stays(self):
        self.load(1, go="")
        self.pc.perform("followTempo", dict(on=True))
        self.settle()
        self.load(2)
        self.assertEqual(self.songs(), ["1", "2"])

    def test_an_output_the_player_chose_stays_theirs(self):
        self.load(1)
        one = self.track_of(1)
        one.output_routing_type = SimpleNamespace(display_name="Cue")
        self.tap(1)
        self.settle()
        self.tap_button("check")
        self.load(2)
        self.assertIn(one, self.song.tracks)

    def tap_button(self, code):
        self.pc.perform("loadSong", dict(request="t%d" % self.asked, agree=code))
        self.settle()

    def test_two_quick_taps_and_lost_and_late_packets(self):
        self.load(1)
        self.tap(2)
        self.tap(2)
        self.settle()
        self.only(2, active=2)
        self.assertEqual(self.stage.imports, 2)
        for lost in (1, 2, 3):
            with self.subTest(lost=lost):
                self.lose = lost
                self.load(3 if self.pc.active_id() != "3" else 4)
                self.only(int(self.pc.active_id()), active=int(self.pc.active_id()))
        self.tap(1)                                      # this one is held back until the next was asked
        held, self.wire[:] = self.wire[:], []
        self.tap(2)
        self.settle()
        self.wire.extend(held)
        self.settle()
        self.only(2, active=2)

    def test_a_removal_that_fails_is_no_error(self):
        self.load(1)
        with patch.object(Set, "delete_track", lambda *a: (_ for _ in ()).throw(RuntimeError())):
            self.load(2)
        self.assertEqual(self.songs(), ["1", "2"])
        self.load(3)
        self.only(3, active=3)

    def test_undo_brings_a_removed_song_back_as_ours(self):
        self.load(1)
        one = self.track_of(1)
        self.load(2)
        one.alive = True
        self.song.tracks = self.song.tracks + [one]      # Live's Undo, which may leave the set's notes as they are
        self.step(600)
        self.load(1)
        self.only(1, active=1)
        self.assertEqual(self.stage.imports, 2)          # the track that came back is used again

    def test_no_track_goes_while_live_plays_and_a_placed_song_tidies_too(self):
        self.load(1)
        self.assertTrue(self.song.running)
        running, delete = [], Set.delete_track
        with patch.object(Set, "delete_track", lambda song, i: (running.append(song.running), delete(song, i))):
            self.load(2)
            self.drop(3).mute = True                     # already silent, so only one song is ever heard
            self.pc.perform("chooseSong", dict(request="drop", id="3", go="stop"))
            self.settle()
            self.pc.perform("loadSong", dict(request="drop", agree="found"))
            self.settle()
        self.assertEqual(running, [False, False])
        self.assertEqual((self.songs(), self.pc.active_id()), (["3"], "3"))

    def test_a_song_from_an_older_third_hand_stays(self):
        """2.1.0 never took one out, and didn't write down which ones the player had put in for a list."""
        for volume, left in ((0.85, ["1", "2"]), (0.5, ["1", "2"])):
            with self.subTest(volume=volume):
                self.setUp()
                self.load(1)
                one = self.track_of(1)
                note = json.loads(one.data[KEY])
                del note["set"], note["sound"]
                one.data[KEY] = json.dumps(note)
                one.mixer_device.volume.value = volume
                self.step(600)
                self.load(2)
                self.assertEqual(self.songs(), left)

    def test_another_set_keeps_what_was_put_into_it(self):
        self.pc.perform("prepareInLive", dict(ids=["1", "2"]))
        self.settle()
        self.stage.close_set()
        self.stage.song = self.song = Set(self.stage)
        self.song.data[KEY] = json.dumps(dict(v=1, tokens=[], on="", preload=[self.version(3)["file"][9:21]]))
        self.song.view.selected_track = self.stage.track("Keys")
        self.settle()
        self.load(3)
        self.assertEqual(json.loads(self.song.data[KEY])["preload"], [self.version(3)["file"][9:21]])

    def test_random_evenings(self):
        for seed in range(25):
            with self.subTest(seed=seed):
                self.setUp()
                self.evening(random.Random(seed))

    def evening(self, dice):
        preload = []
        for turn in range(14):
            what = dice.choice(["tap", "tap", "tap", "tap", "double", "overtake", "cancel", "fail", "take",
                                "lose", "preload", "list", "stop"])
            n = dice.randint(1, 4)
            note = "turn %d %s %d" % (turn, what, n)
            if what == "preload" and not self.pc.state()["joining"]:
                chosen = dice.sample(["1", "2", "3", "4"], 2)
                preload += chosen  # An earlier list stays ready too.
                self.pc.perform("prepareInLive", dict(ids=chosen))
            elif what == "list":
                self.listed = dice.sample(["1", "2", "3", "4"], dice.randint(0, 2))
            elif what == "stop":
                self.song.stop()
            elif what == "take":
                self.takes.state = "recording"
                self.step(60)
                tracks, on = self.song.tracks[:], self.pc.active_id()
                self.tap(n)
                self.step(100)
                self.assertEqual((self.song.tracks, self.pc.active_id()), (tracks, on), note)
                self.takes.state = "idle"
            else:
                self.stage.failure = "import" if what == "fail" else ""
                self.lose = dice.randint(1, 3) if what == "lose" else 0
                self.tap(n)
                if what == "double":
                    self.tap(n)
                if what in ("overtake", "cancel"):
                    self.step(dice.randint(1, 30))
                    if what == "cancel":
                        self.cancel()
                    else:
                        n = dice.randint(1, 4)
                        self.tap(n)
            self.settle()
            self.stage.failure, self.lose = "", 0
            self.assertEqual(self.player(), self.before, note)
            active = self.status()["active"]
            self.assertEqual(self.pc.active_id(), active and self.by_file(active["file"]), note)
            if what in ("tap", "double", "overtake") and self.pc.state()["next"] is None and active:
                self.assertEqual(self.pc.active_id(), str(n), note)
                needed = {str(n), *preload, *self.listed}
                self.assertFalse(set(self.songs()) - needed, note)
