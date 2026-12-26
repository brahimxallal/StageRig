"""A stand-in for Live's Python objects, with a clock that only moves when a test says so.

It follows what was measured in real Live or is written in Ableton's manual, also where that is inconvenient: a seek
while Live is stopped moves only the display, changes arrive some steps after the call, and a recording replaces what
lay on the main lane. Where nobody has published an answer, a setting of FakeLive decides and the tests try both.

What others have measured in Live 12.4 and 13, and is followed here:
* Steps of Undo: https://github.com/adamjmurray/producer-pal dev/live-api/python-remote-script-api/README.md. Transport, arm
  and saved data are none: https://github.com/fadnavismehul/abletonian docs/engineering/live-control.md, and producer-pal
  dev/plans/live-api-through-python.md
* Automation, and that its state follows a step later: producer-pal dev/live-api/arrangement-automation.md
* How far the loop may reach: https://github.com/valentijnh/livebridge-ableton-mcp docs/LIVE_API_VERIFIED.md
* Which tracks can be an input: producer-pal dev/live-api/specialized-devices/audio-effects.md. That a track without any
  device has Post FX and Post Mixer is a guess.
* Step sequencer clips of Live 13: producer-pal dev/live-api/live-13.md
"""

import itertools
import re
import struct
from collections import namedtuple
from functools import partial
from types import SimpleNamespace

STEP = 0.01  # Seconds between two runs of the timer
LIVE_11 = ("Song.start_time", "Song.is_ableton_link_enabled", "Track.take_lanes", "Track.create_audio_clip",
           "Clip.is_take_lane_clip", "Clip.start_time_listener", "Clip.midi_clip_type",
           "Track.back_to_arranger")
Note = namedtuple("Note", "pitch start_time duration velocity mute")
LEAD = 0.25  # Beats of sound before the first beat of a recording
_numbers = itertools.count(1)


# Changes that Live's Undo takes back. Arm, transport and saved data are none of them.
COUNTED = {("writes", "value"), ("writes", "name"), ("writes", "mute"), ("writes", "muted"), ("writes", "tempo"),
           ("calls", "create_audio_track"), ("calls", "create_midi_track"), ("calls", "delete_track"),
           ("calls", "delete_clip"), ("calls", "duplicate_clip_to_arrangement"), ("calls", "create_audio_clip"),
           ("calls", "insert_device"), ("calls", "delete_device"),
           ("calls", "duplicate_clip_to"), ("calls", "create_scene"), ("calls", "delete_scene")}

# "Available for audio clips only": https://docs.cycling74.com/apiref/lom/clip/
AUDIO = ("sample_rate", "sample_length", "warping", "warp_markers", "gain", "pitch_coarse", "pitch_fine")


class Deleted(TypeError):
    """Live answers with an ArgumentError, a kind of TypeError, when a script touches a deleted object."""


class Vector:
    """Live's own list type: it can be counted, walked through and indexed, nothing else."""

    def __init__(self, items):
        self._items = tuple(items)

    def __len__(self):
        return len(self._items)

    def __getitem__(self, index):
        return self._items[index]


class Handle:
    """What a script holds. Every read makes a new one, so only == tells whether two are the same thing."""
    __hash__ = None

    def __init__(self, thing):
        object.__setattr__(self, "thing", thing)

    def __eq__(self, other):
        if isinstance(other, Handle):
            return self.thing is other.thing
        return other is None and self.thing.gone()  # This is how scripts recognise deleted objects.

    def __ne__(self, other):
        return not self == other

    def __getattr__(self, name):
        thing, live = self.thing, self.thing.live
        kind, _, event = name.rpartition("_listener")[0].partition("_")
        if thing.lacks(name):
            raise AttributeError(name)
        if name.endswith("_has_listener") and name[:-len("_has_listener")] in thing.WATCH:
            return lambda callback: callback in thing.watchers.get(name[:-len("_has_listener")], ())
        if kind in ("add", "remove") and event in thing.WATCH and not thing.lacks(event + "_listener"):
            return lambda callback: live.touch(thing, "calls", name, lambda: thing.listen(kind, event, callback))
        if name in thing.CALL:
            def call(*args, **more):
                args = [a.thing if isinstance(a, Handle) else a for a in args]
                method = getattr(thing, thing.OURS.get(name, name))
                return live.wrap(live.touch(thing, "calls", name, lambda: method(*args, **more), True))
            return call
        if name not in thing.READ:
            raise AttributeError(name)
        if name == "arrangement_clips" and getattr(thing, "is_foldable", False):
            raise RuntimeError("Main, Group and Return Tracks have no arrangement clips")
        if name in AUDIO and getattr(thing, "is_midi_clip", False):
            raise RuntimeError("Only an audio clip has this.")
        return live.wrap(live.touch(thing, "reads", name, lambda: getattr(thing, name)))

    def __setattr__(self, name, value):
        thing = self.thing
        if name not in thing.WRITE or thing.lacks(name):
            raise AttributeError(name)
        thing.live.touch(thing, "writes", name, lambda: thing.put(name, value), True)


class Thing:
    """Something inside Live. Tests use it directly, scripts only through a Handle."""
    READ = WRITE = CALL = WATCH = ()
    OURS = {}  # What a method of Live is called in here, if a test uses its name for something else

    def __init__(self, live):
        self.live, self.alive, self.watchers = live, True, {}

    def gone(self):
        """A track takes its clips and slots along when it is deleted."""
        track = getattr(self, "track", None) or getattr(self, "canonical_parent", None)
        return not self.alive or track is not None and not track.alive

    def lacks(self, name):
        return bool(self.live.missing) and "%s.%s" % (type(self).__name__, name) in self.live.missing

    def put(self, name, value):
        setattr(self, name, value)
        self.changed(name)

    def listen(self, kind, event, callback):
        callbacks = self.watchers.setdefault(event, [])
        if kind == "add":
            if callback in callbacks:
                raise RuntimeError("The listener was connected already.")
            callbacks.append(callback)
        elif callback in callbacks:
            callbacks.remove(callback)
        else:
            raise RuntimeError("The listener was not connected.")

    def changed(self, name):
        for callback in list(self.watchers.get(name, ())):
            self.live.notify(callback)


class Clip(Thing):
    READ = ("start_time", "end_time", "name", "muted", "is_audio_clip", "is_midi_clip", "is_recording", "file_path",
            "is_take_lane_clip", "sample_rate", "sample_length", "start_marker", "warping", "warp_markers",
            "midi_clip_type", "gain", "pitch_coarse", "pitch_fine", "is_arrangement_clip", "length", "looping",
            "loop_start", "loop_end", "has_envelopes")
    WRITE = ("name", "muted")
    is_arrangement_clip, looping, loop_start, has_envelopes = True, False, 0.0, False
    midi_clip_type = 0  # 1: a step sequencer clip of Live 13. Scripts can copy it, but not read its notes.
    CALL = ("get_notes_extended",)
    WATCH = ("start_time", "end_time", "name", "muted", "is_recording", "notes", "start_marker", "gain", "pitch_coarse",
             "pitch_fine", "loop_start", "loop_end")

    def __init__(self, live, track, start, end, name="", file="", notes=()):
        super().__init__(live)
        self.track, self.start_time, self.end_time, self.name, self.file = track, start, end, name, file
        self.notes = list(notes)  # (beat in the Arrangement, length, pitch)
        self.hidden = []          # What a cut left outside of the clip. Live still has these notes and lists them.
        self.muted = self.is_recording = self.is_take_lane_clip = False
        self.is_audio_clip = track.has_audio_input
        self.is_midi_clip = not self.is_audio_clip
        # A recording has a little sound from before its first beat. Two markers say where the beats are in the file.
        self.start_marker, self.markers = 0.0, None
        self.sample_rate, self.warping, self.gain, self.pitch_coarse, self.pitch_fine = 48000.0, live.warps, 0.4, 0, 0.0
        if self.is_audio_clip:
            self.start_marker = LEAD if live.warps else LEAD * 60 / live.song.tempo if hasattr(live, "song") else 0.0

    beats = property(lambda self: self.end_time - self.start_time)
    length = property(lambda self: self.beats * (60 / self.live.song.tempo if self.is_audio_clip and not self.warping else 1))
    loop_end = property(lambda self: self.loop_start + self.length)

    @property
    def sample_length(self):
        return int((self.beats + 2 * LEAD) * 60 / self.live.song.tempo * self.sample_rate)

    @property
    def warp_markers(self):
        return self.markers or [SimpleNamespace(beat_time=b, sample_time=b * 60 / self.live.song.tempo)
                                for b in (0.0, 32.0)]

    @warp_markers.setter
    def warp_markers(self, markers):
        self.markers = markers

    @property
    def file_path(self):
        if not self.is_audio_clip:
            raise RuntimeError("Only audio clips have a file.")
        return self.file

    def get_notes_extended(self, from_pitch, pitch_span, from_time, time_span):
        if self.is_audio_clip:
            raise RuntimeError("An audio clip has no notes.")
        if self.midi_clip_type:
            raise RuntimeError("Notes are only available in MIDI Note Clips")
        origin = self.start_time - self.start_marker if self.is_arrangement_clip else 0.0
        return tuple(Note(pitch, beat - origin, length, 100, False) for beat, length, pitch in self.notes + self.hidden)

    def copy(self, track, start, end):
        shift = start - self.start_time if track is not self.track else 0.0
        notes = [(b + shift, n, p) for b, n, p in self.notes if start <= b + shift < end]
        clip = Clip(self.live, track, start, end, self.name, self.file, notes)
        clip.muted, clip.midi_clip_type = self.muted, self.midi_clip_type
        return clip


class Loop(Clip):
    """A clip in a slot of the Session. Its notes count from its own start, and it is looped.

    start_time is where the song was when it was started last, but end_time is a place in the clip itself:
    https://docs.cycling74.com/apiref/lom/clip/"""
    is_arrangement_clip, looping, beats = False, True, 0.0
    end_time = property(lambda self: self.length)

    def __init__(self, live, track, beats, name="", file="", notes=()):
        self.beats = beats
        super().__init__(live, track, 0.0, beats, name, file, notes)
        self.start_marker = 0.0

    @end_time.setter
    def end_time(self, length):
        pass  # It is as long as its loop.

    def twin(self, track):
        clip = Loop(self.live, track, self.beats, self.name, self.file, self.notes)
        clip.muted, clip.start_marker, clip.midi_clip_type = self.muted, self.start_marker, self.midi_clip_type
        return clip


class Slot(Thing):
    """A slot of the Session: https://docs.cycling74.com/apiref/lom/clipslot/

    Its own is_playing and is_recording are only described for the slots of groups. The clip knows better."""
    READ = ("clip", "has_clip", "canonical_parent")
    CALL, WATCH = ("fire", "stop", "delete_clip", "duplicate_clip_to"), ("has_clip",)

    def __init__(self, live, track):
        super().__init__(live)
        self.canonical_parent, self.clip = track, None

    has_clip = property(lambda self: self.clip is not None)

    def fill(self, clip):
        if self.clip is not None:
            self.clip.alive = False
        self.clip = clip
        self.changed("has_clip")

    def fire(self, launch_quantization=None):
        self.live.later(lambda: self.live.song.launch(self, launch_quantization))

    def stop(self):
        self.canonical_parent.stop_all_clips()

    def delete_clip(self):
        if self.clip is None:
            raise RuntimeError("The slot is empty.")
        if self.canonical_parent.playing is self:
            self.canonical_parent.playing = "stopped"  # "Arrangement playback does not resume until you explicitly tell Live"
        self.fill(None)

    def duplicate_clip_to(self, target):
        if self.clip is None or target.canonical_parent.has_audio_input != self.canonical_parent.has_audio_input \
                or self.live.copies == "raise":
            raise RuntimeError("Live could not copy the clip.")
        if self.live.copies != "silent":
            target.fill(self.clip.twin(target.canonical_parent))

    # --- What the song does with it ---

    def begin(self, beat):
        """The song has come to where this slot was to start. An empty one records if the track is armed."""
        track, live = self.canonical_parent, self.live
        track.end_loop(beat)
        if self.clip is None and track.arm:
            file = "%s/%s-%d.wav" % (live.recorded, track.name, next(_numbers)) if track.has_audio_input else ""
            self.fill(Loop(live, track, 0.0, track.name, file))
            self.clip.is_recording = True
            self.clip.source = track.input_routing_type.attached_object, track.input_routing_channel.display_name
        elif self.clip is not None and live.song.session_record and track.arm:
            live.misuse.append(self.clip)  # Live would record on into the clip.
        track.playing = self if self.clip is not None else "stopped"
        if self.clip is not None:
            self.clip.start_time = beat

    def go_on(self, beat):
        if self.clip.is_recording:
            self.clip.beats = beat - self.clip.start_time

    def end(self):
        """The recording ends. Live keeps the clip and plays it as a loop if the song goes on."""
        clip = self.clip
        if clip is not None and clip.is_recording:
            clip.is_recording = False
            if clip.is_midi_clip:
                clip.notes = [(b - clip.start_time, n, p) for b, n, p in self.live.played
                              if clip.start_time <= b < clip.start_time + clip.beats]
            clip.changed("is_recording")


class Scene(Thing):
    READ = ("name",)
    name = ""


class View(Thing):
    """What is selected: https://docs.cycling74.com/apiref/lom/song_view/"""
    READ = WRITE = ("selected_track", "selected_scene")
    selected_scene = chosen = None
    selected_track = property(lambda self: self.chosen or self.live.song.tracks[0],  # One always is.
                              lambda self, track: setattr(self, "chosen", track))

    def put(self, name, value):
        super().put(name, value.thing)


class Lane(Thing):
    READ = ("name", "arrangement_clips")

    def __init__(self, live, name):
        super().__init__(live)
        self.name, self.arrangement_clips = name, []


class Parameter(Thing):
    READ, WRITE = ("name", "original_name", "value", "min", "max", "is_enabled", "automation_state"), ("value",)
    CALL = ("str_for_value", "begin_gesture", "end_gesture", "re_enable_automation")
    WATCH = ("name", "value", "automation_state")

    def str_for_value(self, value):
        """The text on Live's own control. A mixer fader is not linear in dB below 0.4."""
        if self.name not in ("Track Volume", "Send"):
            return "%.2f" % value
        if value <= 0:
            return "-inf dB"
        top = 6.0 if self.name == "Track Volume" else 0.0
        db = top + 40 * (value - 1) if value >= .4 else top - 24 - 150 * (.4 - value)
        return "%.1f dB" % db

    def __init__(self, live, name, value=0.0, low=0.0, high=1.0):
        super().__init__(live)
        self.name = self.original_name = name
        self.value, self.min, self.max, self.is_enabled = value, low, high, True
        self.automation_state = 0  # 0 none, 1 plays, 2 overridden
        self.lane, self.gestures = [], []  # (beat, value) in the Arrangement, and True or False for each begin and end
        self.by_hand = []  # Moves that Live 13 could still capture

    def put(self, name, value):
        """The value is there at once. What it does to the automation shows a moment later."""
        assert self.min <= value <= self.max, (self.name, value)  # Live raises here.
        song, moved, before = getattr(self.live, "song", None), value != self.value, self.value
        super().put(name, value)
        if moved and song:
            song.remember(lambda: Thing.put(self, name, before), lambda: Thing.put(self, name, value))
            if song.running and self.gestures[-1:] == [True]:
                self.by_hand.append((song.position, value))
            if song.takes_down(self):
                self.lane.append((song.position, value))
                self.live.later(lambda: self.turn(1))
            elif self.automation_state == 1:
                self.live.later(lambda: self.turn(2))

    def turn(self, state):
        self.automation_state = state
        self.live.overridden = [p for p in self.live.overridden if p is not self] + [self] * (state == 2)
        self.changed("automation_state")
        self.live.song.changed("re_enable_automation_enabled")

    def begin_gesture(self):
        self.gestures.append(True)

    def end_gesture(self):
        self.gestures.append(False)

    def re_enable_automation(self):
        if self.automation_state == 2:
            self.live.later(lambda: self.turn(1))


class Device(Thing):
    """type: 1 instrument, 2 audio effect, 4 MIDI effect"""
    READ = ("name", "class_name", "class_display_name", "type", "can_have_chains", "can_have_drum_pads", "parameters", "is_active")
    WRITE, WATCH = ("name",), ("name", "parameters")

    def __init__(self, live, name, controls=0, type=1, chains=False):
        super().__init__(live)
        self.name = self.class_name = self.class_display_name = name
        self.type, self.can_have_chains = type, chains
        self.can_have_drum_pads, self.is_active = False, True
        self.parameters = [Parameter(live, "Device On", 1.0)]
        self.parameters += [Parameter(live, "%s %d" % (name, n + 1), 0.0, 0.0, 127.0) for n in range(controls)]


def pitch(live, value=0, name="Pitch"):
    """Live's own Pitch effect. Its class name stays when the player renames it."""
    effect = Device(live, name, type=4)
    effect.class_name, effect.class_display_name = "MidiPitcher", "Pitch"
    effect.parameters.append(Parameter(live, "Pitch", value, -128, 128))
    return effect


class Mixer(Thing):
    READ, WATCH = ("volume", "panning", "sends", "song_tempo"), ("sends",)  # The tempo is there only on Main.

    def __init__(self, live, sends):
        super().__init__(live)
        self.volume = Parameter(live, "Track Volume", 0.85)
        self.panning = Parameter(live, "Track Panning", 0.0, -1.0, 1.0)
        self.sends = [Parameter(live, "Send", 0.0) for _ in range(sends)]


class Routing(Thing):
    READ = ("display_name", "category", "attached_object")

    def __init__(self, live, name, category=0, track=None):
        """category: 0 external, 2 resampling, 3 Main, 4 track, 5 the group around it, 6 none"""
        super().__init__(live)
        self.display_name, self.category, self.attached_object = name, category, track


class Track(Thing):
    READ = ("name", "arm", "mute", "can_be_armed", "implicit_arm", "is_foldable", "has_midi_input", "has_audio_input",
            "output_meter_level", "output_meter_left", "output_meter_right", "current_monitoring_state", "arrangement_clips",
            "take_lanes", "devices", "solo",
            "color", "group_track", "mixer_device", "input_routing_type", "input_routing_channel",
            "available_input_routing_types", "available_input_routing_channels", "clip_slots", "has_audio_output",
            "output_routing_type", "muted_via_solo", "playing_slot_index", "back_to_arranger", "is_grouped")
    WRITE = ("name", "arm", "implicit_arm", "mute", "solo", "current_monitoring_state", "input_routing_type",
             "input_routing_channel", "back_to_arranger")
    CALL = ("duplicate_clip_to_arrangement", "create_audio_clip", "delete_clip", "get_data", "set_data", "stop_all_clips",
            "insert_device", "delete_device")
    WATCH = ("name", "arm", "mute", "solo", "color", "arrangement_clips", "devices", "input_routing_type",
             "input_routing_channel")

    def __init__(self, live, name, audio=False, armed=False, group=False):
        super().__init__(live)
        self.name, self._arm, self.is_foldable, self.can_be_armed = name, armed, group, not group
        self.has_audio_input, self.has_midi_input = audio, not audio
        self.mute = self.implicit_arm = False
        self.current_monitoring_state = 1  # 0 In, 1 Auto, 2 Off
        self.arrangement_clips, self.take_lanes, self.devices = [], [], []
        self.solo, self.color, self.group_track = False, 0xffc560, None
        self.mixer_device = Mixer(live, len(live.song.return_tracks) if hasattr(live, "song") else 0)
        self.input_routing_type, self.input_routing_channel = Routing(live, "All Ins"), Routing(live, "All Channels")
        self.writing, self.covered, self.loud_at = None, [], -9.0
        self.output_routing_type, self.muted_via_solo, self.routed = Routing(live, "Main", 3), False, -99
        self.clip_slots, self.data = [Slot(live, self) for _ in getattr(getattr(live, "song", None), "scenes", ())], {}
        self.playing = self.index = None  # The slot that plays instead of the Arrangement, or "stopped"
        self.born = live.steps if hasattr(live, "steps") else 0
        self.has_audio_output = True  # Not so for a MIDI track without an instrument.
        self.lane = []  # What Mute has in the Arrangement
        self.meters = 0.0, 0.0  # Left and right, from 0 to 1 as Live draws them

    is_grouped = property(lambda self: self.group_track is not None)

    def whole(self):
        """The track with its mixer and its devices. When it is deleted, none of them is alive for a script any more."""
        mixer = self.mixer_device
        return [self, mixer, mixer.volume, mixer.panning, *mixer.sends, *self.devices,
                *[parameter for device in self.devices for parameter in device.parameters]]

    @property
    def arm(self):
        if not self.can_be_armed:
            raise RuntimeError("This track has no Arm button.")
        return self._arm

    @arm.setter
    def arm(self, on):
        self._arm = bool(on)
        if on and self.live.one_arm:
            for other in self.live.song.tracks:
                other._arm = other is self

    @property
    def available_input_routing_types(self):
        """A track that was just made does not know them yet."""
        kinds = [Routing(self.live, "All Ins")]
        if self.has_audio_input and self.live.steps - self.born > self.live.delay:
            kinds += [Routing(self.live, name, 2) for name in self.live.resampling]
            song = self.live.song
            kinds += [Routing(self.live, track.name, 4, track) for track in song.tracks + song.return_tracks
                      if track is not self and (track.has_audio_input or track.is_foldable
                                                or any(d.type != 4 for d in track.devices))]
        return kinds

    @property
    def available_input_routing_channels(self):
        """They depend on the input that is chosen and follow it a moment later. Only a track has the three taps."""
        source = self.input_routing_type.attached_object
        if source is None or self.live.steps - self.routed <= self.live.delay:
            return [Routing(self.live, "")]
        before = ["Pre FX"] if any(d.type == 1 for d in source.devices) else []
        return [Routing(self.live, name) for name in before + ["Post FX", "Post Mixer"] if name not in self.live.untapped]

    @property
    def playing_slot_index(self):
        """-1 while the track follows the Arrangement, and -2 when its clips were stopped."""
        if self not in self.live.song.tracks:
            raise RuntimeError("Main and Return Tracks have no clip slots.")  # apiref/lom/track: not in return/master tracks
        if self.index is not None:
            return self.index
        return self.clip_slots.index(self.playing) if isinstance(self.playing, Slot) else -2 if self.playing else -1

    @playing_slot_index.setter
    def playing_slot_index(self, index):  # Tests can claim it without playing anything.
        self.index = index

    back_to_arranger = property(lambda self: self.playing is not None)

    def end_loop(self, beat):
        if isinstance(self.playing, Slot):
            self.playing.end()

    def stop_all_clips(self, quantized=True):
        """The track stays silent then. It follows the Arrangement again only with Back to Arrangement."""
        def change():
            if self.playing is not None:
                self.end_loop(self.live.song.position)
                self.playing = "stopped"
        self.live.later(change)

    def put(self, name, value):
        if name == "back_to_arranger":
            assert not value  # Live only knows the way back.
            return self.live.later(lambda: self.end_loop(self.live.song.position) or setattr(self, "playing", None))
        if name in ("input_routing_type", "input_routing_channel"):
            value = value.thing  # What Live itself reads of it later is no access of a script.
        if name == "input_routing_type":
            def route():
                self.routed, self.input_routing_channel = self.live.steps, Routing(self.live, "")
                super(Track, self).put(name, value)
            return self.live.later(route)
        if name == "input_routing_channel":
            assert value.display_name in [c.display_name for c in self.available_input_routing_channels], value.display_name
        elif name == "mute" and value != self.mute and self.live.song.takes_down(self):
            self.lane.append((self.live.song.position, value))  # "Try recording automation for ... the Track Activator switch"
        super().put(name, value)

    def meter(self, side):
        if not self.has_audio_output:
            raise RuntimeError("Tracks without audio output have no output meter.")
        self.live.meters_read += side  # Whether Live has them at all is asked with the left one.
        return self.meters[side]

    output_meter_left = property(lambda self: self.meter(0))
    output_meter_right = property(lambda self: self.meter(1))

    @property
    def output_meter_level(self):
        return 0.6 if self.live.now - self.loud_at < 1.0 else 0.0  # The meter holds a peak for a second.

    def insert_device(self, name, index):
        """Only Live's own devices, by the name in its browser: https://docs.cycling74.com/apiref/lom/track/"""
        assert name == "Pitch", name
        self.devices = self.devices[:index] + [pitch(self.live)] + self.devices[index:]
        self.changed("devices")

    def delete_device(self, index):
        self.devices[index].alive = False
        self.devices = self.devices[:index] + self.devices[index + 1:]
        self.changed("devices")

    def clip_at(self, beat):
        return next((c for c in self.arrangement_clips if c.start_time <= beat < c.end_time), None)

    def get_data(self, key, default):
        return self.data.get(key, default)

    def set_data(self, key, value):
        self.data[key] = value

    def cut(self, start, end, spare=None):
        """Make room on the main lane. What reaches out at either side stays, the rest is gone."""
        clips = []
        for clip in self.arrangement_clips:
            if clip is spare or clip.end_time <= start or clip.start_time >= end:
                clips.append(clip)
                continue
            left, right, was, notes = clip.start_time < start, clip.end_time > end, clip.start_time, list(clip.notes)
            if left and right:
                clips.append(clip.copy(self, end, clip.end_time))
            elif not left and not right:
                clip.alive = False
                continue
            clip.start_time, clip.end_time = (clip.start_time, start) if left else (end, clip.end_time)
            clip.notes = [n for n in notes if clip.start_time <= n[0] < clip.end_time]
            clip.hidden += [n for n in notes if n not in clip.notes]
            clip.start_marker += clip.start_time - was
            clips.append(clip)
        self.arrangement_clips = sorted(clips, key=lambda c: c.start_time)

    # --- Recording ---

    def record_from(self, beat):
        self.covered = [n for c in self.arrangement_clips for n in c.notes]
        file = "%s/%s-%d.wav" % (self.live.recorded, self.name, next(_numbers)) if self.has_audio_input else ""
        self.writing = Clip(self.live, self, beat, beat, self.name, file)
        self.writing.source = self.input_routing_type.attached_object, self.input_routing_channel.display_name
        self.writing.is_recording = True
        self.arrangement_clips = self.arrangement_clips + [self.writing]
        self.changed("arrangement_clips")

    def record_to(self, beat):
        self.writing.end_time = beat
        self.cut(self.writing.start_time, beat, self.writing)

    def record_ends(self):
        clip, self.writing = self.writing, None
        clip.is_recording = False
        if clip.end_time - clip.start_time < 0.001:
            self.arrangement_clips = [c for c in self.arrangement_clips if c is not clip]
        elif self.has_midi_input:
            notes = self.live.played + (self.covered if self.live.song.arrangement_overdub else [])
            clip.notes = [n for n in notes if clip.start_time <= n[0] < clip.end_time]
        if clip in self.arrangement_clips:
            # Live keeps the take in a lane. An older lane is used again only if nothing in it comes after the start.
            lane = next((x for x in self.take_lanes
                         if all(c.end_time <= clip.start_time for c in x.arrangement_clips)), None)
            if lane is None:
                lane = Lane(self.live, "Take %d" % (len(self.take_lanes) + 1))
                self.take_lanes.append(lane)
            saved = clip.copy(self, clip.start_time, clip.end_time)
            saved.is_take_lane_clip = True
            lane.arrangement_clips.append(saved)
        self.changed("arrangement_clips")

    # --- Calls ---

    def main_lane(self, clip):
        """Given a clip in a take lane, Live 12.4 works on the main lane instead, without a word."""
        if clip.is_take_lane_clip:
            self.live.misuse.append(clip)
            clip = clip.track.clip_at(clip.start_time)
        return clip

    def duplicate_clip_to_arrangement(self, clip, beat):
        clip = self.main_lane(clip)
        if clip.is_audio_clip != self.has_audio_input or self.writing or self.live.copies == "raise":
            raise RuntimeError("Live could not copy the clip.")
        if self.live.copies == "silent":
            return None
        end = beat + clip.end_time - clip.start_time
        self.cut(beat, end)
        copy = clip.copy(self, beat, end)
        self.arrangement_clips = self.arrangement_clips + [copy]
        self.changed("arrangement_clips")
        return copy

    def create_audio_clip(self, path, beat):
        if not self.has_audio_input or self.writing:
            raise RuntimeError("Live could not add the file.")
        self.cut(beat, beat + 1.0)
        self.arrangement_clips = self.arrangement_clips + [Clip(self.live, self, beat, beat + 1.0, "file", path)]
        self.changed("arrangement_clips")
        return self.arrangement_clips[-1]

    def delete_clip(self, clip):
        clip = self.main_lane(clip)
        clip.alive = False
        self.arrangement_clips = [c for c in self.arrangement_clips if c is not clip]
        self.changed("arrangement_clips")


class Cue(Thing):
    READ, CALL, WATCH = ("name", "time"), ("jump",), ("name", "time")

    def __init__(self, live, name, time):
        super().__init__(live)
        self.name, self.time = name, time

    def jump(self):
        """Tried in real Live: a jump also moves the place where Continue starts, while a seek does not."""
        song = self.live.song
        self.live.later(lambda: song.seek(self.time) if song.running else song.place(self.time))


class Song(Thing):
    """The transport. position is what Live shows, marker is where Play starts, resume is where Continue starts."""
    @property
    def loop_length(self):
        return self.loop_end - self.loop_start

    @loop_length.setter
    def loop_length(self, length):
        self.loop_end = self.loop_start + length

    SWITCHES = ("loop", "punch_in", "punch_out", "arrangement_overdub", "back_to_arranger", "session_automation_record")
    WRITE = SWITCHES + ("loop_start", "loop_length", "current_song_time", "start_time", "record_mode", "tempo", "metronome",
                        "session_record", "clip_trigger_quantization")
    READ = WRITE + ("master_track", "tracks", "return_tracks", "cue_points", "is_playing", "is_counting_in", "count_in_duration",
                    "signature_numerator", "signature_denominator", "is_ableton_link_enabled", "session_record",
                    "session_record_status",
                    "re_enable_automation_enabled", "root_note", "scale_name", "scenes", "view", "can_undo", "can_redo")
    CALL = ("start_playing", "stop_playing", "continue_playing", "create_midi_track", "create_audio_track",
            "delete_track", "get_data", "set_data", "re_enable_automation", "begin_undo_step", "end_undo_step", "undo", "redo",
            "stop_all_clips", "create_scene", "delete_scene")
    OURS = {"undo": "take_back", "redo": "do_again"}
    # Live has listeners for all of these since 11.0: https://docs.cycling74.com/apiref/lom/song/
    WATCH = SWITCHES + ("tracks", "return_tracks", "record_mode", "is_playing", "is_counting_in", "tempo", "start_time",
                        "re_enable_automation_enabled", "current_song_time", "metronome", "signature_numerator",
                        "signature_denominator", "root_note", "scale_name", "cue_points")
    session_automation_record = True  # Automation Arm. The tests start with the setting that does harm.
    depth, step_open, undo = 0, False, ()  # undo: how many changes each step of Live's Undo has
    steps, undone = (), ()                 # What those steps were: ((back, again), ...), and the steps that Redo would bring

    def __init__(self, live):
        super().__init__(live)
        self.position = self.marker = self.resume = self.count_to = 0.0
        self.running = self.record_mode = self.is_counting_in = self.session_record = self.metronome = False
        self.loop = self.punch_in = self.punch_out = self.arrangement_overdub = self.away = False
        self.scenes, self.fired = [Scene(live) for _ in range(8)], {}  # fired: slots that wait, and for what
        self.view, self.clip_trigger_quantization = View(live), 4      # 0 none, 4 one bar
        self.view.selected_scene = self.scenes[0]
        self.loop_start, self.loop_end = 0.0, 16.0
        self.tempos, self.meters = {0.0: 120.0}, {0.0: (4, 4)}
        self.tracks, self.return_tracks, self.cue_points, self.data = [], [], [], {}
        self.root_note, self.scale_name = 0, "Major"
        self.master_track = Track(live, "Main", audio=True)
        self.master_track.mixer_device.song_tempo = Parameter(live, "Song Tempo", 120.0, 20.0, 999.0)

    @property
    def back_to_arranger(self):
        """Lights up when a track doesn't follow the Arrangement. Tests can switch it on for no track in particular."""
        return self.away or any(track.playing is not None for track in self.tracks)

    @back_to_arranger.setter
    def back_to_arranger(self, away):
        self.away = away
        for track in self.tracks:
            if not away:
                track.end_loop(self.position)
                track.playing = None

    def at(self, table):
        """Tempo and meter can change along the Arrangement. The count-in has those of the place it leads to."""
        place = self.count_to if self.is_counting_in else self.position
        return table[max([beat for beat in table if beat <= place + 1e-6] or [min(table)])]

    current_song_time = property(lambda self: self.position)
    start_time = property(lambda self: self.marker)
    tempo = property(lambda self: self.at(self.tempos))
    signature_numerator = property(lambda self: self.at(self.meters)[0])
    signature_denominator = property(lambda self: self.at(self.meters)[1])
    is_playing = property(lambda self: self.running or self.is_counting_in and self.live.plays_while_counting)
    count_in_duration = property(lambda self: {0: 0, 1: 1, 2: 2, 4: 3}[self.live.count_in])
    is_ableton_link_enabled = property(lambda self: self.live.link)

    re_enable_automation_enabled = property(lambda self: bool(self.live.overridden))

    def takes_down(self, thing):
        """Whether Live writes a change of this control into the Arrangement, or into the clip that is being recorded.

        "During Session-to-Arrangement recording ... manual changes to parameters in tracks that are being recorded from the
        Session" are always recorded, "when recording new material directly to the Arrangement, the Automation Arm button
        determines": https://www.ableton.com/en/manual/automation-and-editing-envelopes/ 25.1
        """
        plays = any(track.playing_slot_index >= 0 and (thing is track or thing in [track.mixer_device.volume, track.mixer_device.panning]
                                         + track.mixer_device.sends + [p for d in track.devices for p in d.parameters])
                    for track in self.tracks)
        return self.running and (self.record_mode and plays or (self.record_mode or self.session_record or self.session_record_status)
                                 and self.session_automation_record)

    @property
    def session_record_status(self):
        """The Session Record button, or "the session slot-recording state" as Live calls it. session_record is only the
        button for overdubs: https://docs.cycling74.com/apiref/lom/song/"""
        return int(any(getattr(slot.clip, "is_recording", False) for track in self.tracks for slot in track.clip_slots))

    def re_enable_automation(self):
        for parameter in self.live.overridden:
            parameter.re_enable_automation()

    def note_change(self):
        """Live puts everything a script changes into one step, however far apart, until something closes it."""
        if not self.step_open:
            self.steps = self.steps[:len(self.undo)] + ((),)  # Some tests forget the older ones.
            self.undo, self.step_open, self.undone = self.undo + (0,), True, ()
        self.undo = self.undo[:-1] + (self.undo[-1] + 1,)

    def remember(self, back, again):
        """How to take back the change that is being made, and how to make it again."""
        if self.step_open:
            self.steps = self.steps[:-1] + (self.steps[-1] + ((back, again),),)

    def by_hand(self, change):
        """The player changes something in Live. That is a step of its own."""
        self.step_open = False
        self.note_change()
        change()
        self.step_open = False

    can_undo = property(lambda self: bool(self.undo and self.steps))
    can_redo = property(lambda self: bool(self.undone))

    def take_back(self):
        """Undo: the last step goes, whoever made it."""
        def change():
            step = self.steps[-1]
            self.undone += ((self.undo[-1], step),)
            self.undo, self.steps, self.step_open = self.undo[:-1], self.steps[:-1], False
            for back, _ in reversed(step):
                back()
        self.live.later(change)
        return "Undo"

    def do_again(self):
        def change():
            count, step = self.undone[-1]
            self.undone, self.undo, self.steps = self.undone[:-1], self.undo + (count,), self.steps + (step,)
            for _, again in step:
                again()
        self.live.later(change)
        return "Redo"

    def begin_undo_step(self):
        if not self.depth:
            self.step_open = False
        self.depth += 1

    def end_undo_step(self):
        """The one that ends a group leaves its step open. One without a group closes the step."""
        if self.depth:
            self.depth -= 1
        else:
            self.step_open = False

    # --- What a script asks for. Live does it a moment later. ---

    @property
    def song_length(self):
        return max([self.loop_end] + [c.end_time for t in self.tracks for c in t.arrangement_clips]) + 32

    def put(self, name, value):
        if name in ("loop_start", "loop_length"):  # These two are there at once, and each write is checked alone.
            if (value + self.loop_length if name == "loop_start" else self.loop_start + value) > self.song_length + 1e-6:
                raise RuntimeError("Cannot set the Loop behind the song length")
            length = self.loop_length
            setattr(self, name, value)
            if name == "loop_start":
                self.loop_length = length
            return self.changed(name)
        action = {"current_song_time": self.seek, "record_mode": self.record,
                  "start_time": lambda beat: setattr(self, "marker", beat),
                  "tempo": lambda bpm: self.tempos.update({0.0: bpm})}.get(name)

        def change():
            if action:
                action(value)
            else:
                setattr(self, name, value)
            self.changed(name)
        self.live.later(change)

    def start_playing(self):
        self.live.later(lambda: self.begin(self.marker))

    def continue_playing(self):
        self.live.later(lambda: self.begin(self.resume))

    def stop_playing(self):
        self.live.later(self.stop)

    # --- What happens then ---

    def seek(self, beat):
        self.cut_take()
        self.position = beat
        if not self.running and self.live.seek_moves_resume:
            self.resume = beat
        self.write()

    def place(self, beat):
        self.position = self.marker = self.resume = beat
        self.changed("current_song_time")

    def begin(self, beat):
        """Play from a place. A script that calls this while Live runs starts it over."""
        self.cut_take()
        records = self.record_mode or any(slot.clip is None and slot.canonical_parent.arm for slot in self.fired.values())
        bars = 0 if self.live.link or self.running or not records else self.live.count_in
        self.position = self.count_to = beat
        numerator, denominator = self.at(self.meters)
        self.position -= bars * numerator * 4.0 / denominator
        self.running, self.is_counting_in = not bars, bool(bars)
        self.live.starts.append((beat, self.record_mode))
        for track in self.tracks:  # What played in the Session when Live was stopped starts again.
            if isinstance(track.playing, Slot):
                track.playing.clip.start_time = beat
        self.changed("is_playing")
        self.changed("is_counting_in")
        self.write()

    # --- The Session ---

    def launch(self, slot, quantization=None):
        """A slot was fired, and most often that also starts the song. The slot waits for the next bar if Live is set so."""
        slot.now = quantization == 0 or quantization is None and not self.clip_trigger_quantization
        self.fired[id(slot.canonical_parent)] = slot
        if not self.running and not self.is_counting_in and self.live.fire_starts:
            self.begin(self.marker)

    def play_slots(self):
        beats = self.signature_numerator * 4.0 / self.signature_denominator
        for key, slot in list(self.fired.items()):
            if slot.now or self.position % beats < .05:
                del self.fired[key]
                slot.begin(self.position)
        for track in self.tracks:
            if isinstance(track.playing, Slot):
                track.playing.go_on(self.position)
                if self.record_mode:
                    self.live.misuse.append(track.playing.clip)  # Live would write it into the Arrangement.

    def stop_all_clips(self, quantized=True):
        for track in self.tracks:
            track.stop_all_clips(quantized)

    def create_scene(self, index):
        if len(self.scenes) >= self.live.most_scenes:
            raise RuntimeError("This edition of Live has no room for another scene.")
        place = len(self.scenes) if index == -1 else index
        self.scenes = self.scenes[:place] + [Scene(self.live)] + self.scenes[place:]
        for track in self.tracks:
            track.clip_slots = track.clip_slots[:place] + [Slot(self.live, track)] + track.clip_slots[place:]
        self.view.selected_scene = self.scenes[place]
        return self.scenes[place]

    def delete_scene(self, index):
        self.scenes = self.scenes[:index] + self.scenes[index + 1:]
        for track in self.tracks:
            slot = track.clip_slots[index]
            if slot.has_clip:
                slot.delete_clip()
            slot.alive = False
            track.clip_slots = track.clip_slots[:index] + track.clip_slots[index + 1:]

    def stop(self):
        if not self.running and not self.is_counting_in:
            self.place(0.0)  # A second Stop goes back to the start of the set.
            return
        self.cut_take()
        self.fired = {}
        for track in self.tracks:
            track.end_loop(self.position)  # The clip stays the one that plays when Live is started again.
        self.resume = self.count_to if self.is_counting_in else self.position
        self.position = self.resume
        self.running = self.is_counting_in = False
        if self.live.stop_ends_record:
            self.record(False)
        self.changed("is_playing")
        self.changed("is_counting_in")

    def record(self, on):
        if bool(on) == self.record_mode:
            return
        self.record_mode = bool(on)
        self.write()
        self.changed("record_mode")
        if on and not self.running and self.live.record_starts:
            self.begin(self.marker)

    def write(self):
        """Every armed track gets a clip while Live records, and Punch narrows that to the loop."""
        now = self.running and self.record_mode and (not self.punch_in or self.position >= self.loop_start) \
            and (not self.punch_out or self.position < self.loop_end)
        for track in self.tracks:
            if now and track.can_be_armed and (track.arm or track.implicit_arm):
                if track.writing is None:
                    track.record_from(self.position)
                track.record_to(self.position)
            elif track.writing is not None:
                track.record_ends()

    def cut_take(self):
        """A jump or a stop ends the clips that are being recorded."""
        for track in self.tracks:
            if track.writing is not None:
                track.record_to(self.position)
                track.record_ends()

    def advance(self, seconds):
        if self.is_counting_in:
            self.position += seconds * self.tempo / 60
            if self.position < self.count_to - 1e-9:
                return
            self.position, self.is_counting_in, self.running = self.count_to, False, True
            self.changed("is_counting_in")
            self.changed("is_playing")
        elif self.running:
            before, self.position = self.position, self.position + seconds * self.tempo / 60
            if self.loop and before < self.loop_end <= self.position:
                self.cut_take()
                self.position = self.loop_start
        else:
            return
        self.play_slots()
        self.changed("current_song_time")
        self.write()
        self.sound()

    def sound(self):
        """What can be heard now: clips on tracks that are on and not on Monitor In. One in the Session comes first."""
        for track in self.tracks:
            slot = track.playing
            clip = slot.clip if isinstance(slot, Slot) else track.clip_at(self.position) if slot is None else None
            if clip is not None and clip.is_recording:
                if any(beat <= self.position < beat + length for beat, length, _ in self.live.played):
                    track.loud_at = self.live.now
                continue
            if track.writing is not None or track.can_be_armed and track.arm and self.record_mode:
                if any(beat <= self.position < beat + length for beat, length, _ in self.live.played):
                    track.loud_at = self.live.now
            elif clip and not (clip.muted or track.mute or self.away or track.current_monitoring_state == 0):
                track.loud_at = self.live.now
                if clip not in self.live.heard:
                    self.live.heard.append(clip)

    # --- Tracks and saved data. These happen at once. ---

    def add_track(self, audio):
        if len(self.tracks) >= self.live.most_tracks:
            raise RuntimeError("This edition of Live has no room for another track.")
        track = Track(self.live, "New", audio, armed=self.live.arms_new)
        if self.live.arms_new:
            for other in self.tracks:
                other._arm = False
        self.tracks = self.tracks + [track]
        self.view.selected_track = track
        self.write()
        self.changed("tracks")
        return track

    def create_midi_track(self, index):
        return self.add_track(False)

    def create_audio_track(self, index):
        return self.add_track(True)

    def delete_track(self, index):
        gone = self.tracks[index]
        whole = gone.whole()

        def put_back():
            for thing in whole:
                thing.alive = True  # Nobody has published whether a script would find the same object again.
            self.tracks = self.tracks[:index] + [gone] + self.tracks[index:]
            self.changed("tracks")

        def delete():
            for thing in whole:
                thing.alive = False
            self.tracks = self.tracks[:index] + self.tracks[index + 1:]
            self.changed("tracks")
        delete()
        self.remember(put_back, delete)

    def get_data(self, key, default):
        return self.data.get(key, default)

    def set_data(self, key, value):
        self.data[key] = value


class Window(Thing):
    """What Live shows: https://docs.cycling74.com/apiref/lom/application_view/"""
    READ = WATCH = ("focused_document_view",)
    focused_document_view = "Arranger"  # or "Session"


class Application(Thing):
    READ, CALL = ("view",), ("get_major_version", "get_minor_version", "get_bugfix_version")

    def __init__(self, live, version):
        super().__init__(live)
        self.view, self.version = Window(live), version

    def get_major_version(self):
        return self.version[0]

    def get_minor_version(self):
        return self.version[1]

    def get_bugfix_version(self):
        return self.version[2]


class Osc:
    """Behaves like the pinned AbletonOSC server, without a network."""

    def __init__(self, live):
        self.live, self.handlers, self.inbox, self.options = live, {}, [], {}
        self._remote_addr, self._socket, self.open = ("127.0.0.1", 11001), self, True

    def setsockopt(self, level, option, value):
        self.options[option] = value

    def add_handler(self, address, handler):
        self.handlers[address] = handler

    def send(self, address, params=(), remote_addr=None):
        if not self.open:
            raise OSError("The socket is closed.")
        self.live.receive(address, params, "answer")

    def process(self):
        """Like the pinned one it never raises, but an error in a handler ends this round."""
        try:
            while self.open and self.inbox:
                address, params, sender = self.inbox.pop(0)
                self._remote_addr = (sender, 11001)
                if address in self.handlers:
                    self.reply(address, self.handlers[address](params))
                elif "*" in address:
                    for name, handler in self.handlers.items():
                        if re.match(address.replace("*", "[^/]+"), name):
                            try:
                                answer = handler(params)
                            except (ValueError, AttributeError):
                                continue
                            self.reply(name, answer)
        except Exception as error:
            self.live.errors.append(error)

    def reply(self, address, answer):
        if answer is not None:
            assert isinstance(answer, tuple), answer
            self.send(address, answer)


def song_answers(live):
    """AbletonOSC's own answers about the song, as song.py, handler.py and application.py of the pinned version give them."""
    song, osc, ears, last = live.manager.song, live.manager.osc_server, {}, [-1.0]

    def get(name, args=()):
        if name == "cue_points":
            return tuple(x for cue in song.cue_points for x in (cue.name, cue.time))
        return (getattr(song, name),)

    def beat():
        before, last[0] = last[0], song.current_song_time
        if last[0] < before or int(last[0]) > int(before):
            osc.send("/live/song/get/beat", (int(last[0]),))

    def listen(name, args):
        stop(name, args)
        ears[name] = beat if name == "beat" else lambda: osc.send("/live/song/get/" + name, get(name))
        getattr(song, "add_%s_listener" % ("current_song_time" if name == "beat" else name))(ears[name])
        if name != "beat":
            ears[name]()

    def stop(name, args):
        if name in ears:
            getattr(song, "remove_%s_listener" % ("current_song_time" if name == "beat" else name))(ears.pop(name))

    for name in ("current_song_time", "metronome", "record_mode", "root_note", "scale_name", "signature_denominator",
                 "signature_numerator", "tempo", "is_playing", "cue_points", "beat"):
        osc.add_handler("/live/song/start_listen/" + name, partial(listen, name))
        osc.add_handler("/live/song/stop_listen/" + name, partial(stop, name))
        if name != "beat":
            osc.add_handler("/live/song/get/" + name, partial(get, name))
    osc.add_handler("/live/application/get/version", lambda args: live.app.version[:2])
    return ears


class Timer:
    """Live.Base.Timer. An error in the callback stops it for good."""

    def __init__(self, live, callback, interval, repeat=False, start=False):
        self.live, self.callback, self.repeat, self.running = live, callback, repeat, start
        self.every = max(1, round(interval / 1000.0 / STEP))
        live.timers.append(self)

    def start(self):
        self.running = True

    def stop(self):
        self.running = False

    def fire(self):
        if self.running and self.live.steps % self.every == 0:
            self.running = self.repeat
            try:
                self.callback()
            except Exception as error:
                self.running = False
                self.live.errors.append(error)


class Manager:
    """The control surface that AbletonOSC gives to attach()."""

    def __init__(self, live):
        self.live, self.osc_server, self.midi, self.owned, self.messages = live, Osc(live), [], [], []
        self.schedule_message(0, self.tick)

    @property
    def song(self):
        return self.live.wrap(self.live.song)

    def tick(self):
        self.osc_server.process()
        self.schedule_message(1, self.tick)

    def schedule_message(self, ticks, callback):
        self.messages.append((self.live.steps + max(1, ticks * 10), callback))

    def register_disconnectable(self, thing):
        self.owned.append(thing)
        return thing

    def register_slot(self, subject, listener, event):
        getattr(subject, "add_%s_listener" % event)(listener)
        return self.register_disconnectable(SimpleNamespace(
            disconnect=lambda: getattr(subject, "remove_%s_listener" % event)(listener)))

    def _send_midi(self, message):
        self.midi.append(message)

    def disconnect(self):
        self.osc_server.open = False
        self.messages = []
        for thing in reversed(self.owned):
            thing.disconnect()


class FakeLive:
    def __init__(self, delay=1, record_starts=True, count_in=0, plays_while_counting=True, stop_ends_record=False,
                 arms_new=True, copies="work", most_tracks=99, link=False, seek_moves_resume=False, missing=(),
                 warps=True, one_arm=False, resampling=("Resampling",), version=(12, 3, 1), untapped=(), most_scenes=99,
                 fire_starts=True):
        self.delay = delay                        # Steps until Live has done what a script asked for
        self.record_starts = record_starts        # Live's setting "Start Playback with Record"
        self.count_in = count_in                  # Live's own count-in in bars: 0, 1, 2 or 4
        self.plays_while_counting = plays_while_counting
        self.stop_ends_record = stop_ends_record
        self.arms_new = arms_new                  # Live 12.4 arms a new track by itself
        self.copies = copies                      # "work", "raise", or "silent": nothing happens
        self.most_tracks, self.link, self.seek_moves_resume = most_tracks, link, seek_moves_resume
        self.most_scenes, self.fire_starts = most_scenes, fire_starts  # Whether a fired slot also starts the song
        self.warps = warps                        # Live warps what it records
        self.one_arm = one_arm                    # Arming a track disarms the others
        self.resampling = resampling              # What Live calls its own output, as an input
        self.untapped = untapped                  # Places of a track that this Live doesn't offer as an input
        self.recorded = "C:/Set/Samples/Recorded"
        self.missing = frozenset(missing)         # What this version of Live doesn't have, like "Song.start_time"
        self.now, self.steps, self.queue, self.timers = 1000.0, 0, [], []
        self.reads = self.writes = self.calls = self.touches = self.meters_read = 0
        self.break_at, self.break_late, self.broke, self.notifying = 0, False, None, False
        self.played = []                          # What the player plays: (beat, length, pitch)
        self.overridden = []                      # Parameters whose lane waits for Re-Enable Automation
        self.heard, self.starts, self.misuse, self.errors, self.got = [], [], [], [], []
        self.song = Song(self)
        self.manager = Manager(self)
        self.app = Application(self, version)
        self.module = SimpleNamespace(
            Base=SimpleNamespace(Timer=lambda callback, interval, repeat=False, start=False:
                                 Timer(self, callback, interval, repeat, start)),
            Application=SimpleNamespace(get_application=lambda: self.wrap(self.app)))

    # --- For tests ---

    def track(self, name, **options):
        self.song.tracks = self.song.tracks + [Track(self, name, **options)]
        return self.song.tracks[-1]

    def clip(self, track, start, end, name="", file="", notes=((0.0, 1.0, 60),)):
        notes = () if track.has_audio_input else [(start + beat, length, pitch) for beat, length, pitch in notes]
        track.arrangement_clips = track.arrangement_clips + [Clip(self, track, start, end, name, file, notes)]
        track.changed("arrangement_clips")
        return track.arrangement_clips[-1]

    def ask(self, address, *args, sender="127.0.0.1"):
        """A packet for AbletonOSC. OSC numbers have 32 bits, so 33.3 arrives as 33.29999923706055."""
        self.manager.osc_server.inbox.append(
            (address, [struct.unpack("f", struct.pack("f", a))[0] if isinstance(a, float) else a for a in args], sender))

    def receive(self, address, args, way):
        self.got.append((address, tuple(args), way))

    def run(self, seconds=0.0, until=None):
        """Let time pass, a hundredth of a second at a time. Returns whether `until` came true."""
        for _ in range(max(1, round(seconds / STEP))):
            self.now += STEP
            self.steps += 1
            self.song.advance(STEP)
            due, self.queue = [q for q in self.queue if q[0] <= self.steps], [q for q in self.queue if q[0] > self.steps]
            for _, change in due:
                change()
            for timer in self.timers:
                timer.fire()
            messages, manager = self.manager.messages, self.manager
            manager.messages = [m for m in messages if m[0] > self.steps]
            for when, callback in messages:
                if when <= self.steps:
                    callback()
            if until is not None and until():
                return True
        return until is None

    def close_set(self):
        """Another set is opened: every object that scripts still hold is dead."""
        song = self.song
        for thing in [song] + song.tracks + [c for t in song.tracks for c in t.arrangement_clips]:
            thing.alive = False

    def capture_automation(self):
        """The player taps Capture Automation of Live 13. It "retrieves changes made with the mouse, keyboard, Push, or a MIDI
        controller": https://www.ableton.com/en/release-notes/live-13-beta/. A script can't call it, and nobody has published
        whether it also takes what a script changes. Here it takes only what was announced with a gesture."""
        found = []
        for track in self.song.tracks + self.song.return_tracks + [self.song.master_track]:
            mixer = track.mixer_device
            for parameter in [mixer.volume, mixer.panning, *mixer.sends, *[p for d in track.devices for p in d.parameters]]:
                if self.app.version[0] >= 13 and parameter.by_hand:
                    parameter.lane += parameter.by_hand
                    parameter.by_hand = []
                    found.append(parameter)
        return found

    # --- For the objects above ---

    def later(self, change):
        if self.delay:
            self.queue.append((self.steps + self.delay, change))
        else:
            change()

    def notify(self, callback):
        before, self.notifying = self.notifying, True
        try:
            callback()
        except Exception as error:
            self.errors.append(error)
        finally:
            self.notifying = before

    def touch(self, thing, kind, name, action, changes=False):
        """Does what a script asks for and counts it. Refuses what Live refuses, and fails where a test wants it."""
        setattr(self, kind, getattr(self, kind) + 1)
        self.touches += 1
        fails = self.touches == self.break_at
        if changes and self.notifying:
            raise RuntimeError("Changes cannot be triggered by notifications. You will need to defer your response.")
        if thing.gone():
            raise Deleted("Python argument types did not match the C++ signature.")
        if fails:
            self.broke = (kind, name)
        if fails and not self.break_late:
            raise RuntimeError("Live said no.")
        if (kind, name) in COUNTED:
            self.song.note_change()
        result = action()
        if fails:
            raise RuntimeError("Live said no, but did it.")
        return result

    def wrap(self, value):
        if isinstance(value, Thing):
            return Handle(value)
        if isinstance(value, list):
            return Vector(self.wrap(item) for item in value)
        return value
