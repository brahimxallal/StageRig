"""Live's own sound of a take, for its video. Runs inside Live next to stagerig_take.py.

Live lets no script export sound, but an audio track can record what the Main output plays: its input "Resampling".
So a take that is filmed gets one more track. If it can be done, more tracks record each instrument, the song and the
effects on their own, so that the video can get a better mix than the one in the room. The tracks go away again once
Third Hand has copied the files. Nothing here may stop a take: if the sound can't be recorded, the take goes on without
it and Third Hand is told why.
"""

import json
import os
import tempfile
import time


# Live names the files after the track, so this also tells which clips are ours. The last one is from version 2.0.
MIX, PART = "Third Hand sound", "Third Hand part"
SOUNDS = MIX, PART, "StageRig sound"
TAP = "stagerig_tap"      # Saved with each of our tracks: what it records. So they are known again after a crash.
SPAN = 2.0                # Seconds from which one reading of the time is kept.
READINGS = 160            # The most readings we keep. More would not fit into one packet.
WARPS = 60
PARTS = 8                 # The most tracks for parts. Each one is another stereo file that Live writes meanwhile.
CLOCK = 16                # Readings that the set keeps of a filmed take
WAIT = 1.0                # Seconds that Live gets to offer what it only knows a moment after a change
RESAMPLING, MAIN, GROUP = 2, 3, 5  # Live's numbers for ways into and out of a track
NO_ROOM = "Live has no room for another track."
NO_INPUT = "Live can't record its own output."
NO_ARM = "Live arms only one track at a time."
NO_FILE = "Live recorded no sound."
NOT_WHOLE = "The take was stopped before its end."


def armed_tracks(song):
    return [t for t in song.tracks if getattr(t, "can_be_armed", False) and t.arm]


def arm_only(song, tracks):
    """Newer versions of Live arm a track they just made, and disarm the others."""
    for track in song.tracks:
        if getattr(track, "can_be_armed", False) and track.arm != (track in tracks):
            track.arm = not track.arm


def add_track(song, audio, name):
    """A new muted track at the end. What the player armed and selected stays that way."""
    count, armed, selected = len(song.tracks), armed_tracks(song), song.view.selected_track
    try:
        (song.create_audio_track if audio else song.create_midi_track)(-1)
        if len(song.tracks) == count + 1:
            track = song.tracks[-1]
            track.name, track.mute = name, True
            arm_only(song, armed)
            song.view.selected_track = selected
            return track
    except Exception:
        if len(song.tracks) == count + 1:
            song.delete_track(count)
        arm_only(song, armed)
    raise ValueError(NO_ROOM)


def delete_track(song, track):
    song.delete_track(next(index for index, other in enumerate(song.tracks) if other == track))


def beats(clip, tempo):
    """How long a clip in a slot is. Live counts one that isn't warped in seconds."""
    return clip.length * (tempo / 60 if clip.is_audio_clip and not clip.warping else 1)


def _soon(find):
    """What Live has only a moment after a change. None if it never comes."""
    end = time.perf_counter() + WAIT
    while True:
        found = find()
        if found is not None or time.perf_counter() >= end:
            return found
        yield


# --- What is heard in a take ---

def _silent(track):
    """The track or a group around it is off, or another one is on Solo."""
    while track is not None:
        if track.mute or getattr(track, "muted_via_solo", False):
            return True
        track = getattr(track, "group_track", None)
    return False


def _way(track):
    """The track and the groups that its sound goes through, and whether it reaches the Main at their end."""
    way = [track]
    while way[-1].output_routing_type.category == GROUP:
        way.append(way[-1].group_track)
    return way, way[-1].output_routing_type.category == MAIN


def _sends(track, place):
    """Whether a track feeds this return, now or, with a lane of its own, later in the song."""
    send = track.mixer_device.sends[place]
    return send.value > send.min or send.automation_state != 0


def sources(song, played, start, end=-1.0, session=False):
    """Every sound of a take once, as (kind, name, track). Together they are the whole mix.

    played: the tracks that the player plays. A track in a group is heard through the effects and the fader of the group,
    so there the outermost group counts. session: what plays in the Session goes on, and its track isn't in the Arrangement."""
    found, feeding = [], []

    def add(kind, track):
        same = next((row for row in found if row[2] == track), None)
        if same is None:
            found.append([kind, track.name, track])
        elif kind == "played":
            same[0] = kind

    for track in song.tracks:
        if track.is_foldable or track.name in SOUNDS or not track.has_audio_output or _silent(track):
            continue
        live = any(track == t for t in played) or track.can_be_armed and track.current_monitoring_state == 0
        slot = track.playing_slot_index if session else -1  # -1: it follows the Arrangement. -2: it was stopped.
        if live or slot >= 0 or slot == -1 and any(not c.muted and c.end_time > start and (end < 0 or c.start_time < end)
                                                   for c in track.arrangement_clips):
            way, heard = _way(track)
            feeding += way
            if heard:
                add("played" if live else "backing", way[-1])
    waiting = [row for row in enumerate(song.return_tracks) if not _silent(row[1])]
    while True:  # A return can feed another one.
        used = [row for row in waiting if any(_sends(track, row[0]) for track in feeding)]
        if not used:
            return [tuple(row) for row in found]
        waiting = [row for row in waiting if row not in used]
        for _, track in used:
            feeding.append(track)
            add("return", track)


def _factor(track):
    """What the fader of a track does to its sound. Only Live knows its decibels."""
    volume = track.mixer_device.volume
    level = float(volume.str_for_value(volume.value).split()[0].replace(",", "."))
    return round(10 ** (level / 20), 4)


class Tap:
    """One of our tracks and what it records: the whole mix, or one sound on its own."""

    def __init__(self, kind="mix", name="", source=None, track=None):
        self.kind, self.name, self.source, self.track = kind, name, source, track
        self.gain = 1.0          # The factor of the source's fader, if Live only gives the sound from before it.
        self.slot = None         # Where it records in the Session
        self.files = set()       # The files that were on the track before this take.

    def clips(self):
        return list(self.track.arrangement_clips) + [s.clip for s in (self.slot,) if s is not None and s.has_clip]

    def facts(self, start, tempo):
        """Where the file is, and which place in it belongs to which place in the song. start: where the take began"""
        new = [c for c in self.clips() if c.file_path and str(c.file_path) not in self.files]
        if not new:
            raise ValueError(NO_FILE)
        clip = max(new, key=lambda c: c.length)
        begin, end = clip.start_time, clip.end_time
        if self.slot is not None:  # There Live says when the clip was started, and not where it ends in the song.
            begin = begin if abs(begin - start) < 1 else start
            end = begin + beats(clip, tempo)
        self.files.add(str(clip.file_path))
        warped = bool(clip.warping)
        warps = [[round(m.beat_time, 6), round(m.sample_time, 6)] for m in clip.warp_markers] if warped else []
        return dict(file=str(clip.file_path), rate=float(clip.sample_rate), length=int(clip.sample_length),
                    start=round(begin, 6), end=round(end, 6), marker=round(clip.start_marker, 6),
                    warped=warped, warps=warps[:WARPS], cut=len(warps) > WARPS)


class Sound:
    def __init__(self, song):
        self._song = song        # Asks for the set that is open.
        self.taps = []           # Our tracks from the count-in until they are removed. The first one has the whole mix.
        self.number = 0          # The take they record.
        self.on = False
        self.alone = ""          # Why there is only the whole mix
        self.over = False        # Nobody needs the tracks any more.
        self.clock, self.whole = None, True
        self.start = None        # Where a take in the Session begins. Then the tracks record into slots.
        self.files = set()       # The files that were recorded for us
        self.reports = {}        # Take: what Third Hand needs to know about its sound, as text.
        self.parts = {}          # Take: the same for each of its parts
        self.notes = {}          # Take: the file with the notes that were played.
        self._forget_time()

    @property
    def track(self):
        return self.taps[0].track if self.taps else None

    def handlers(self):
        return {"/stagerig/sound": self._ask, "/stagerig/stems": self._ask_part}

    def _ask(self, song, args):
        """Without a number: can this bridge do it? With 1 after the number: Third Hand has the file."""
        number = args[0] if args else 0
        if len(args) > 1 and args[1] == 1:
            self.forget(number)
            if number == self.number and not self.on:
                self.over = True
            return None
        report = self.reports.get(number)
        # The time goes along, so that Third Hand can see whether its clock is ours.
        return (1, number, '{"now":%.6f,%s' % (time.perf_counter(), report[1:]) if report else "")

    def _ask_part(self, song, args):
        """One part of a sound: the number of the take and the place of the part. All of them don't fit into a packet."""
        parts = self.parts.get(args[0], ())
        return (1, args[0], args[1], parts[args[1]]) if 0 <= args[1] < len(parts) else None

    # --- Before the take ---

    def prepare(self, number, parts=tuple, clock=None, start=None):
        """Get our tracks ready and arm them next to those of the player. Live has to stand still.

        parts: asks sources() what there is. The whole mix comes first and needs none of it.
        clock: a take is played once more for its video. This tells when the camera heard it, and only a whole one counts.
        start: the beat where a take in the Session begins"""
        self.number, self.on, self.over, self.alone = number, False, False, ""
        self.taps, self.clock, self.whole, self.start = [], clock, clock is None, start
        self._forget_time()
        song, armed = self._song(), None
        try:
            armed = armed_tracks(song)
            yield from self._equip(song, [Tap()], armed)
            self.on = True
        except Exception as error:
            self._tell(why=str(error) if isinstance(error, ValueError) else NO_INPUT)
            self.off()
            self.over = True
        else:
            try:
                parts = [Tap(*part) for part in parts()]
                if len(parts) > PARTS:
                    raise ValueError("%d tracks sound at once." % len(parts))
                yield from self._equip(song, parts, armed)
                return
            except Exception as error:  # A mix that lacks an instrument is worse than none.
                self.alone = str(error) if isinstance(error, ValueError) else NO_INPUT
            left, self.taps = self.taps[1:], self.taps[:1]
            for tap in left:
                self._delete(tap.track)
                yield
        try:
            if armed is not None:
                arm_only(song, armed + [self.track] if self.on else armed)
        except Exception:
            pass  # If a track of the player isn't armed any more, the check right before the recording says it.

    def _equip(self, song, taps, armed):
        """Give each one a track of ours that listens to its source, and arm them. Nobody hears them."""
        name = PART if self.taps else MIX
        free = [t for t in song.tracks if self._is_ours(t) and (t.name == PART) == (name == PART)]
        for tap in taps:
            tap.track = free.pop(0) if free else add_track(song, True, name)
            self.taps.append(tap)
            self._mark(tap)
            yield
        # In three rounds, because Live needs a moment after each and does it for all of them at once.
        for tap in taps:
            kind = yield from _soon(lambda: self._input(tap))
            if kind is None:
                raise ValueError(NO_INPUT)
            tap.track.input_routing_type = kind
        for tap in taps:
            if tap.source is not None:
                place = yield from _soon(lambda: self._place(tap))
                if place is None:
                    raise ValueError(NO_INPUT)
                tap.track.input_routing_channel = place
                tap.gain = 1.0 if place.display_name == "Post Mixer" else _factor(tap.source)
        for tap in taps:
            tap.track.current_monitoring_state = 2  # Off, or it would hear itself.
            tap.files = {str(c.file_path) for c in tap.track.arrangement_clips}
            if self.start is not None:
                tap.slot = next(slot for slot in tap.track.clip_slots if not slot.has_clip)
            tap.track.mute = False
            self._mark(tap)
        armed = armed + [tap.track for tap in self.taps]
        arm_only(song, armed)
        yield
        now = armed_tracks(song)
        if any(t not in now for t in armed):
            raise ValueError(NO_ARM)

    @staticmethod
    def _input(tap):
        """Names can be double and change with the language, so the number of the way or the source itself counts."""
        for kind in tap.track.available_input_routing_types:
            if tap.source is None:
                if getattr(kind, "category", None) == RESAMPLING or kind.display_name == "Resampling":
                    return kind
            elif kind.attached_object is not None and kind.attached_object == tap.source:
                return kind

    @staticmethod
    def _place(tap):
        """Behind the fader if Live offers that, so that nothing is left to reckon, else behind the effects."""
        if tap.track.input_routing_type.attached_object == tap.source:  # Live has switched over.
            for name in ("Post Mixer", "Post FX"):  # These are the same in every language.
                for place in tap.track.available_input_routing_channels:
                    if place.display_name == name:
                        return place

    def _mark(self, tap):
        slot = -1 if tap.slot is None else list(tap.track.clip_slots).index(tap.slot)
        tap.track.set_data(TAP, json.dumps([self.number, tap.kind, tap.name, tap.gain, sorted(tap.files), slot]))

    @staticmethod
    def _read_mark(track):
        """The number of the take for which this track was made, and what it records. None without a mark."""
        try:
            number, kind, name, gain, files, slot = json.loads(track.get_data(TAP, ""))
            tap = Tap(str(kind), str(name), None if kind == "mix" else track.input_routing_type.attached_object, track)
            tap.gain, tap.files, tap.slot = float(gain), set(files), track.clip_slots[slot] if slot >= 0 else None
            return number, tap
        except Exception:
            return None

    def _is_ours(self, track):
        """A name alone proves nothing. A track with anything else on it belongs to the player."""
        if track.name not in SOUNDS or not track.has_audio_input:
            return False
        clips = list(track.arrangement_clips) + [slot.clip for slot in track.clip_slots if slot.has_clip]
        return all(str(c.file_path) in self.files or self._named(c) for c in clips)

    @staticmethod
    def _named(clip):
        file = str(clip.file_path).replace("\\", "/").rpartition("/")[2]
        return any(name in file for name in SOUNDS)

    def slots(self):
        return [tap.slot for tap in self.taps if tap.slot is not None] if self.on else []

    # --- During the take ---

    def _forget_time(self):
        self.times = []          # [beat, clock] of the quickest reading in every span
        self.span = SPAN
        self.last = self.best = None
        self.tempo = 0.0         # Of the whole take, or -1 if it changed.

    def note(self, song):
        """Remember when Live was where. What Live tells a script can only be late, so the least late counts."""
        beat, now, tempo = song.current_song_time, time.perf_counter(), song.tempo
        if not self.tempo:
            self.tempo = tempo
        elif abs(tempo - self.tempo) > .001:
            self.tempo = -1.0
        if self.last is None or beat <= self.last:
            self.last = beat  # Not moving, or the player went back.
            return
        self.last = beat
        late = now - beat * 60 / tempo
        if self.best is None or self.best[2] != tempo or now - self.best[0] >= self.span:
            self.best = [now, late, tempo]
            self.times.append([round(beat, 5), round(now, 5)])
            if len(self.times) > READINGS:
                del self.times[1::2]
                self.span *= 2
        elif late < self.best[1]:
            self.best[1] = late
            self.times[-1] = [round(beat, 5), round(now, 5)]

    def readings(self):
        """Some of them for the set, in case the video of this take gets a new sound later. The clock starts with the PC,
        so the first number says how far it is from the time of day."""
        few = self.times[::len(self.times) // CLOCK + 1]
        return [round(time.time() - time.perf_counter(), 3)] + few

    def _times(self):
        if self.clock is None:
            return self.times
        later = self.clock[0] - (time.time() - time.perf_counter())
        if abs(later) < 5:  # The PC still runs. Only its time of day was set.
            later = 0
        return [[beat, round(at + later, 5)] for beat, at in self.clock[1:]]

    def adopt(self, number=0, start=None):
        """Live restarted the script. Our tracks for the take that still runs go on. The others may record, too, so off() has
        to find them, and then they go. start: the beat where a take in the Session began"""
        found = [(track, self._read_mark(track)) for track in self._song().tracks if self._is_ours(track)]
        taps = sorted((mark[1] for _, mark in found if mark and mark[0] == number), key=lambda tap: tap.kind != "mix")
        if taps and taps[0].kind == "mix":
            self.taps, self.number, self.on, self.start = taps, number, True, start
        else:
            self.taps = [Tap(track=track) for track, mark in found if mark or track.arm]  # Older versions made no mark.
            self.over = bool(self.taps)

    # --- After the take ---

    def off(self):
        """Whatever ended the take: nothing of ours records any more or can be heard."""
        for tap in self.taps:
            for name, value in (("arm", False), ("mute", True)):  # On, the take would be heard twice.
                try:
                    setattr(tap.track, name, value)
                except Exception:
                    pass  # The player deleted it, or opened another set.

    def busy(self):
        try:
            return any(c.is_recording for tap in self.taps for c in tap.clips())
        except Exception:
            return False

    def refuse(self, number, why):
        self.number, self.taps, self.on = number, [], False
        self._tell(why=why)

    def finish(self, clips=(), heard=tuple):
        """Say where the files are. True if there are some. clips: what was played. heard: asks sources() what there is now."""
        if not self.on:
            return False
        self.on = False
        try:
            if not self.whole:
                raise ValueError(NOT_WHOLE)
            facts, parts = self.taps[0].facts(self.start, self._song().tempo), self._read_parts(heard)
            self.parts[self.number] = [json.dumps(part, separators=(",", ":")) for part in parts]
            self.files.update(file for tap in self.taps for file in tap.files)
            self._tell(tempo=round(self.tempo, 6), times=self._times(), notes=self._write_notes(clips),
                       bar=self._song().signature_numerator * 4.0 / self._song().signature_denominator,
                       **dict(facts, **{"parts": len(parts)} if parts else {"alone": self.alone}))
            return True
        except Exception as error:
            self._tell(why=str(error) if isinstance(error, ValueError) else NO_FILE)
            self.over = True
            return False

    def _read_parts(self, heard):
        """The parts, or none of them if they aren't everything that was heard."""
        try:
            taps = self.taps[1:]
            for _, name, track in heard() if taps else ():
                if not any(track == tap.source for tap in taps):
                    raise ValueError("%s came in during the take." % name)
            tempo = self._song().tempo
            return [dict(tap.facts(self.start, tempo), kind=tap.kind, name=tap.name[:60], gain=tap.gain) for tap in taps]
        except Exception as error:
            self.alone = str(error) if isinstance(error, ValueError) else NO_FILE
            return []

    def _write_notes(self, clips):
        """Put the played notes into a file, because they don't fit into a packet. The video moves with them."""
        try:
            rows = [[round((clip.start_time if self.start is None else self.start) + n.start_time - clip.start_marker, 4),
                     int(n.pitch), int(n.velocity), round(n.duration, 4)]
                    for clip in clips if not clip.is_audio_clip and not clip.muted
                    for n in clip.get_notes_extended(0, 128, -8192.0, 16384.0) if not n.mute]
            if not rows:
                return ""
            handle, path = tempfile.mkstemp(".json", "stagerig-notes-")
            with os.fdopen(handle, "w") as out:
                json.dump(sorted(rows)[:20000], out)
            self.notes[self.number] = path
            return path
        except Exception:
            return ""  # Then the sound alone has to do.

    def forget(self, number):
        self.reports.pop(number, None)
        self.parts.pop(number, None)
        path = self.notes.pop(number, None)
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

    def drop(self):
        """The take came to nothing."""
        if self.number not in self.reports:
            self.on, self.over = False, True

    def _tell(self, **facts):
        self.reports[self.number] = json.dumps(facts, separators=(",", ":"))
        for old in list(self.reports)[:-4]:
            self.forget(old)

    def remove(self):
        """Take one of our tracks out of the set. True after the last one. Live stands still, and it draws its whole
        window after each. Whatever the player put on one keeps it there."""
        self.taps, ours = [], [t for t in self._song().tracks if self._is_ours(t)]
        self.over = bool(ours) and self._delete(ours[0]) and len(ours) > 1
        return not self.over

    def _delete(self, track):
        try:
            if self._is_ours(track):
                delete_track(self._song(), track)
                return True
        except Exception:
            pass  # It is off and muted, so it can stay.
        return False
