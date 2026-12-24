"""A stand-in for Live's Python objects, with a clock that only moves when a test says so.

It follows what was measured in real Live or is written in Ableton's manual, also where that is inconvenient: a seek
while Live is stopped moves only the display, changes arrive some steps after the call, and a recording replaces what
lay on the main lane. Where nobody has published an answer, a setting of FakeLive decides and the tests try both.
"""

import itertools
import re
import struct
from collections import namedtuple
from types import SimpleNamespace

STEP = 0.01  # Seconds between two runs of the timer
LIVE_11 = ("Song.start_time", "Song.is_ableton_link_enabled", "Track.take_lanes", "Track.create_audio_clip",
           "Clip.is_take_lane_clip", "Clip.start_time_listener")
Note = namedtuple("Note", "pitch start_time duration velocity mute")
LEAD = 0.25  # Beats of sound before the first beat of a recording
_numbers = itertools.count(1)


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
        return other is None and not self.thing.alive  # This is how scripts recognise deleted objects.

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
            def call(*args):
                args = [a.thing if isinstance(a, Handle) else a for a in args]
                return live.wrap(live.touch(thing, "calls", name, lambda: getattr(thing, name)(*args), True))
            return call
        if name not in thing.READ:
            raise AttributeError(name)
        return live.wrap(live.touch(thing, "reads", name, lambda: getattr(thing, name)))

    def __setattr__(self, name, value):
        thing = self.thing
        if name not in thing.WRITE or thing.lacks(name):
            raise AttributeError(name)
        thing.live.touch(thing, "writes", name, lambda: thing.put(name, value), True)


class Thing:
    """Something inside Live. Tests use it directly, scripts only through a Handle."""
    READ = WRITE = CALL = WATCH = ()

    def __init__(self, live):
        self.live, self.alive, self.watchers = live, True, {}

    def lacks(self, name):
        return bool(self.live.missing) and "%s.%s" % (type(self).__name__, name) in self.live.missing

    def put(self, name, value):
        setattr(self, name, value)
        self.changed(name)

    def listen(self, kind, event, callback):
        callbacks = self.watchers.setdefault(event, [])
        if kind == "add":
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
            "is_take_lane_clip", "sample_rate", "sample_length", "start_marker", "warping", "warp_markers")
    WRITE = ("name", "muted")
    CALL = ("get_notes_extended",)
    WATCH = ("start_time", "end_time", "name", "muted", "is_recording")

    def __init__(self, live, track, start, end, name="", file="", notes=()):
        super().__init__(live)
        self.track, self.start_time, self.end_time, self.name, self.file = track, start, end, name, file
        self.notes = list(notes)  # (beat in the Arrangement, length, pitch)
        self.hidden = []          # What a cut left outside of the clip. Live still has these notes and lists them.
        self.muted = self.is_recording = self.is_take_lane_clip = False
        self.is_audio_clip = track.has_audio_input
        self.is_midi_clip = not self.is_audio_clip
        # A recording has a little sound from before its first beat. Two markers say where the beats are in the file.
        self.sample_rate, self.warping, self.markers = 48000.0, live.warps, None
        self.start_marker = 0.0
        if self.is_audio_clip:
            self.start_marker = LEAD if live.warps else LEAD * 60 / live.song.tempo if hasattr(live, "song") else 0.0

    @property
    def sample_length(self):
        return int((self.end_time - self.start_time + 2 * LEAD) * 60 / self.live.song.tempo * self.sample_rate)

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
        origin = self.start_time - self.start_marker
        return tuple(Note(pitch, beat - origin, length, 100, False) for beat, length, pitch in self.notes + self.hidden)

    def copy(self, track, start, end):
        shift = start - self.start_time if track is not self.track else 0.0
        notes = [(b + shift, n, p) for b, n, p in self.notes if start <= b + shift < end]
        clip = Clip(self.live, track, start, end, self.name, self.file, notes)
        clip.muted = self.muted
        return clip


class Lane(Thing):
    READ = ("name", "arrangement_clips")

    def __init__(self, live, name):
        super().__init__(live)
        self.name, self.arrangement_clips = name, []


class Parameter(Thing):
    READ, WRITE = ("name", "original_name", "value", "min", "max", "is_enabled", "automation_state"), ("value",)
    CALL, WATCH = ("str_for_value",), ("name", "value")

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

    def put(self, name, value):
        assert self.min <= value <= self.max, (self.name, value)  # Live raises here.
        super().put(name, value)


class Device(Thing):
    """type: 1 instrument, 2 audio effect, 4 MIDI effect"""
    READ = ("name", "class_name", "type", "can_have_chains", "can_have_drum_pads", "parameters", "is_active")
    WRITE, WATCH = ("name",), ("name", "parameters")

    def __init__(self, live, name, controls=0, type=1, chains=False):
        super().__init__(live)
        self.name, self.class_name, self.type, self.can_have_chains = name, name, type, chains
        self.can_have_drum_pads, self.is_active = False, True
        self.parameters = [Parameter(live, "Device On", 1.0)]
        self.parameters += [Parameter(live, "%s %d" % (name, n + 1), 0.0, 0.0, 127.0) for n in range(controls)]


class Mixer(Thing):
    READ, WATCH = ("volume", "sends"), ("sends",)

    def __init__(self, live, sends):
        super().__init__(live)
        self.volume = Parameter(live, "Track Volume", 0.85)
        self.sends = [Parameter(live, "Send", 0.0) for _ in range(sends)]


class Routing(Thing):
    READ = ("display_name", "category")

    def __init__(self, live, name, category="external"):
        super().__init__(live)
        self.display_name, self.category = name, category


class Track(Thing):
    READ = ("name", "arm", "mute", "can_be_armed", "implicit_arm", "is_foldable", "has_midi_input", "has_audio_input",
            "output_meter_level", "current_monitoring_state", "arrangement_clips", "take_lanes", "devices", "solo",
            "color", "group_track", "mixer_device", "input_routing_type", "input_routing_channel",
            "available_input_routing_types", "clip_slots", "has_audio_output")  # get_data and set_data below, as Live has them
    WRITE = ("name", "arm", "mute", "solo", "current_monitoring_state", "input_routing_type")
    CALL = ("duplicate_clip_to_arrangement", "create_audio_clip", "delete_clip", "get_data", "set_data")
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
        self.clip_slots, self.data = [], {}
        self.born = live.steps if hasattr(live, "steps") else 0
        self.has_audio_output = True  # Not so for a MIDI track without an instrument.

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
            kinds += [Routing(self.live, name, "resampling") for name in self.live.resampling]
        return kinds

    @property
    def output_meter_level(self):
        return 0.6 if self.live.now - self.loud_at < 1.0 else 0.0  # The meter holds a peak for a second.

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
    READ, CALL = ("name", "time"), ("jump",)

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

    SWITCHES = ("loop", "punch_in", "punch_out", "arrangement_overdub", "back_to_arranger")
    WRITE = SWITCHES + ("loop_start", "loop_length", "current_song_time", "start_time", "record_mode", "tempo", "metronome")
    READ = WRITE + ("master_track", "tracks", "return_tracks", "cue_points", "is_playing", "is_counting_in", "count_in_duration",
                    "signature_numerator", "signature_denominator", "is_ableton_link_enabled", "session_record")
    CALL = ("start_playing", "stop_playing", "continue_playing", "create_midi_track", "create_audio_track",
            "delete_track", "get_data", "set_data")
    WATCH = SWITCHES + ("tracks", "return_tracks", "record_mode", "is_playing", "is_counting_in", "tempo", "start_time")

    def __init__(self, live):
        super().__init__(live)
        self.position = self.marker = self.resume = self.count_to = 0.0
        self.running = self.record_mode = self.is_counting_in = self.session_record = self.metronome = False
        self.loop = self.punch_in = self.punch_out = self.arrangement_overdub = self.back_to_arranger = False
        self.loop_start, self.loop_end = 0.0, 16.0
        self.tempos, self.meters = {0.0: 120.0}, {0.0: (4, 4)}
        self.tracks, self.return_tracks, self.cue_points, self.data = [], [], [], {}
        self.master_track = Track(live, "Main", audio=True)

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

    # --- What a script asks for. Live does it a moment later. ---

    def put(self, name, value):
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

    def begin(self, beat):
        """Play from a place. A script that calls this while Live runs starts it over."""
        self.cut_take()
        bars = 0 if self.live.link or self.running or not self.record_mode else self.live.count_in
        self.position = self.count_to = beat
        numerator, denominator = self.at(self.meters)
        self.position -= bars * numerator * 4.0 / denominator
        self.running, self.is_counting_in = not bars, bool(bars)
        self.live.starts.append((beat, self.record_mode))
        self.changed("is_playing")
        self.changed("is_counting_in")
        self.write()

    def stop(self):
        if not self.running and not self.is_counting_in:
            self.place(0.0)  # A second Stop goes back to the start of the set.
            return
        self.cut_take()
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
        self.write()
        self.sound()

    def sound(self):
        """What can be heard now: clips on tracks that are on, not covered by a Session clip and not on Monitor In."""
        for track in self.tracks:
            clip = track.clip_at(self.position)
            if track.writing is not None or track.can_be_armed and track.arm and self.record_mode:
                if any(beat <= self.position < beat + length for beat, length, _ in self.live.played):
                    track.loud_at = self.live.now
            elif clip and not (clip.muted or track.mute or self.back_to_arranger
                               or track.current_monitoring_state == 0):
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
        self.write()
        self.changed("tracks")
        return track

    def create_midi_track(self, index):
        return self.add_track(False)

    def create_audio_track(self, index):
        return self.add_track(True)

    def delete_track(self, index):
        self.tracks[index].alive = False
        self.tracks = self.tracks[:index] + self.tracks[index + 1:]
        self.changed("tracks")

    def get_data(self, key, default):
        return self.data.get(key, default)

    def set_data(self, key, value):
        self.data[key] = value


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
                 warps=True, one_arm=False, resampling=("Resampling",)):
        self.delay = delay                        # Steps until Live has done what a script asked for
        self.record_starts = record_starts        # Live's setting "Start Playback with Record"
        self.count_in = count_in                  # Live's own count-in in bars: 0, 1, 2 or 4
        self.plays_while_counting = plays_while_counting
        self.stop_ends_record = stop_ends_record
        self.arms_new = arms_new                  # Live 12.4 arms a new track by itself
        self.copies = copies                      # "work", "raise", or "silent": nothing happens
        self.most_tracks, self.link, self.seek_moves_resume = most_tracks, link, seek_moves_resume
        self.warps = warps                        # Live warps what it records
        self.one_arm = one_arm                    # Arming a track disarms the others
        self.resampling = resampling              # What Live calls its own output, as an input
        self.recorded = "C:/Set/Samples/Recorded"
        self.missing = frozenset(missing)         # What this version of Live doesn't have, like "Song.start_time"
        self.now, self.steps, self.queue, self.timers = 1000.0, 0, [], []
        self.reads = self.writes = self.calls = self.touches = 0
        self.break_at, self.break_late, self.broke, self.notifying = 0, False, None, False
        self.played = []                          # What the player plays: (beat, length, pitch)
        self.heard, self.starts, self.misuse, self.errors, self.got = [], [], [], [], []
        self.song = Song(self)
        self.manager = Manager(self)
        self.module = SimpleNamespace(Base=SimpleNamespace(
            Timer=lambda callback, interval, repeat=False, start=False: Timer(self, callback, interval, repeat, start)))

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
        if not thing.alive:
            raise Deleted("Python argument types did not match the C++ signature.")
        if fails:
            self.broke = (kind, name)
        if fails and not self.break_late:
            raise RuntimeError("Live said no.")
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
