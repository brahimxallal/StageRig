"""Live's own sound of a take, for its video. Runs inside Live next to stagerig_take.py.

Live lets no script export sound, but an audio track can record what the Main output plays: its input "Resampling".
So a take that is filmed gets one more track. It goes away again once Third Hand has copied the file. Nothing here may
stop a take: if the sound can't be recorded, the take goes on without it and Third Hand is told why.
"""

import json
import os
import tempfile
import time


# Live names the files after the track, so this also tells which clips are ours. The second one is from version 2.0.
SOUNDS = "Third Hand sound", "StageRig sound"
SPAN = 2.0                # Seconds from which one reading of the time is kept.
READINGS = 160            # The most readings we keep. More would not fit into one packet.
WARPS = 60
NO_ROOM = "Live has no room for another track."
NO_INPUT = "Live can't record its own output."
NO_ARM = "Live arms only one track at a time."
NO_FILE = "Live recorded no sound."


def armed_tracks(song):
    return [t for t in song.tracks if getattr(t, "can_be_armed", False) and t.arm]


def arm_only(song, tracks):
    """Newer versions of Live arm a track they just made, and disarm the others."""
    for track in song.tracks:
        if getattr(track, "can_be_armed", False) and track.arm != (track in tracks):
            track.arm = not track.arm


def _resampling(track):
    """Its name is the same in every language of Live we know of. The category is newer, but surer."""
    for kind in track.available_input_routing_types:
        if str(getattr(kind, "category", "")).endswith("resampling") or kind.display_name == "Resampling":
            return kind


class Sound:
    def __init__(self, song):
        self._song = song        # Asks for the set that is open.
        self.track = None        # Our track, from the count-in until it is removed.
        self.number = 0          # The take it records.
        self.on = False
        self.files = set()       # The files that were on it before this take.
        self.over = False        # Nobody needs the track any more.
        self.reports = {}        # Take: what Third Hand needs to know about its sound, as text.
        self.notes = {}          # Take: the file with the notes that were played.
        self._forget_time()

    def handlers(self):
        return {"/stagerig/sound": self._ask}

    def _ask(self, song, args):
        """Without a number: can this bridge do it? With 1 after the number: Third Hand has the file."""
        number = args[0] if args else 0
        if len(args) > 1 and args[1] == 1:
            self._forget(number)
            if number == self.number and not self.on:
                self.over = True
            return None
        report = self.reports.get(number)
        # The time goes along, so that Third Hand can see whether its clock is ours.
        return (1, number, '{"now":%.6f,%s' % (time.perf_counter(), report[1:]) if report else "")

    # --- Before the take ---

    def prepare(self, number):
        """Get a track ready and arm it next to those of the player. Live has to stand still."""
        self.number, self.on, self.over = number, False, False
        self._forget_time()
        song, armed = self._song(), None
        try:
            armed = armed_tracks(song)
            self.track = next((t for t in song.tracks if t.has_audio_input and self._is_ours(t)), None)
            if self.track is None:
                yield from self._make(song, armed)
            track, kind = self.track, None
            end = time.perf_counter() + 1
            while kind is None and time.perf_counter() < end:
                kind = _resampling(track)  # A new track knows its inputs a moment later.
                if kind is None:
                    yield
            if kind is None:
                raise ValueError(NO_INPUT)
            track.input_routing_type = kind
            track.current_monitoring_state = 2  # Off, or it would hear itself.
            self.files = {str(c.file_path) for c in track.arrangement_clips if c.is_audio_clip}
            arm_only(song, armed + [track])
            yield
            now = armed_tracks(song)
            if track not in now or any(t not in now for t in armed):
                raise ValueError(NO_ARM)
            track.mute = False
            self.on = True
        except Exception as error:
            self._tell(why=str(error) if isinstance(error, ValueError) else NO_INPUT)
            self.off()
            self.over = True
            try:
                if armed is not None:
                    arm_only(song, armed)
            except Exception:
                pass

    def _is_ours(self, track):
        """A name alone proves nothing. A track with anything else on it belongs to the player."""
        return track.name in SOUNDS and not any(s.has_clip for s in track.clip_slots) and all(
            c.is_audio_clip and (str(c.file_path) in self.files or any(s in str(c.file_path) for s in SOUNDS))
            for c in track.arrangement_clips)

    def _make(self, song, armed):
        count = len(song.tracks)
        try:
            song.create_audio_track(-1)
        except Exception:
            raise ValueError(NO_ROOM)
        if len(song.tracks) != count + 1:
            raise ValueError(NO_ROOM)
        self.track = song.tracks[-1]
        self.track.name = SOUNDS[0]
        arm_only(song, armed)
        yield

    # --- During the take ---

    def _forget_time(self):
        self.times = []          # [beat, clock] of the quickest reading in every span
        self.span = SPAN
        self.last = self.best = None
        self.tempo = 0.0         # Of the whole take, or -1 if it changed.

    def note(self, song):
        """Remember when Live was where. What Live tells a script can only be late, so the least late counts."""
        if not self.on:
            return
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

    # --- After the take ---

    def off(self):
        """Whatever ended the take: nothing of ours records any more or can be heard."""
        try:
            if self.track is not None:
                if self.track.arm:
                    self.track.arm = False
                self.track.mute = True  # Else the take would be heard twice.
        except Exception:
            self.track = None  # The player deleted it, or opened another set.

    def busy(self):
        try:
            return self.on and any(c.is_recording for c in self.track.arrangement_clips)
        except Exception:
            return False

    def finish(self, clips=()):
        """Say where the file is, and which place in it belongs to which place in the song. clips: what was played."""
        if not self.on:
            return
        self.on = False
        try:
            new = [c for c in self.track.arrangement_clips
                   if c.is_audio_clip and c.file_path and str(c.file_path) not in self.files]
            if not new:
                raise ValueError(NO_FILE)
            clip = max(new, key=lambda c: c.end_time - c.start_time)
            self.files.add(str(clip.file_path))
            warped = bool(clip.warping)
            warps = [[round(m.beat_time, 6), round(m.sample_time, 6)] for m in clip.warp_markers] if warped else []
            self._tell(file=str(clip.file_path), rate=float(clip.sample_rate), length=int(clip.sample_length),
                       start=round(clip.start_time, 6), end=round(clip.end_time, 6),
                       marker=round(clip.start_marker, 6), warped=warped, warps=warps[:WARPS],
                       cut=len(warps) > WARPS, tempo=round(self.tempo, 6), times=self.times,
                       notes=self._write_notes(clips),
                       bar=self._song().signature_numerator * 4.0 / self._song().signature_denominator)
        except Exception as error:
            self._tell(why=str(error) if isinstance(error, ValueError) else NO_FILE)
            self.over = True

    def _write_notes(self, clips):
        """Put the played notes into a file, because they don't fit into a packet. The video moves with them."""
        try:
            rows = [[round(clip.start_time + n.start_time - clip.start_marker, 4), int(n.pitch), int(n.velocity),
                     round(n.duration, 4)]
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

    def _forget(self, number):
        self.reports.pop(number, None)
        path = self.notes.pop(number, None)
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

    def drop(self):
        """The take came to nothing."""
        if self.on:
            self.on = False
            self.over = True

    def _tell(self, **facts):
        self.reports[self.number] = json.dumps(facts, separators=(",", ":"))
        for old in list(self.reports)[:-4]:
            self._forget(old)

    def remove(self):
        """Take our track out of the set. Live stands still. Whatever the player put on it keeps it there."""
        self.over = False
        song, track, self.track = self._song(), self.track, None
        try:
            for index, other in enumerate(song.tracks):
                if other == track and self._is_ours(track):
                    armed = [t for t in armed_tracks(song) if t != track]
                    song.delete_track(index)
                    arm_only(song, armed)
                    return
        except Exception:
            pass  # It is off and muted, so it can stay.
