"""One take in Live: count in, record, stop by itself, play back, then Keep or Redo.

Runs inside Live next to stagerig_bridge.py, so a take goes on when the phone or the PC app is gone. Live applies most
changes a moment after the call. So everything is a chain of jobs, generators that go on by one yield every 10 ms.
"""

import json
import logging
import math
import os
import time
import zlib

try:
    from .stagerig_songs import clip_mark, is_steps, music_folder, show_takes
    from .stagerig_sound import SOUNDS, Sound, arm_only, armed_tracks, beats, sources
    from .stagerig_takes import (KEPT, Book, Kept, Sample, Watch, close as _close, contains, delete_clip, slot_clips,
                                 slot_of, span)
except ImportError:
    from stagerig_songs import clip_mark, is_steps, music_folder, show_takes
    from stagerig_sound import SOUNDS, Sound, arm_only, armed_tracks, beats, sources
    from stagerig_takes import (KEPT, Book, Kept, Sample, Watch, close as _close, contains, delete_clip, slot_clips,
                                slot_of, span)


# Tracks we make ourselves, and their names in sets of version 2.0 and older.
SYNC = "Third Hand sync"
OURS = (SYNC, "StageRig sync", *KEPT, *SOUNDS)
SONG_TAKES = "stagerig_song_takes"
HELD = "stagerig_held"   # What the next script has to know if Live restarts ours in mid-take, in the data of the set
TAKE, UNHEARD, SONG = 1, 2, 4                     # Flags of a clip
PART = 7800      # The most text in one packet
NEAR = 0.01      # Beats that count as the same place
LEAD = 0.05      # Seconds we stop ahead of a limit, because Live answers late
START = 0.3      # Seconds in which Live has started if it does what we asked for
LOUD = 0.01      # A meter below this is silence.
WENT_WRONG = "Live couldn't finish that. Check the take in Live."
NO_START = "Live didn't start recording."
NO_SCENE = "Live has no room for another scene. Delete one you don't need, then try again."
LOST = "Only the last takes can come back. This one is still in Live, in the take lanes of the track %s."

log = logging.getLogger("abletonosc")


def add_audio(song, path, beat, name, tempo=None):
    """Put a file on a new track of its own, so that every clip in the set stays as it is."""
    if song.is_playing or song.record_mode or song.session_record:
        raise ValueError("Stop playback and recording before adding audio.")
    if not any(hasattr(t, "create_audio_clip") for t in song.tracks):
        raise ValueError("Drag the Studio WAV into Arrangement in this version of Live.")
    before, old_tempo, armed = tuple(song.tracks), song.tempo, armed_tracks(song)
    song.create_audio_track(-1)
    if len(song.tracks) != len(before) + 1 or song.tracks[-1] in before:
        raise ValueError("Live could not append an audio track. Check the track limit.")
    track = song.tracks[-1]
    try:
        track.name = name
        if tempo is None:
            track.mute = True
        else:
            song.tempo = tempo
        track.create_audio_clip(str(path), beat)
        arm_only(song, armed)
    except Exception:
        if tempo is not None:
            song.tempo = old_tempo
        if song.tracks[-1] == track and not track.arrangement_clips:
            song.delete_track(len(song.tracks) - 1)
        raise


def _source(clip):
    text = clip.file_path if clip.is_audio_clip else clip.name
    return zlib.crc32(str(text).encode("utf-8", "replace")) & 0x7fffffff if text else 0


def _notes(clip):
    return len(clip.get_notes_extended(0, 128, -8192.0, 16384.0))


def _counting(song):
    return bool(getattr(song, "is_counting_in", False))


def _there(things):
    """Those that the player hasn't deleted in Live meanwhile."""
    return [thing for thing in things if thing != None]  # noqa: E711 This is how Live marks a deleted object.


def _brace(start, length, now):
    """How the loop gets to a place. Live checks after each single write that it doesn't end behind the song."""
    steps = [("loop_start", start), ("loop_length", length)]
    return steps[::-1] if length < now else steps


class Tape:
    """What one take is about."""
    view = "arrangement"     # Where it is recorded
    rolling = ()             # In the Session: the slots whose recording is this take

    def __init__(self, number, start, end=-1.0, limit=-1.0, quiet=2.0):
        self.id, self.start, self.end, self.limit, self.quiet = number, start, end, limit, quiet
        self.planned = end   # The end can lapse during the recording. Redo uses it again.
        self.stop = start    # Where the recording ended.
        self.tracks = []     # Where it was recorded.
        self.before = []     # (track, its clips) from before the recording.
        self.song = ""       # The file of the prepared song it was played to.
        self.filmed = False
        self.clock = None    # When Live was where, for a filmed take. See Sound.readings().
        self.mix = ""        # What it sounded like. See Watch.sound().
        self.first = None    # The take that this one redoes.
        self.over = []       # The takes that this one replaces, and what is heard of them: (id, samples)
        self.lost = False    # An empty recording can't bring back all that was there, because Live has no copy of it.
        self.saved = []      # Copies of what lies in the way: (track, copy, whether it was muted)
        self.made = []       # Those of them that this take had to make: (track, copy)
        self.off = []        # The same as (track, clip) on tracks that aren't recorded now. These are muted meanwhile.
        self.began = None    # Where Live really started, if that was somewhere else.
        self.slots = []      # In the Session: each track with the slot that it records into

    def look(self, tracks):
        """What lies there before the recording."""
        self.before = [(t, tuple(t.arrangement_clips)) for t in tracks]

    def forget_deleted(self):
        """The player may have deleted a track or a scene in Live meanwhile. The take goes on without it."""
        self.tracks, saved = _there(self.tracks), len(self.saved)
        for name in ("before", "slots", "saved", "made", "off"):
            setattr(self, name, [row for row in getattr(self, name) if len(_there(row[:2])) == 2])
        self.lost = self.lost or len(self.saved) < saved
        self.over = [(number, [sample for sample in samples if _there([sample.track])]) for number, samples in self.over]

    def record(self, song, ours):
        """Ask Live to record. ours: the slots for the sound of a take in the Session"""
        song.record_mode = True

    def play(self, song):
        """Start its clips. False in the Arrangement, where they only need Live itself."""
        return False

    def runs(self, song):
        return song.is_playing and song.record_mode

    def writes(self):
        """Whether Live still finishes one of the clips."""
        return any(c.is_recording for track, _ in self.before for c in track.arrangement_clips)

    def near(self, song):
        """Tells which clips begin within a bar of this take."""
        bar = song.signature_numerator * 4.0 / song.signature_denominator
        start = self.start if self.began is None else self.began
        return lambda clip: abs(clip.start_time - start) <= bar

    def new_clips(self, song):
        """The clips of this take. What is left of an older clip behind it is new too, but not ours."""
        near, found = self.near(song), []
        for track, old in self.before:
            new = [c for c in track.arrangement_clips if near(c) and not any(c == o for o in old) and not is_steps(c)]
            ends = [c.end_time for c in new]
            found += [(track, c) for c in new if not any(_close(c.start_time, end) for end in ends)]
        return found

    def last_beat(self, clips, tempo):
        return max(c.end_time for c in clips)


class SlotTape(Tape):
    """A take in the Session. Each armed track records into a slot, while the others play the Arrangement along."""
    view = "session"

    def look(self, tracks):
        self.before = [(track, [slot.clip] if slot.has_clip else []) for track, slot in self.slots]

    def record(self, song, ours):
        # A take that is only played for its video has all its clips. Then ours are the only ones that record.
        self.rolling = [slot for _, slot in self.slots if not slot.has_clip] or ours
        self._fire(song, [slot for _, slot in self.slots] + ours)

    def play(self, song):
        slots = [slot for _, slot in self.slots if slot.has_clip]  # An empty one would record.
        self._fire(song, slots)
        return bool(slots)

    @staticmethod
    def _fire(song, slots):
        """All in one go, so that they start together, and at once instead of on the next bar."""
        now = type(song.clip_trigger_quantization)(0)
        for slot in slots:
            slot.fire(launch_quantization=now)

    @staticmethod
    def _recording(slots):
        return any(slot.has_clip and slot.clip.is_recording for slot in _there(slots))

    def runs(self, song):
        return song.is_playing and self._recording(self.rolling)

    def writes(self):
        return self._recording([slot for _, slot in self.slots])

    def new_clips(self, song):
        old = [clip for _, clips in self.before for clip in clips]
        return [(track, slot.clip) for track, slot in self.slots
                if self.before and slot.has_clip and not any(slot.clip == clip for clip in old)]

    def last_beat(self, clips, tempo):
        return self.start + max(beats(c, tempo) for c in clips)


class Take:
    def __init__(self, manager, say):
        self.manager, self.say = manager, say
        self.state, self.message = "idle", ""
        self.tape = Tape(0, 0.0)
        self.rehearsal = None
        self.sound = Sound(self._song)
        self.book = Book(self._song)
        self.kept = Kept(self._song, self.book)
        self.loose = None        # Copies that may be for nothing: (track, copy). None: the kept tracks are in order.
        self.late = None         # An empty recording that ended while the song goes on. See _undo_late().
        self.watch = Watch(self._touched)
        self.watched = None      # The song whose filmed takes are watched
        self.look = None         # When to compare them with their videos.
        self.chore = None        # What can wait until nobody needs Live: a generator
        self.listed = None       # The takes as Third Hand knows them
        self.song_file = lambda: ""
        self.owns = lambda track: False
        self.hush = lambda: None  # Ends every note that still sounds. The bridge knows how.
        self.stepped = lambda: None  # Tells the bridge of a step in Live's Undo that comes from us without a tap.
        self.first = None        # The take that a Redo is about to replace.
        self.jobs = []           # The first one runs, the others wait.
        self.firm = False        # The first one is putting clips back. It comes to its end, whatever is tapped.
        self.ending = False      # A tap already ended this state.
        self.told = True         # False while a new take is being prepared, because its count-in isn't known yet.
        self.begins = 0.0        # When recording begins.
        self.hinted = None       # Live's count-in when we last said that it is too short: (bars, whether Link is on)
        self.moved = False       # We changed the transport, so we have to tidy it.
        self.asked = 0.0         # When we asked Live to start
        self.away = []           # Tracks that play or record in the Session because of us. They have to come back.
        self.home = None         # Where the playhead stood before Record was tapped.
        self.rest = None         # Where we left the playhead for the review, once Live shows it.
        self.held = []           # Settings to put back: (thing, name, their value, our value)
        self.auto = False        # Auto Write: what the phones move goes into Live's automation.
        self.armed = None        # The armed tracks, while only ours may record
        self.running = None      # The take that is recorded, as the next script would need it
        self.guides = []         # Beats where a sync guide goes as soon as Live stands still
        self.faults = 0
        self.key = 0             # Readings of the clips so far
        self.rows = None         # What Third Hand knows about the clips
        self.reading = None
        self.due = None          # When to read the clips again.
        self.ears = []
        self._recover()

    def handlers(self):
        return {"/stagerig/stat_take": self._stat, "/stagerig/take": self._take, "/stagerig/locate": self._locate,
                "/stagerig/play": self._play, "/stagerig/clips": self._clips, "/stagerig/takes": self._takes_asked,
                **self.sound.handlers()}

    def step(self):
        try:
            if self.rehearsal:
                self._check_range()
            self._go_on()
        except Exception as error:
            self._release_range()
            self._fail(error)
        try:
            self._read_clips()
        except Exception:
            self.reading = None  # Another set was opened, or a clip vanished while we looked.
            self.due = time.perf_counter() + 1

    def close(self):
        """Live drops the script. Change nothing in Live."""
        self._release_range()
        self.jobs = []
        self.reading = self.due = None
        self._deafen()
        self.watch.deaf()

    def panic(self):
        """Everything off at once. What was recorded stays in Live."""
        if self.ending:
            self._then(self._let_go())  # It is on its way out already.
        elif self.state == "countIn":
            self._start(self._cancel(), self._let_go())
        elif self.state == "recording":
            self._start(self._finish(False), self._let_go())
        elif self.jobs or self.state != "idle":
            self._start(self._halt(), self._let_go())

    # --- Taps ---

    def _take(self, song, args):
        number, action = args[0], args[1]
        if action in ("record", "redo"):
            if self.state in ("countIn", "recording"):
                raise ValueError("Third Hand is already recording.")
            if action == "redo" and self.state == "idle":
                raise ValueError("There is no take to redo.")
            if not self.jobs:  # Else we have to stop Live or to arm the player's tracks first, and _record() looks again.
                self._check(song)
            if action == "record":
                start, end, limit, quiet = [float(v) for v in args[2:6]]
                kind, first = SlotTape if self._in_session(song) else Tape, None
                tape = kind(number, song.current_song_time if start < 0 else start, end, limit, quiet)
                bars, more = args[6], args[7:]
            else:
                first = self.tape
                tape = type(first)(number, first.start, first.planned, first.limit, first.quiet)
                bars, more = args[2], args[3:]
            tape.song = self._file()
            tape.filmed = bool(more and more[0])  # Then its video needs Live's sound.
            if len(more) > 1:  # An app from before Auto Write says nothing about it.
                self.auto = more[1] == 1
            self._release_range()
            self.faults = 0  # An earlier idle read error must never bypass this take's cleanup.
            self._end_playback(self._undo_late(), self._record(tape, int(bars)))
            self.tape, self.first, self.home = tape, first, None
            self.state, self.message, self.told, self.ending = "countIn", "", False, False
        elif action == "stop":
            if self.state == "countIn":
                self._start(self._cancel())
            elif self.state == "recording" and not self.ending:
                self._start(self._finish(self.tape.id != 0))
            elif self.state == "playing" and not self.ending:
                self._start(self._halt(), self._review())
        elif action == "auto":
            self._write_automation(args[2] == 1)
        elif action == "keep":
            if self.state in ("playing", "review"):
                # If the player chose another place in Live, that one counts.
                stayed = self.rest is None or _close(song.current_song_time, self.rest)
                place = self.tape.stop if args[3] else self.tape.start
                self._end_playback(self._place(place) if stayed else self._halt())
                if args[2]:
                    self.guides.append(self.tape.start)
                self._show("idle")
        elif action == "replay":
            if self.state == "review" and not self.jobs:
                if song.is_playing:
                    raise ValueError("Stop playback first.")
                self._then(self._play_back())
        elif action in ("open", "recapture", "delete", "undelete", "rename"):
            if self.state in ("countIn", "recording") or self.ending or self.jobs and self.state != "playing":
                raise ValueError("Finish the take first.")
            if self.late and action in ("delete", "undelete"):
                raise ValueError("Stop playback first.")  # The take may still lie under an empty clip.
            self._follow_edits()
            takes = self.book.read()
            take = self.book.find(args[2], takes)
            if action in ("open", "recapture"):
                self._check_open(song, take)
                if action == "recapture":
                    if not isinstance(take.get("film"), list):
                        raise ValueError("This take has no place for a new sound. Record it once more.")
                    self.sound.forget(take["id"])  # From now on Third Hand asks for the new one.
                if self.message:
                    self._show(self.state)  # Else the same trouble again looks like the old news.
                self._end_playback(self._undo_late(), self._open(take, action == "recapture"))
            elif action == "rename":
                take["name"] = " ".join(str(args[3]).split())[:60] or take["name"]
                self.book.write(takes)
            else:
                self._delete_take(song, take, takes, action == "delete")
            self._tell_takes()
        else:
            raise ValueError("Update Third Hand on this PC.")
        return (1, number)

    def _locate(self, song, args):
        number, beat = args[0], float(args[1])
        if self.state in ("countIn", "recording"):
            raise ValueError("Stop the recording first.")
        if self.moved or not song.is_playing:
            self._end_playback(self._place(beat))
            self._move_on()
        else:
            song.current_song_time = beat
        return (1, number)

    def _play(self, song, args):
        number, beat = args[0], float(args[1])
        if self.state in ("idle", "review") and (self.moved or not song.is_playing):
            if len(args) > 2:
                end, repeat, file = float(args[2]), bool(args[3]), args[4]
                if not (0 <= beat < end and math.isfinite(end)) or file != self.song_file():
                    raise ValueError("The song changed. Choose the part again.")
                if repeat and not all(hasattr(song, k) for k in ("loop", "loop_start", "loop_length")):
                    raise ValueError("Live cannot loop this part. Use Play once.")
                self._then(self._rehearse(song, beat, end, repeat, file))
            else:
                self._then(self._begin(beat))
            self._move_on()
        return (1, number)

    def _rehearse(self, song, start, end, repeat, file):
        if song.is_playing or file != self.song_file():
            raise ValueError("Stop playback and choose the part again.")
        old = (song.loop, getattr(song, "loop_start", 0), getattr(song, "loop_length", 0))
        self.rehearsal = [song, file, end, old, {}, False]
        changes = [("loop", False)]
        if repeat:
            changes += _brace(start, end - start, old[2]) + [("loop", True)]
        for name, value in changes:
            self.rehearsal[4][name] = value
            setattr(song, name, value)
            if not (yield from self._until(.5, lambda: _close(getattr(song, name), value))):
                raise ValueError("Live refused the loop. Check the Arrangement.")
        yield from self._begin(start)
        self.rehearsal[5] = True

    def _check_range(self):
        song, file, end, old, applied, started = self.rehearsal
        if not started:
            return
        if not song.is_playing or song.record_mode or file != self.song_file():
            self._release_range()
        elif any(not _close(getattr(song, k), v) for k, v in applied.items()):
            self.rehearsal = None  # The player changed the loop manually.
        elif not applied["loop"] and song.current_song_time >= end:
            song.stop_playing()
            self._release_range()

    def _release_range(self):
        if not self.rehearsal:
            return
        song, file, _, old, applied, _ = self.rehearsal
        self.rehearsal = None
        if song != self._song() or file != self.song_file():
            return
        if any(not _close(getattr(song, k), v) for k, v in applied.items()):
            return
        if "loop_start" in applied:
            song.loop = False
            for name, value in _brace(*old[1:], applied["loop_length"]):
                setattr(song, name, value)
        song.loop = old[0]

    def leave(self):
        """The player went on to another song: a take that waits for Keep or Redo is kept."""
        if self.state == "review":
            self._move_on()

    def takes(self):
        """The takes that belong to a prepared song: {"track", "start", "end", "mark", "song"}, saved with the set."""
        try:
            notes = json.loads(self._song().get_data(SONG_TAKES, "[]"))
            return [note for note in notes if isinstance(note, dict)] if isinstance(notes, list) else []
        except Exception:
            return []

    def save_takes(self, notes):
        self._song().set_data(SONG_TAKES, json.dumps(notes[-1000:]))
        self._changed()

    def show(self, file):
        """Only the takes of this song are heard. Those of the other songs are muted."""
        self._follow_edits()
        notes = self.takes()
        if show_takes(self._song(), notes, file):
            self.save_takes(notes)

    def _move_on(self):
        """Who goes on somewhere else keeps the take."""
        if self.state != "idle":
            self._show("idle")

    def _stat(self, song, args):
        if self.told:
            return self._report()

    def _report(self):
        wait = max(0.0, self.begins - time.perf_counter()) if self.state == "countIn" else 0.0
        return (1, self.tape.id, self.state, float(self.tape.start), float(self.tape.end), wait, self.message, self.tape.view)

    def busy(self):
        """A take is recorded, or the set is being changed for one. Nobody else may change its tracks or settings now."""
        return self.ending or self.sound.on or self.armed is not None or bool(self.jobs) and self.state != "playing"

    def can(self):
        """What the app may offer here: the parts of a sound, and takes in the Session, whose start Live tells since 11.2."""
        return ["stems"] + ["session"] * hasattr(self._song(), "start_time")

    def _show(self, state, message=""):
        self.state, self.message = state, message
        self.ending, self.told = False, True
        if self.running and state not in ("countIn", "recording"):
            self.running = None
            try:
                self._leave_note()
            except Exception as error:
                log.warning("Third Hand couldn't take back its note of a take: %s", error)
        self.say("/stagerig/stat_take", *self._report())

    @staticmethod
    def _in_session(song):
        """Whether the player looks at the Session in Live. A take goes where he looks. Before Live 11.2 a script can't say
        where a slot has to start, so there it always goes into the Arrangement."""
        try:
            import Live
            view = Live.Application.get_application().view
            return hasattr(song, "start_time") and view.focused_document_view == "Session"
        except Exception:
            return False  # Live doesn't say it, so it goes where takes always went.

    def _file(self):
        """The prepared song that plays. A take in the Session takes tracks out of the Arrangement, and until Third Hand has
        looked again, that is as if the song weren't heard any more."""
        file = self.song_file()
        return file or (self.tape.song if self.tape.slots and self.state != "idle" else "")

    # --- The chain of jobs ---

    def _start(self, *jobs):
        self.jobs, self.ending = self.jobs[:self.firm] + list(jobs), True

    def _then(self, *jobs):
        self.jobs += jobs

    def _end_playback(self, *jobs):
        if self.state == "playing" and not self.ending:
            self._start(self._halt(), *jobs)
        else:
            self._then(*jobs)

    def _go_on(self):
        if self.jobs:
            self._look_away()
        while self.jobs:
            job = self.jobs[0]
            try:
                next(job)
                return
            except StopIteration:
                if self.jobs and self.jobs[0] is job:
                    del self.jobs[0]
                self._song().end_undo_step()  # What comes next is a step of its own in Live's Undo.
        song = self._song()
        if song.record_mode and song.is_playing and not _counting(song):
            self._then(self._follow_live())  # Someone pressed Record in Live.
        elif not song.is_playing and not song.record_mode:
            if self.late:
                self._then(self._undo_late())
            elif self.guides:
                self._then(self._add_guide(self.guides.pop(0)))
            else:
                self._tidy_up(song)
        self.faults = 0

    def _tidy_up(self, song):
        """One step of what can wait: our own tracks and copies that aren't needed any more go away, and filmed takes are
        compared with their videos. Live stands still, and a tap doesn't have to wait for it."""
        if self.sound.on:
            self.sound.finish()  # The take was played for its video, and something else came in between.
        elif self.sound.over:
            if self.sound.remove():
                self._end_step()
        elif self.loose is not None:
            self._do_a_step(lambda: self.kept.tidy(self.loose))
            if self.chore is None:
                self.loose = None
                self._end_step()
        elif self.watched != self._file():
            self.watch.deaf()
            self.watched, self.chore = self._file(), None
            self._touched()  # A song that was just loaded switches its takes on in a moment.
        elif self.chore is not None or self.look is not None and time.perf_counter() >= self.look:
            self._do_a_step(self._compare)

    def _do_a_step(self, chore):
        try:
            self.chore = self.chore or chore()
            next(self.chore)
            return
        except StopIteration:
            self._tell_takes()
        except Exception as error:
            log.warning("Third Hand couldn't look after its takes: %s", error)
        self.chore = None

    # --- Whether filmed takes still sound like their videos ---

    def _touched(self):
        """Live says that something of a filmed take was changed. The look can wait until nobody turns a knob any more."""
        self.look = time.perf_counter() + .5

    def _look_away(self):
        """A job is about to change the set itself. The takes are compared once more when it is done."""
        self.watch.deaf()
        self.chore = self.watched = self.look = None

    def _compare(self):
        """Listen to the filmed takes of this song, and mark those that don't sound like their videos any more."""
        self.look, found = None, {}
        for take in self.book.read():
            if take["song"] == self.watched and self.book.on(take) and take.get("mix"):
                clips = self.watch.takes.get(take["id"])
                if clips is None:
                    clips = self.book.whole(take)
                    if clips is None:
                        continue  # A later recording has a part of its place.
                    self.watch.listen(take, clips, self._backing())
                if any(clip == None for _, clip in clips):  # noqa: E711 This is how Live marks a deleted clip.
                    found[take["id"]] = "", None
                else:
                    found[take["id"]] = self._mix(clips), [self.book.row(track, clip) for track, clip in clips]
                yield
        takes, changed, rewritten = self.book.read(), False, []  # The phone may have renamed one meanwhile.
        for take in takes:
            if take["id"] in found:
                mix, rows = found[take["id"]]  # The player edited a clip, and its take has to be found again all the same.
                rewritten += [(old, new) for old, new in zip(take["clips"], rows or ()) if old != new]
                take["clips"] = rows or take["clips"]
                edited = mix != take["mix"] and (bool(mix) or rows is None)
                changed = changed or edited != bool(take.get("edited"))
                if edited:
                    take["edited"] = 1
                else:
                    take.pop("edited", None)
        if changed or rewritten:
            self.book.write(takes)
        self._rewrite(rewritten)

    def _follow_edits(self):
        """Takes are known by what is in their clips. So before something happens to them, we look whether the player has
        changed one by hand."""
        try:
            self._rewrite(self.book.follow())
        except Exception as error:
            log.warning("Third Hand couldn't look for changes in the takes: %s", error)

    def _rewrite(self, changed):
        """The notes for the prepared songs follow the book, or an edited take would be heard with every song."""
        notes = self.takes() if changed else ()
        for note in notes:
            for old, new in changed:
                if [note.get(key) for key in ("track", "start", "end", "mark")] == old[1:5]:
                    note.update(track=new[1], start=new[2], end=new[3], mark=new[4])
                    break
        if notes:
            self.save_takes(notes)

    def _backing(self):
        """The track of the song that plays along."""
        return [t for t in self._song().tracks if self.owns(t) and not t.mute]

    def _mix(self, clips):
        """What a take sounds like, as a checksum. If Live can't say it, nobody is told that something was changed."""
        try:
            return self.watch.sound(clips, self._backing())
        except Exception as error:
            log.warning("Third Hand can't tell what a take sounds like: %s", error)
            return ""

    def _loosen(self, tape):
        """The copies of this tape were made in case of need. Some of them may be for nothing now."""
        self.loose, tape.made = (self.loose or []) + tape.made, []

    def _end_step(self):
        """Something was changed without a tap. What comes next is a step of its own in Live's Undo."""
        self._song().end_undo_step()
        self.stepped()

    def _fail(self, error):
        """Tidy up and say what happened. If even that fails, the set is gone, so let go of it."""
        message = str(error) if isinstance(error, ValueError) else WENT_WRONG
        self.faults += 1
        if message == WENT_WRONG and self.faults < 3:
            log.warning("Third Hand couldn't go on with a take: %s", error)
        if self.faults == 2:
            self.jobs, self.held, self.guides, self.away, self.moved = [], [], [], [], False
            self.first = self.running = self.late = None
            self.sound.drop()
            self._show("idle")
        elif self.faults > 2:
            return
        elif self.state == "countIn":
            self._start(self._cancel(message))
        elif self.state == "recording":
            self._start(self._finish(False, message))
        elif self.state in ("playing", "review"):
            self._start(self._halt(), self._review(message))
        else:
            self._start(self._halt(), self._let_go(message))

    def _until(self, seconds, test):
        end = time.perf_counter() + seconds
        while not test():
            if time.perf_counter() >= end:
                return False
            yield
        return True

    def _song(self):
        song = self.manager.song
        return song() if callable(song) else song

    # --- Settings we borrow ---

    def _hold(self, thing, name, value):
        old = getattr(thing, name)
        if old != value:
            self.held.append((thing, name, old, value))
            self._leave_note()
            setattr(thing, name, value)

    def _leave_note(self):
        """Live restarts its scripts when a MIDI device comes or goes, also in mid-take. This tells the next one what has to
        go back, and which take runs."""
        song, spot, text = self._song(), self.book.spot, ""
        if self.held or self.away or self.running or self.armed is not None:
            text = json.dumps({
                "pid": os.getpid(), "take": self.running, "away": [spot(track) for track in _there(self.away)],
                "armed": None if self.armed is None else [spot(track) for track in _there(self.armed)],
                "held": [[name, old, ours, None if thing == song else spot(thing)]
                         for thing, name, old, ours in self.held if _there([thing])]})
        if song.get_data(HELD, "") != text:
            song.set_data(HELD, text)

    def _read_note(self):
        """What the script before this one has left, or {}."""
        try:
            note = json.loads(self._song().get_data(HELD, ""))
        except (TypeError, ValueError):
            return {}  # Most often there is none.
        # Under another number the set was saved in mid-take, and Live was closed since.
        return note if isinstance(note, dict) and note.get("pid") == os.getpid() else {}

    def _recover(self):
        """Take over from the script before this one: its tracks for the sound, what it borrowed, and the take that runs."""
        try:
            song, note = self._song(), self._read_note()
            run = note.get("take")
            self.sound.adopt(*(run["id"], run["start"] if run["view"] == "session" else None) if run else ())
            for name, old, ours, spot in note.get("held", ()):
                things = [song] if spot is None else [thing for _, thing in self.book.places([spot])]
                self.held += [(thing, name, old, ours) for thing in things]
            self.away = [track for _, track in self.book.places(note.get("away", ()))]
            self.asked = time.perf_counter()  # Live may only just have been asked to start.
            if run:
                self.tape = (SlotTape if run["view"] == "session" else Tape)(run["id"], run["start"], *run["plan"])
                self.state, self.ending, self.told, self.moved, self.running = "recording", True, False, True, run
                self._then(self._resume(run))
            elif note.get("armed") is not None or self.away:  # A take was only played, so there is nothing to go on with.
                if note.get("armed") is not None:
                    self.armed = [track for _, track in self.book.places(note["armed"])]
                self.moved = True
                self._then(self._halt(), self._let_go())
            else:
                self._then(self._halt())
        except Exception as error:
            log.warning("Third Hand couldn't take over from the script before it: %s", error)

    def _resume(self, run):
        """Go on with a take that the script before this one has begun. If nothing records any more, only the end is left."""
        song, tape, book = self._song(), self.tape, self.book
        tape.song, tape.filmed = run["song"], run["filmed"]
        tape.slots = [(slot.canonical_parent, slot) for _, slot in book.places(run["slots"])]
        tape.rolling = [slot for _, slot in tape.slots]
        if run["before"] is None:
            pass  # It was cut off before the recording began, so there is no clip of it.
        else:
            near = tape.near(song)  # In the Session the slots were empty.
            tape.before = [(track, [c for c in track.arrangement_clips if near(c) and not c.is_recording
                                    and self._known(track, c) in run["before"]]) for track in self._recordable(song)]
        copies = [copy for _, copy in self.kept.clips()]
        for spot, muted in run["saved"]:
            copy = book.match(copies, spot)
            tape.saved += [(place, copy, muted) for _, place in book.places([spot]) if copy is not None]
        tape.made = [(place, copy) for place, copy, _ in tape.saved]
        for spot, track in book.places(run["off"]):
            clip = book.match(book.lane(track, spot), spot)
            tape.off += [(track, clip)] if clip is not None else []
        tape.over = [(take["id"], [] if tape.slots else [Sample(track, copy) for track, copy, muted in tape.saved
                                                         if not muted and book.has(take, copy)])
                     for take in book.read() if take["id"] in run["over"]]
        yield from self._until(START, lambda: _counting(song) or tape.runs(song))
        if _counting(song):
            self.begins = run["begins"]
            self._show("countIn")
        if (yield from self._counted_in()):
            self._show("recording")
            yield from self._listen()
        else:
            self.moved = not song.is_playing  # If it plays, the player has ended the recording in Live.
            self._start(self._finish(False))

    def _note_tape(self, before=None):
        """What a take has changed so far, and how it goes on. before: what lies near its start, once Live is about to record"""
        tape, spot = self.tape, self.book.spot
        self.running = {
            "id": tape.id, "view": tape.view, "start": tape.start, "plan": [tape.planned, tape.limit, tape.quiet],
            "song": tape.song, "filmed": tape.filmed, "over": [number for number, _ in tape.over], "begins": self.begins,
            "slots": [spot(slot) for _, slot in tape.slots], "off": [spot(track, clip) for track, clip in tape.off],
            "saved": [[spot(place, copy), muted] for place, copy, muted in tape.saved], "before": before}
        self._leave_note()

    @staticmethod
    def _known(track, clip):
        return [track.name, round(clip.start_time, 3), clip_mark(clip)]

    def _write_automation(self, on):
        """Auto Write, also in the middle of a take. A recording that was started in Live keeps Live's own setting."""
        self.auto = on
        if self.ending or self.state not in ("countIn", "recording") or not self.tape.id:
            return
        song = self._song()
        for place, (thing, name, old, _) in enumerate(self.held):
            if name == "session_automation_record":
                song.session_automation_record = on
                # Only what Live has taken is written down, or the player's own setting wouldn't come back. The guard of the
                # mix reads it here too.
                self.held[place] = thing, name, old, on
                self._leave_note()
                return
        self._hold(song, "session_automation_record", on)

    def _end_notes(self):
        """No note and no pedal of the last pass sounds on into the next one."""
        try:
            self.hush()
        except Exception as error:
            log.warning("Third Hand couldn't end the notes that still sound: %s", error)

    def _rearm(self):
        if self.armed is not None:
            arm_only(self._song(), self.armed)
            self.armed = None

    def _give_back(self):
        """Put settings back, unless the player chose something else meanwhile."""
        self._rearm()
        done = []
        while self.held:
            thing, name, old, ours = self.held[-1]
            # Live may not have applied our own value yet. So the old one is written in both cases.
            if _there([thing]) and getattr(thing, name) in (old, ours):
                setattr(thing, name, old)
                done.append((thing, name, old))
            self.held.pop()
        if done:
            self.stepped()
        self._leave_note()
        # Whoever borrows them next must see these values.
        yield from self._until(.2, lambda: all(getattr(thing, name) == old for thing, name, old in done))

    # --- The transport ---

    def _place(self, beat, marker=None):
        """Put the playhead and the place where Play starts on a beat. Setting only one leaves the other behind."""
        song = self._song()
        marker = beat if marker is None else marker

        def there():
            return _close(song.current_song_time, beat) and _close(getattr(song, "start_time", marker), marker)

        end = time.perf_counter() + 1
        while True:
            if song.is_playing:
                return  # The player was faster.
            if hasattr(song, "start_time"):
                song.start_time = marker
            song.current_song_time = beat
            yield
            if there():
                return
            if time.perf_counter() >= end:
                raise ValueError("Live didn't move to the start. Try again.")

    def _roll(self):
        song = self._song()
        self.moved, self.asked = True, time.perf_counter()
        if hasattr(song, "start_time"):
            song.start_playing()
        else:
            song.continue_playing()  # Older versions of Live start from the last seek or stop.

    def _begin(self, beat):
        """Play. Never records, and always starts at the place that the phone shows."""
        song = self._song()
        if song.is_playing:
            return
        if song.record_mode:
            song.record_mode = False
            yield from self._until(1, lambda: not song.record_mode)
        yield from self._place(song.current_song_time if beat < 0 else beat)
        self._roll()
        if not (yield from self._until(3, lambda: song.is_playing)):
            raise ValueError("Live didn't start. Check Live and try again.")
        self.moved = False  # From here on it is the player's.

    def _free(self):
        """From here on Live only plays and records what belongs to this take. In the Session the song plays along, and what
        the player has started there himself."""
        song = self._song()
        if self.tape.view == "session":
            self._to_arrangement(self._backing())
            if song.session_record:
                song.session_record = False  # Else Live records on into every clip that it plays.
        elif song.back_to_arranger:
            song.back_to_arranger = False
        if song.record_mode:
            song.record_mode = False
            yield from self._until(1, lambda: not song.record_mode)

    def _to_arrangement(self, tracks):
        """These tracks play the Arrangement again, instead of a clip or of nothing in the Session."""
        for track in tracks:
            thing = track if hasattr(track, "back_to_arranger") else self._song()  # Before Live 12.0.5 only for all at once
            if thing.back_to_arranger:
                thing.back_to_arranger = False

    def _halt(self):
        """Stop what we started and wait until Live has done it. A second Stop would go back to the start of the set."""
        song, ours = self._song(), self.moved
        if self.moved:
            # Live may not have started yet, and nobody could stop it any more once it does.
            yield from self._until(self.asked + START - time.perf_counter(), lambda: song.is_playing or _counting(song))
            if song.record_mode:
                song.record_mode = False
            if song.is_playing or _counting(song):
                song.stop_playing()
            if not (yield from self._until(1, lambda: not (song.is_playing or song.record_mode or _counting(song)))):
                song.record_mode = False
                if song.is_playing or _counting(song):
                    song.stop_playing()
                yield from self._until(1, lambda: not (song.is_playing or song.record_mode))
            self.moved = False
        for track in _there(self.away):
            try:
                if ours or track.playing_slot_index < 0:  # Else the player goes on with its clip.
                    self._to_arrangement([track])
            except Exception as error:  # What we borrowed still has to go back.
                log.warning("Third Hand couldn't bring a track back to the Arrangement: %s", error)
        self.away = []
        self.sound.off()
        yield from self._give_back()

    # --- Recording ---

    def _check(self, song):
        if song.is_playing or _counting(song):
            raise ValueError("Stop playback first.")
        if any(self.owns(t) and t.can_be_armed and (t.arm or getattr(t, "implicit_arm", False))
               for t in song.tracks):
            raise ValueError("Disarm the song track before recording.")
        if not self._recording_tracks(song):
            raise ValueError("Arm a track before recording.")

    def _recording_tracks(self, song):
        return [t for t in song.tracks if t.can_be_armed and (t.arm or getattr(t, "implicit_arm", False))
                and not self.owns(t) and t.name not in OURS]

    def _recordable(self, song):
        """Where a recording can come, because the player may arm one more track while it runs."""
        return [t for t in song.tracks if t.can_be_armed and not self.owns(t) and t.name not in SOUNDS]

    def _record(self, tape, bars):
        song = self._song()
        self._check(song)
        if self.first:
            self.first.forget_deleted()
            self._end_notes()
        self._follow_edits()
        tracks = self._recording_tracks(song)
        first = self.first and self.first.id
        tape.over = [(take["id"], self.book.heard(take)) for take in self.book.replaced(tape, tracks, first)]
        if tape.view == "session":
            tape.slots, old = self._find_slots(tracks)
            yield from self.kept.save_slots(old, tape)
        else:
            yield from self.kept.save(tracks, tape)
        # A track that isn't recorded now would play its part of the old take along.
        tape.off = [(sample.track, clip) for _, samples in tape.over for sample in samples if sample.track not in tracks
                    for clip in sample.left([])]
        self._note_tape()  # From here on there is something to bring back if nothing comes of it.
        for _, clip in tape.off:
            clip.muted = True
        if tape.filmed:
            yield from self._prepare_sound(tracks, tape.limit)
        for name in ("loop", "punch_in", "punch_out", "arrangement_overdub"):
            self._hold(song, name, False)
        # Automation Arm. While it is on, Live writes every change of a fader into the Arrangement, also ours.
        self._hold(song, "session_automation_record", self.auto)
        yield from self._free()
        self.home = (song.current_song_time, getattr(song, "start_time", None))
        yield from self._place(tape.start)
        if not (yield from self._until(.5, lambda: bool(song.session_automation_record) == self.auto)):
            raise ValueError("Live didn't switch its Automation Arm button. Tap Record again.")

        # Tempo and meter are now those of the start.
        beats = song.signature_numerator * 4.0 / song.signature_denominator
        bar = beats * 60 / song.tempo
        link = getattr(song, "is_ableton_link_enabled", False)  # With Link, Live doesn't count in.
        own = 0 if link else (0, 1, 2, 4)[song.count_in_duration]
        now = time.perf_counter()
        silent = max(0, bars - own) * bar
        self.begins = now + silent + own * bar
        self._show("countIn", self._hint(tape, tracks, bars, own, link))
        while time.perf_counter() < now + silent:
            if song.is_playing:
                self._start(self._cancel())  # The player started Live. Let it play.
                self.moved = False
                return
            yield

        self._check(song)
        if self._file() != tape.song:
            raise ValueError("The song changed. Tap Record again.")
        tape.tracks = tracks
        tape.forget_deleted()
        if tape.view == "session" and not tape.slots:
            raise ValueError(NO_START)
        tape.look(self._recordable(song))
        near = tape.near(song)
        self._note_tape([self._known(track, c) for track, clips in tape.before for c in clips if near(c)])
        if tape.slots:  # Only now the clips of the take before go, because until here the player could still think again.
            for slot, copy, _ in tape.saved:
                if self.kept.lies(slot, copy) is not None:
                    slot.delete_clip()
            yield
            for track, slot in tape.slots:
                if slot.has_clip:
                    raise ValueError("The slot on %s isn't free any more. Tap Record again." % track.name)
        if not (yield from self._roll_and_record(bar if link else 0)):
            self._start(self._cancel())
            return
        if not -NEAR <= song.current_song_time - tape.start <= beats:
            tape.began = song.current_song_time
            raise ValueError("Live started at another place, so Third Hand stopped the recording.")
        tape.first, self.first = self.first, None
        self._show("recording")
        yield from self._listen()

    def _prepare_sound(self, tracks, end):
        song, tape = self._song(), self.tape
        slots = tape.view == "session"
        yield from self.sound.prepare(tape.id, lambda: sources(song, tracks, tape.start, end, slots), tape.clock,
                                      tape.start if slots else None)

    def _find_slots(self, tracks):
        """The slots for a take in the Session, each with its track, and the slots with the clips of the take that it redoes.

        They lie side by side, from the scene on that is selected in Live. A redo goes where the take before was."""
        song, first = self._song(), self.first
        take = next((take for take in self.book.read() if first and take["id"] == first.id), None)
        old = self.book.slots(take) if take else []
        again = old + [(t, s) for t, s in (first.slots if first else ()) if not s.has_clip]
        if again:
            row = list(again[0][0].clip_slots).index(again[0][1])
        else:
            row = next((n for n, scene in enumerate(song.scenes) if scene == song.view.selected_scene), 0)
        found = [(track, next((s for t, s in again if t == track), None)) for track in tracks]
        row = self._free_row([track for track, slot in found if slot is None], row)
        return [(t, t.clip_slots[row] if s is None else s) for t, s in found], [slot for _, slot in old]

    def _free_row(self, tracks, row):
        """The first scene from this one on where all these tracks have an empty slot. If there is none, Live gets one more."""
        song = self._song()
        count = len(song.scenes)
        while row < count and any(track.clip_slots[row].has_clip for track in tracks):
            row += 1
        if row < count:
            return row
        try:
            song.create_scene(-1)
        except Exception:
            raise ValueError(NO_SCENE)
        return count

    def _roll_and_record(self, wait=0):
        """Record, after Live's own count-in. False if the player stopped it meanwhile. wait: seconds that Link may take."""
        song, tape = self._song(), self.tape
        ours = self.sound.slots()
        self._borrow([slot for _, slot in tape.slots] + ours)
        tape.record(song, ours)
        # Most often this also starts Live. Starting it a second time would start it over.
        if not (yield from self._until(START, lambda: song.is_playing or _counting(song))):
            self._roll()
        if not (yield from self._until(2 + wait, lambda: song.is_playing or _counting(song))):
            raise ValueError(NO_START)
        if (yield from self._counted_in()):
            return True
        if tape.slots and song.is_playing:
            raise ValueError(NO_START)  # Nothing came into the slots.
        self.moved = bool(song.record_mode or tape.slots)
        return False

    def _counted_in(self):
        """Wait for the end of Live's own count-in. False if nothing is recorded then."""
        song, tape = self._song(), self.tape
        while _counting(song) or not tape.runs(song):
            yield
            # Give a change that is on its way a moment, then it was the player.
            if not _counting(song) and not (yield from self._until(.1, lambda: tape.runs(song))):
                return False
        return True

    def _borrow(self, slots):
        """We are about to start Live. Slots that are fired take their tracks from the Arrangement."""
        self.moved, self.asked, self.away = True, time.perf_counter(), [slot.canonical_parent for slot in slots]
        self._leave_note()

    def _hint(self, tape, tracks, bars, own, link):
        """What the player should know before the first note. Live's count-in can only be read, and told once is enough."""
        if self.first and any(t not in tracks for t in self.first.tracks):
            now, before = (" and ".join(t.name for t in them) for them in (tracks, self.first.tracks))
            return "Redo records on %s now. The last take was on %s." % (now, before)
        if bars <= own or self.hinted == (own, link):
            return ""
        self.hinted = own, link
        if link:
            return "Live has no count-in while Link is on, so the bars before the take are silent. Turn Link off to hear it."
        has = "counts in for only %d bar%s" % (own, "s" * (own > 1)) if own else "has no count-in"
        return "Live %s. Choose %d bar%s in the menu next to Live's metronome." % (has, bars, "s" * (bars > 1))

    def _cancel(self, message=""):
        """Back to where we were before Record or Redo was tapped."""
        if not self.told and self.first and not message:
            self._show("countIn")  # Without a sign of its request, Third Hand would go on waiting for the Redo.
        yield from self._halt()
        self.sound.drop()
        song, tape = self._song(), self.tape
        tape.forget_deleted()
        if tape.before:  # Live may have recorded for a moment already.
            yield from self._until(1, lambda: not tape.writes())
            yield from self._undo_empty(tape, tape.new_clips(song))
        self._bring_back(tape)
        if self.home and not song.is_playing:
            yield from self._place(*self.home)
        if self.first:
            self.tape, self.first = self.first, None
            self.rest = song.current_song_time
            self._show("review", message)
        else:
            self._show("idle", message)

    def _listen(self):
        """Watch a running recording until something ends it."""
        song, tape = self._song(), self.tape
        last, silent = song.current_song_time, None
        while True:
            yield
            if not tape.runs(song):
                self.moved = self.moved and not song.is_playing  # Record was switched off in Live, and it plays on.
                self._start(self._finish(False))
                return
            if tape.filmed:
                self.sound.note(song)
            beat, now = song.current_song_time, time.perf_counter()
            if beat < last - 1 and tape.end >= 0:
                tape.end = -1.0  # The player went back, so the end of the song means nothing now.
                self._show("recording")
            last = beat
            if tape.limit >= 0 and beat + LEAD * song.tempo / 60 >= tape.limit:
                break
            if tape.end >= 0 and beat >= tape.end:
                if silent is None or any(t.output_meter_level >= LOUD for t in self._recording_tracks(song)):
                    silent = now
                if now - silent >= tape.quiet:
                    break
        self._start(self._finish(tape.id != 0))

    def _finish(self, play, message=""):
        """End the recording and look at what Live has."""
        song, tape = self._song(), self.tape
        tape.stop = song.current_song_time
        yield from self._halt()
        tape.forget_deleted()
        self._end_notes()
        tracks = self._recording_tracks(song)
        yield from self._until(1, lambda: not (tape.writes() or self.sound.busy()))
        found = tape.new_clips(song)
        full = [(t, c) for t, c in found if c.is_audio_clip or _notes(c)]
        if full:
            self.sound.finish([c for _, c in full], lambda: sources(song, tracks, tape.start, tape.stop, bool(tape.slots)))
            # Armed, but not played. An empty clip must not lie over what the player has there.
            empty = [(t, c) for t, c in found if not any(t == other for other, _ in full)]
            if empty:
                try:
                    yield from self._undo_empty(tape, empty, [t for t, _ in empty])
                except Exception as error:  # The copy is safe on the muted track, and the take must reach the list.
                    log.warning("Third Hand couldn't bring back what lies under an empty clip: %s", error)
        else:
            self.sound.drop()
            whole = yield from self._undo_empty(tape, found)
            self._bring_back(tape)
            if not song.is_playing:
                yield from self._place(tape.start)
            if tape.first and whole:
                self.tape = tape.first
                self.rest = song.current_song_time
                self._show("review", message or "Nothing was recorded. The take before is back.")
            else:
                self._show("idle", message or ("Nothing was recorded." if tape.id else ""))
            return
        tape.stop = tape.last_beat([c for _, c in full], song.tempo)
        tape.tracks = [t for t, _ in full]
        self._silence(tape.over, [c for _, c in full])
        self._remember(song, [c for _, c in full])
        try:
            if tape.filmed:
                tape.clock = self.sound.readings()
                tape.mix = self._mix(full)
            self.book.add(tape, full, [number for number, _ in tape.over], self.kept.covered(tape))
            self.book.cover(tape.song)
            self._tell_takes()
        except Exception as error:  # Then it isn't in the list of takes. The recording itself is safe.
            log.warning("Third Hand couldn't write a take down: %s", error)
        self._loosen(tape)
        if tape.song:
            try:
                notes = self.takes()
                notes += [note for note in (dict(track=t.name, start=span(c)[0], end=span(c)[1], mark=clip_mark(c),
                                                 song=tape.song) for t, c in full) if note not in notes]
                self.save_takes(notes)
            except Exception as error:  # Then the take stays on when another song is loaded. The recording itself is safe.
                log.warning("Third Hand couldn't write down the song of a take: %s", error)
        if play:
            yield from self._play_back()
        else:
            yield from self._review(message)

    def _bring_back(self, tape):
        """Nothing came of this tape: the takes that it would have replaced are heard again."""
        for _, clip in tape.off:
            clip.muted = False
        self._loosen(tape)

    def _follow_live(self):
        """A recording that was started in Live. It ends like any other, but we never start sound for it."""
        song = self._song()
        self.tape, self.first, self.home = Tape(0, song.current_song_time), None, None
        tape = self.tape
        tape.song = self.song_file()
        for track in self._recordable(song):
            clips = tuple(track.arrangement_clips)
            running = [c for c in clips if c.is_recording]
            tape.before.append((track, tuple(c for c in clips if c not in running)))
            tape.start = min([tape.start] + [c.start_time for c in running])
        self.moved = True
        self._show("recording")
        yield from self._listen()

    # --- After the recording ---

    def _play_back(self, again=False):
        """again: Live also records what it plays, because the video of this take gets a new sound."""
        if len(self.jobs) > 1:
            return  # Something else was tapped meanwhile.
        song, tape = self._song(), self.tape
        self.rest = None
        self._show("playing")  # Already now, because a tap or an error from here on doesn't end the recording once more.
        for name in ("loop", "punch_in", "punch_out"):
            self._hold(song, name, False)
        yield from self._free()
        yield from self._place(tape.start)
        tape.forget_deleted()
        for track in tape.tracks:
            if track.current_monitoring_state == 0:
                self._hold(track, "current_monitoring_state", 1)  # On "In" the clip itself stays silent.
        if again:
            yield from self._capture()
            return
        self._borrow([slot for _, slot in tape.slots])
        if not tape.play(song) or not (yield from self._until(START, lambda: song.is_playing)):
            self._roll()
        if not (yield from self._until(3, lambda: song.is_playing)):
            raise ValueError("Live didn't start. Check Live and try again.")
        while song.is_playing and song.current_song_time < tape.stop - LEAD * song.tempo / 60:
            yield
            if song.record_mode:
                self.moved = False  # Someone pressed Record in Live. That is a take of its own.
                break
        yield from self._halt()
        yield from self._review()

    def _capture(self):
        """Play the take once from start to end, with only our own tracks armed."""
        song, tape = self._song(), self.tape
        self.armed = armed_tracks(song)
        self._leave_note()
        for track in song.tracks:
            if getattr(track, "implicit_arm", False):
                self._hold(track, "implicit_arm", False)
        arm_only(song, [])
        self._hold(song, "session_automation_record", False)
        if (yield from self._until(.5, lambda: not self._recording_tracks(song))):
            yield from self._prepare_sound(tape.tracks, tape.stop)
        else:  # The take itself would be recorded over.
            self.sound.refuse(tape.id, "Disarm the tracks in Live, then try again.")
        if self.sound.on:
            going = yield from self._roll_and_record()
            while going and song.current_song_time < tape.stop:
                yield
                self.sound.note(song)
                going = tape.runs(song)
            self.sound.whole = going
        yield from self._halt()
        yield from self._until(1, lambda: not self.sound.busy())
        takes = self.book.read()
        take = self.book.find(tape.id, takes)
        clips = self.book.whole(take)
        self.sound.whole = self.sound.whole and clips is not None  # The player may have deleted one in Live meanwhile.
        if self.sound.finish([c for _, c in clips or ()], lambda: sources(
                song, tape.tracks, tape.start, tape.stop, bool(tape.slots))):
            take["mix"] = self._mix(clips)
            take.pop("edited", None)
            self.book.write(takes)
        yield from self._review()

    def _review(self, message=""):
        if len(self.jobs) > 1:  # Keep or Redo was tapped meanwhile.
            if message and self.state == "idle":
                self._show("idle", message)
            return
        self.rest = None
        self._show("review", message)
        yield
        self.rest = self._song().current_song_time

    def _let_go(self, message=""):
        yield from self._until(1, lambda: not self.sound.busy())
        self.sound.finish()
        if self.told:  # Else Record or Redo was tapped meanwhile.
            self.first = None
            self._show("idle", message)
        yield

    def _add_guide(self, beat):
        path = music_folder() / "StageRig-sync-48k.wav"
        try:
            if not path.is_file() or path.is_symlink():
                raise ValueError("The guide click is missing.")
            add_audio(self._song(), path, beat, SYNC)
            self.stepped()
        except Exception:
            self._show("idle", "The take is safe, but Live couldn't add the sync guide.")
        yield

    # --- Which take counts ---

    @staticmethod
    def _silence(over, new):
        """Only one take of a place is heard. A longer one would go on after the end of the new one."""
        for _, samples in over:
            for sample in samples:
                for clip in tuple(sample.left(new)):
                    clip.muted = True

    def _undo_late(self):
        """The song has stopped. What the empty clips of the last recording cover comes back, if nobody has changed anything
        on their tracks meanwhile."""
        if self.late:
            (tape, found, tracks, lying), self.late = self.late, None
            tape.forget_deleted()
            if lying == self._lying(found):
                self.firm = True
                try:
                    yield from self._undo_empty(tape, found, tracks)
                finally:
                    self.firm = False

    @staticmethod
    def _lying(found):
        """Everything on the tracks of these clips"""
        return [[(*span(clip), clip_mark(clip)) for clip in list(track.arrangement_clips) + slot_clips(track)]
                for track, _ in found if _there([track])]

    def _undo_empty(self, tape, found, tracks=None):
        """Nothing was played, but the empty clips lie over what was there before. True if all of that is back. While the
        song goes on nothing is changed under it. See _undo_late().

        tracks: only these, because on the others something was played. The take before is replaced on them all the same,
        so they get what the player had there before both."""
        if self._song().is_playing:
            self.late = tape, found, tracks, self._lying(found)
            return False
        saved = tape.saved
        if tracks is not None:
            replaced = [take for take in self.book.read() if take["id"] in [number for number, _ in tape.over]]
            below = self.kept.below(replaced)
            saved = below + [one for one in saved if not any(self.book.has(take, one[1]) for take in replaced)
                             and not any(one[0] == track and contains(copy, one[1]) for track, copy, _ in below)]
            saved = [one for one in saved if any(one[0] == t for t in tracks)]
        for track, clip in found:
            # Nobody has played a note, but maybe the pedal. That stays, unless something else belongs into its slot.
            if not getattr(clip, "has_envelopes", False) or any(place == slot_of(track, clip) for place, _, _ in saved):
                delete_clip(track, clip)
        yield
        for track, copy, muted in saved:
            if tape.slots and track.has_clip:
                continue  # It still lies there, or the player has put something else into this slot.
            yield from self.kept.lay(track, copy, muted)
        return not tape.lost

    def _check_open(self, song, take):
        if take.get("gone"):
            raise ValueError("Tap Undo first.")
        if take.get("lost"):
            raise ValueError(self._lost(take["clips"][0]))
        if song.is_playing and not self.moved:
            raise ValueError("Stop playback first.")
        if take["song"] != self._file():
            raise ValueError("Play the song of this take first.")

    @staticmethod
    def _lost(clip):
        return LOST % clip[1] if clip[2] >= 0 else "Only the last takes can come back. This one isn't in Live any more."

    def _open(self, take, again=False):
        """Make an older take the one that counts, and play it back for Keep or Redo, or for its video."""
        song = self._song()
        if song.is_playing or song.record_mode:
            return
        there, back = [], []
        for clip in take["clips"]:
            track = self.book.track(clip)
            found = self.book.lying(take, track, clip)
            if found is None:
                copy = next((c for _, c in self.kept.clips() if self.book.match([c], clip) is not None), None)
                if copy is None:
                    raise ValueError(self._lost(clip))
                back.append((track, copy))
            there.append(track)
        tape = (SlotTape if take.get("view") else Tape)(take["id"], take["start"], *take["plan"])
        tape.song, tape.stop, tape.clock = take["song"], take["end"], take.get("film")
        tape.tracks = [t for n, t in enumerate(there) if t not in there[:n]]
        same = [t["id"] for t in self.book.replaced(tape, tape.tracks, None)]  # Another recording of this place
        others = [t for t in self.book.read() if (t["group"] == take["group"] or t["id"] in same) and t["id"] != take["id"]
                  and not t.get("out") and not t.get("gone")]
        over = [(other["id"], self.book.heard(other)) for other in others]
        way = Tape(0, min(clip[2] for clip in take["clips"]), limit=max(clip[3] for clip in take["clips"]))
        present, self.firm = [], True
        try:
            if tape.view == "session":  # The take that counts is the only one of its kind that lies in the slots.
                present = [found for other in others for found in self.book.slots(other)]
                yield from self.kept.save_slots([slot for _, slot in present], way, wanted=take["id"])
                back = [(self._slot_for(track, present, take["clips"]), copy) for track, copy in back]
            else:
                yield from self.kept.save([track for track, _ in back], way, lane=False, wanted=take["id"])
            yield from self.kept.lay_all(back, way.saved)
        finally:
            self.firm = False
            self._loosen(way)
        clips = []
        for clip in take["clips"]:
            found = self.book.lying(take, self.book.track(clip), clip)
            if found.muted:
                found.muted = False
            clips.append(found)
        self._silence(over, clips)
        for _, slot in present:
            if slot.has_clip and not any(slot.clip == clip for clip in clips):
                slot.delete_clip()
        if tape.view == "session":
            tape.slots = [(track, slot_of(track, clip)) for track, clip in zip(there, clips)]
        takes = self.book.read()
        for other in takes:
            if other["id"] == take["id"]:
                self.book.returns(other)
            elif other["id"] in [number for number, _ in over]:
                self.book.leaves(other, "out")
        self.book.write(takes)
        self.book.cover(take["song"])
        self._tell_takes()
        self.faults = 0
        if len(self.jobs) < 2:  # Else something else was tapped meanwhile.
            self.tape, self.first, self.home = tape, None, None
            yield from self._play_back(again)

    def _slot_for(self, track, present, clips):
        """Where the clip of an older take comes back: in the place of the one that counts now, else in a free slot."""
        slot = next((slot for t, slot in present if t == track), None)
        if slot is None:
            row = next(clip[5] for clip in clips if self.book.track(clip) == track)
            slot = track.clip_slots[self._free_row([track], min(row, len(track.clip_slots) - 1))]
        return slot

    def _delete_take(self, song, take, takes, gone):
        """Only muted and out of the list, so that Undo brings it back. Its tracks and clips stay."""
        if gone and self.tape.id == take["id"] and self.state in ("playing", "review"):
            self._end_playback(self._halt())
            self._show("idle")
        off = []
        # Another take of this place may be the one that is heard by now. Then this one comes back silent.
        other = not gone and any(t["group"] == take["group"] and t["id"] != take["id"] and not t.get("out")
                                 and not t.get("gone") for t in takes)
        for clip in take["clips"]:
            try:
                track = self.book.track(clip)
            except ValueError:
                continue
            for found in self.book.pieces(take, track, clip) if gone else self.book.lane(track, clip):
                place = [clip[1], span(found)[0], clip_mark(found)]
                if gone and not found.muted:
                    found.muted = True
                    off.append(place)
                elif not gone and not other and place in take.get("gone", ()):
                    found.muted = False
        if gone:
            self.book.leaves(take, "gone", take.get("gone") or off or [0])
        else:
            take.pop("gone", None)
            if other:
                self.book.leaves(take, "out")
        self.loose, self.chore = self.loose or [], None
        self.book.write(takes)
        if not gone:
            self.book.cover(take["song"])

    def _takes_asked(self, song, args):
        self.listed = None
        self._tell_takes()

    def _tell_takes(self):
        takes = self.book.list()
        if takes == self.listed:
            return
        parts, size = [[]], 0
        for take in reversed(takes):
            size += len(json.dumps(take).encode()) + 1
            if size > PART - 200:
                parts.append([])
                size = 0
            parts[-1].append(take)
        self.key += 1
        for number, part in enumerate(parts, 1):
            self.say("/stagerig/takes", 1, json.dumps({"key": self.key, "part": number, "parts": len(parts), "takes": part}))
        self.listed = takes

    # --- What Third Hand knows about the clips ---

    @staticmethod
    def _mark(clip):
        """An audio take has a file of its own. A MIDI take is known by its name and place."""
        return _source(clip), -1.0 if clip.is_audio_clip else round(clip.start_time, 2)

    def _takes(self, song):
        try:
            return [tuple(mark) for mark in json.loads(song.get_data("stagerig_takes", "[]"))]
        except Exception:
            return []

    def _remember(self, song, clips):
        marks = self._takes(song)  # Only the Arrangement is shown. A sound file can still come there from a slot.
        marks += [m for m in map(self._mark, [c for c in clips if c.is_audio_clip or span(c)[0] >= 0]) if m not in marks]
        try:
            song.set_data("stagerig_takes", json.dumps(marks[-1000:]))
        except Exception as error:  # Then a take counts as a clip of the set after a restart. The recording itself is safe.
            log.warning("Third Hand couldn't write down which clips are takes: %s", error)
        self.due = time.perf_counter()

    def _clips(self, song, args):
        self.rows, self.due = None, 0.0

    def _changed(self):
        self.due = time.perf_counter() + .3

    def _read_clips(self):
        if self.reading is None:
            if self.due is None or time.perf_counter() < self.due or self.state in ("countIn", "recording"):
                return
            if self.rows is not None and self._song().is_playing:
                return
            self.due, self.reading = None, self._tell_clips()
        try:
            next(self.reading)
        except StopIteration:
            self.reading = None

    def _tell_clips(self):
        song = self._song()
        self._deafen()
        self._hear(song, "tracks")
        taken, rows = set(self._takes(song)), []
        for index, track in enumerate(tuple(song.tracks)):
            if track.is_foldable:
                continue
            self._hear(track, "arrangement_clips")
            name = track.name
            place = UNHEARD if name in OURS else SONG if self.owns(track) else 0
            for clip in track.arrangement_clips:
                mark = self._mark(clip)
                flags = place | (TAKE if mark in taken else 0) | (UNHEARD if clip.muted else 0)
                rows.append([index, round(clip.start_time, 3), round(clip.end_time, 3), mark[0], flags])
                if len(rows) % 50 == 0:
                    yield
        if rows == self.rows:
            return
        self.key += 1
        parts, size = [[]], 0
        for row in rows:
            size += len(json.dumps(row, separators=(",", ":"))) + 1
            if size > PART:
                parts.append([])
                size = 0
            parts[-1].append(row)
        for number, part in enumerate(parts, 1):
            text = {"key": self.key, "part": number, "parts": len(parts), "clips": part}
            self.say("/stagerig/clips", 1, json.dumps(text, separators=(",", ":")))
            yield
        self.rows = rows

    def _hear(self, thing, what):
        getattr(thing, "add_%s_listener" % what)(self._changed)
        self.ears.append((thing, what))

    def _deafen(self):
        for thing, what in self.ears:
            try:
                getattr(thing, "remove_%s_listener" % what)(self._changed)
            except Exception:
                pass  # A deleted track took its listeners along.
        self.ears = []
