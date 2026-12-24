"""One take in Live: count in, record, stop by itself, play back, then Keep or Redo.

Runs inside Live next to stagerig_bridge.py, so a take goes on when the phone or the PC app is gone. Live applies most
changes a moment after the call. So everything is a chain of jobs, generators that go on by one yield every 10 ms.
"""

import json
import math
import time
import zlib

try:
    from .stagerig_songs import clip_mark, main_clips, music_folder, show_takes
    from .stagerig_sound import SOUNDS, Sound, arm_only, armed_tracks
    from .stagerig_takes import KEPT, Book, close as _close, same_content
except ImportError:
    from stagerig_songs import clip_mark, main_clips, music_folder, show_takes
    from stagerig_sound import SOUNDS, Sound, arm_only, armed_tracks
    from stagerig_takes import KEPT, Book, close as _close, same_content


# Tracks we make ourselves, and their names in sets of version 2.0 and older.
SYNC = "Third Hand sync"
OURS = (SYNC, "StageRig sync", *KEPT, *SOUNDS)
SONG_TAKES = "stagerig_song_takes"
TAKE, UNHEARD, SONG = 1, 2, 4                     # Flags of a clip
PART = 7800      # The most text in one packet
NEAR = 0.01      # Beats that count as the same place
LEAD = 0.05      # Seconds we stop ahead of a limit, because Live answers late
LOUD = 0.01      # A meter below this is silence.
WENT_WRONG = "Live couldn't finish that. Check the take in Live."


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


class Tape:
    """What one take is about."""

    def __init__(self, number, start, end=-1.0, limit=-1.0, quiet=2.0):
        self.id, self.start, self.end, self.limit, self.quiet = number, start, end, limit, quiet
        self.planned = end   # The end can lapse during the recording. Redo uses it again.
        self.stop = start    # Where the recording ended.
        self.tracks = []     # Where it was recorded.
        self.before = []     # (track, its clips) from before the recording.
        self.song = ""       # The file of the prepared song it was played to.
        self.filmed = False
        self.first = None    # The take that this one redoes.
        self.over = []       # The takes that this one replaces, and what is heard of them: (id, samples)
        self.lost = False    # Something that is heard could not be copied, so an empty recording can't bring it back.
        self.saved = []      # Copies of what lies in the way: (track, copy, start)


class Take:
    def __init__(self, manager, say):
        self.manager, self.say = manager, say
        self.state, self.message = "idle", ""
        self.tape = Tape(0, 0.0)
        self.rehearsal = None
        self.sound = Sound(self._song)
        self.book = Book(self._song)
        self.listed = None       # The takes as Third Hand knows them
        self.song_file = lambda: ""
        self.owns = lambda track: False
        self.first = None        # The take that a Redo is about to replace.
        self.jobs = []           # The first one runs, the others wait.
        self.ending = False      # A tap already ended this state.
        self.told = True         # False while a new take is being prepared, because its count-in isn't known yet.
        self.begins = 0.0        # When recording begins.
        self.moved = False       # We changed the transport, so we have to tidy it.
        self.home = None         # Where the playhead stood before Record was tapped.
        self.rest = None         # Where we left the playhead for the review, once Live shows it.
        self.held = []           # Settings to put back: (thing, name, their value, our value)
        self.armed = None        # The armed tracks, while Live may change that by itself
        self.guides = []         # Beats where a sync guide goes as soon as Live stands still
        self.faults = 0
        self.key = 0             # Readings of the clips so far
        self.rows = None         # What Third Hand knows about the clips
        self.reading = None
        self.due = None          # When to read the clips again.
        self.ears = []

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
            self._fail(str(error) if isinstance(error, ValueError) else WENT_WRONG)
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

    def panic(self):
        """Everything off at once. What was recorded stays in Live."""
        if self.jobs or self.state != "idle":
            self._start(self._halt(), self._let_go())

    # --- Taps ---

    def _take(self, song, args):
        number, action = args[0], args[1]
        if action in ("record", "redo"):
            if self.state in ("countIn", "recording"):
                raise ValueError("Third Hand is already recording.")
            if action == "redo" and self.state == "idle":
                raise ValueError("There is no take to redo.")
            if not self.moved:  # Else we are about to stop Live ourselves.
                self._check(song)
            if action == "record":
                start, end, limit, quiet = [float(v) for v in args[2:6]]
                tape, first = Tape(number, song.current_song_time if start < 0 else start, end, limit, quiet), None
                bars, more = args[6], args[7:]
            else:
                first = self.tape
                tape = Tape(number, first.start, first.planned, first.limit, first.quiet)
                bars, more = args[2], args[3:]
            tape.filmed = bool(more and more[0])  # Then its video needs Live's sound.
            self._release_range()
            self.faults = 0  # An earlier idle read error must never bypass this take's cleanup.
            self._end_playback(self._record(tape, int(bars)))
            self.tape, self.first, self.home = tape, first, None
            self.state, self.message, self.told = "countIn", "", False
        elif action == "stop":
            if self.state == "countIn":
                self._start(self._cancel())
            elif self.state == "recording" and not self.ending:
                self._start(self._finish(self.tape.id != 0))
            elif self.state == "playing" and not self.ending:
                self._start(self._halt(), self._review())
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
        elif action in ("open", "delete", "undelete", "rename"):
            if self.state in ("countIn", "recording") or self.ending or self.jobs and self.state != "playing":
                raise ValueError("Finish the take first.")
            takes = self.book.read()
            take = self.book.find(args[2], takes)
            if action == "open":
                self._check_open(song, take)
                if self.message:
                    self._show(self.state)  # Else the same trouble again looks like the old news.
                self._end_playback(self._open(take))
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
            changes += [("loop_start", start), ("loop_length", end - start), ("loop", True)]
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
            song.loop_start, song.loop_length = old[1:]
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
        return (1, self.tape.id, self.state, float(self.tape.start), float(self.tape.end), wait, self.message)

    def _show(self, state, message=""):
        self.state, self.message = state, message
        self.ending, self.told = False, True
        self.say("/stagerig/stat_take", *self._report())

    # --- The chain of jobs ---

    def _start(self, *jobs):
        self.jobs, self.ending = list(jobs), True

    def _then(self, *jobs):
        self.jobs += jobs

    def _end_playback(self, *jobs):
        if self.state == "playing" and not self.ending:
            self._start(self._halt(), *jobs)
        else:
            self._then(*jobs)

    def _go_on(self):
        while self.jobs:
            job = self.jobs[0]
            try:
                next(job)
                return
            except StopIteration:
                if self.jobs and self.jobs[0] is job:
                    del self.jobs[0]
        song = self._song()
        if song.record_mode and song.is_playing and not _counting(song):
            self._then(self._follow_live())  # Someone pressed Record in Live.
        elif self.guides and not song.is_playing and not song.record_mode:
            self._then(self._add_guide(self.guides.pop(0)))
        elif self.sound.over and not song.is_playing and not song.record_mode:
            self.sound.remove()
        self.faults = 0

    def _fail(self, message):
        """Tidy up and say what happened. If even that fails, the set is gone, so let go of it."""
        self.faults += 1
        if self.faults == 2:
            self.jobs, self.held, self.guides, self.first, self.moved = [], [], [], None, False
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
            setattr(thing, name, value)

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
            if getattr(thing, name) in (old, ours):
                setattr(thing, name, old)
                done.append((thing, name, old))
            self.held.pop()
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
        self.moved = True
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

    def _halt(self):
        """Stop what we started and wait until Live has done it. A second Stop would go back to the start of the set."""
        song = self._song()
        if self.moved:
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

    def _record(self, tape, bars):
        song = self._song()
        self._check(song)
        tracks = self._recording_tracks(song)
        tape.song = self.song_file()
        first = self.first and self.first.id
        tape.over = [(take["id"], self.book.heard(take)) for take in self.book.replaced(tape, tracks, first)]
        yield from self._save_old_clips(song, tracks, tape)
        if tape.filmed:
            yield from self.sound.prepare(tape.id)
        for name in ("loop", "punch_in", "punch_out", "arrangement_overdub"):
            self._hold(song, name, False)
        if song.back_to_arranger:
            song.back_to_arranger = False
        if song.record_mode:
            song.record_mode = False
        self.home = (song.current_song_time, getattr(song, "start_time", None))
        yield from self._place(tape.start)

        # Tempo and meter are now those of the start.
        beats = song.signature_numerator * 4.0 / song.signature_denominator
        bar = beats * 60 / song.tempo
        link = getattr(song, "is_ableton_link_enabled", False)  # With Link, Live doesn't count in.
        own = 0 if link else (0, 1, 2, 4)[song.count_in_duration]
        now = time.perf_counter()
        silent = max(0, bars - own) * bar
        self.begins = now + silent + own * bar
        self._show("countIn")
        while time.perf_counter() < now + silent:
            if song.is_playing:
                self._start(self._cancel())  # The player started Live. Let it play.
                self.moved = False
                return
            yield

        self._check(song)
        if self.song_file() != tape.song:
            raise ValueError("The song changed. Tap Record again.")
        tape.tracks = tracks
        tape.before = [(t, tuple(t.arrangement_clips)) for t in song.tracks
                       if t.can_be_armed and not self.owns(t) and t.name not in SOUNDS]
        self.moved = True
        song.record_mode = True
        # Most often this also starts Live. Starting it a second time would start it over.
        if not (yield from self._until(.3, lambda: song.is_playing or _counting(song))):
            self._roll()
        patience = 2 + (bar if link else 0)
        if not (yield from self._until(patience, lambda: song.is_playing or _counting(song))):
            raise ValueError("Live didn't start recording.")
        while _counting(song) or not (song.is_playing and song.record_mode):
            yield
            if not _counting(song) and not (song.is_playing and song.record_mode):
                # Give a change that is on its way a moment, then it was the player.
                if not (yield from self._until(.1, lambda: song.is_playing and song.record_mode)):
                    self.moved = bool(song.record_mode)
                    self._start(self._cancel())
                    return
        if not -NEAR <= song.current_song_time - tape.start <= beats:
            raise ValueError("Live started at another place, so Third Hand stopped the recording.")
        tape.first, self.first = self.first, None
        self._show("recording")
        yield from self._listen()

    def _cancel(self, message=""):
        """Back to where we were before Record or Redo was tapped."""
        if not self.told and self.first and not message:
            self._show("countIn")  # Without a sign of its request, Third Hand would go on waiting for the Redo.
        yield from self._halt()
        self.sound.drop()
        song = self._song()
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
            if not (song.is_playing and song.record_mode):
                self.moved = self.moved and not song.is_playing  # Record was switched off in Live, and it plays on.
                self._start(self._finish(False))
                return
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
        tracks = self._recording_tracks(song)
        yield from self._until(1, lambda: not (any(c.is_recording for t in tracks for c in t.arrangement_clips)
                                               or self.sound.busy()))
        found = self._new_clips()
        full = [(t, c) for t, c in found if c.is_audio_clip or _notes(c)]
        if full:
            self.sound.finish([c for _, c in full])
        else:
            self.sound.drop()
            whole = not song.is_playing and (yield from self._undo_empty(found))
            if not song.is_playing:
                yield from self._place(tape.start)
            if tape.first and whole:
                self.tape = tape.first
                self.rest = song.current_song_time
                self._show("review", message or "Nothing was recorded. The take before is back.")
            else:
                self._show("idle", message or ("Nothing was recorded." if tape.id else ""))
            return
        tape.stop = max(c.end_time for _, c in full)
        tape.tracks = [t for t, _ in full]
        self._silence(tape.over, [c for _, c in full])
        self._remember(song, [c for _, c in full])
        try:
            self.book.add(tape, full, [number for number, _ in tape.over])
            self.book.cover(tape.song)
            self._tell_takes()
        except Exception:
            pass  # Then it isn't in the list of takes. The recording itself is safe.
        if tape.song:
            try:
                notes = self.takes()
                notes += [note for note in (dict(track=t.name, start=c.start_time, end=c.end_time, mark=clip_mark(c),
                                                 song=tape.song) for t, c in full) if note not in notes]
                self.save_takes(notes)
            except Exception:
                pass  # Then the take stays on when another song is loaded. The recording itself is safe.
        if play:
            yield from self._play_back()
        else:
            yield from self._review(message)

    def _new_clips(self):
        """The clips of this take. What is left of an older clip behind it is new too, but not ours."""
        tape, song = self.tape, self._song()
        bar = song.signature_numerator * 4.0 / song.signature_denominator
        found = []
        for track, old in tape.before:
            new = [c for c in track.arrangement_clips
                   if abs(c.start_time - tape.start) <= bar and not any(c == o for o in old)]
            ends = [c.end_time for c in new]
            found += [(track, c) for c in new if not any(_close(c.start_time, end) for end in ends)]
        return found

    def _follow_live(self):
        """A recording that was started in Live. It ends like any other, but we never start sound for it."""
        song = self._song()
        self.tape, self.first, self.home = Tape(0, song.current_song_time), None, None
        tape = self.tape
        tape.song = self.song_file()
        for track in song.tracks:
            if track.can_be_armed and not self.owns(track) and track.name not in SOUNDS:
                clips = tuple(track.arrangement_clips)
                running = [c for c in clips if c.is_recording]
                tape.before.append((track, tuple(c for c in clips if c not in running)))
                if running:
                    tape.start = min([tape.start] + [c.start_time for c in running])
        self.moved = True
        self._show("recording")
        yield from self._listen()

    # --- After the recording ---

    def _play_back(self):
        song, tape = self._song(), self.tape
        for name in ("loop", "punch_in", "punch_out"):
            self._hold(song, name, False)
        for track in tape.tracks:
            if track.current_monitoring_state == 0:
                self._hold(track, "current_monitoring_state", 1)  # On "In" the clip itself stays silent.
        if song.back_to_arranger:
            song.back_to_arranger = False
        yield from self._place(tape.start)
        self._roll()
        if not (yield from self._until(3, lambda: song.is_playing)):
            raise ValueError("Live didn't start. Check Live and try again.")
        self.rest = None
        self._show("playing")
        while song.is_playing and song.current_song_time < tape.stop - LEAD * song.tempo / 60:
            yield
            if song.record_mode:
                self.moved = False  # Someone pressed Record in Live. That is a take of its own.
                break
        yield from self._halt()
        yield from self._review()

    def _review(self, message=""):
        if len(self.jobs) > 1 and not message:
            return  # Keep or Redo was tapped meanwhile.
        self.rest = None
        self._show("review", message)
        yield
        self.rest = self._song().current_song_time

    def _let_go(self, message=""):
        yield from self._until(1, lambda: not self.sound.busy())
        self.sound.finish()
        self.first = None
        self._show("idle", message)
        yield

    def _add_guide(self, beat):
        path = music_folder() / "StageRig-sync-48k.wav"
        try:
            if not path.is_file() or path.is_symlink():
                raise ValueError("The guide click is missing.")
            add_audio(self._song(), path, beat, SYNC)
        except Exception:
            self._show("idle", "The take is safe, but Live couldn't add the sync guide.")
        yield

    # --- Older clips ---

    def _save_old_clips(self, song, tracks, tape, lane=True):
        """Recording replaces what lies on the main lane. Live keeps takes in lanes, but a script can't get them back.

        So everything in the way is copied to a muted track. If Live has no room for that, its own lane has to do for a
        recording. Without a recording (`lane` is False) nothing is worth losing sight of a take."""
        copies = [c for t in song.tracks if t.name in KEPT for c in t.arrangement_clips]
        for track in tracks:
            for clip in tuple(track.arrangement_clips):
                if clip.end_time <= tape.start + NEAR or 0 <= tape.limit <= clip.start_time + NEAR:
                    continue
                # A previous take's name/start is not proof that its MIDI still exists.
                # Only a copy of the same length can be put back alone. For a silent rest a longer one will do.
                copy = next((other for other in copies if same_content(other, clip) and (
                    _close(other.start_time, clip.start_time) and _close(other.end_time, clip.end_time)
                    or clip.muted and other.start_time <= clip.start_time + NEAR
                    and other.end_time >= clip.end_time - NEAR)), None)
                if copy is None:
                    try:
                        copy = self._copy(song, track, clip)
                    except Exception:
                        if lane and self._in_a_lane(track, clip):
                            tape.lost = tape.lost or not clip.muted
                            continue
                        raise ValueError("Couldn't keep a copy of the old clip on %s. Nothing was %s."
                                         % (track.name, "recorded" if lane else "changed"))
                    copies.append(copy)
                if _close(copy.start_time, clip.start_time) and _close(copy.end_time, clip.end_time):
                    tape.saved.append((track, copy, bool(clip.muted)))
                yield

    def _in_a_lane(self, track, clip):
        for lane in getattr(track, "take_lanes", ()):
            for other in lane.arrangement_clips:
                if (_close(other.start_time, clip.start_time) and _close(other.end_time, clip.end_time)
                        and same_content(other, clip)):
                    return True
        return False

    def _copy(self, song, track, clip):
        start, end, made = clip.start_time, clip.end_time, False
        for kept in song.tracks:
            if (kept.name in KEPT and kept.has_audio_input == track.has_audio_input
                    and not any(c.start_time < end and c.end_time > start for c in kept.arrangement_clips)):
                break
        else:
            count, self.armed = len(song.tracks), armed_tracks(song)
            (song.create_audio_track if track.has_audio_input else song.create_midi_track)(-1)
            if len(song.tracks) != count + 1:
                raise RuntimeError("no new track")
            kept, made = song.tracks[-1], True
        try:
            if made:
                kept.name, kept.mute = KEPT[0], True
                self._rearm()
            kept.duplicate_clip_to_arrangement(clip, start)
            copy = next((c for c in kept.arrangement_clips if _close(c.start_time, start) and _close(c.end_time, end)
                         and same_content(c, clip)), None)
            if copy is None:
                raise RuntimeError("no copy")
            return copy
        except Exception:
            if made and not kept.arrangement_clips:
                song.delete_track(len(song.tracks) - 1)
            raise

    # --- Which take counts ---

    @staticmethod
    def _silence(over, new):
        """Only one take of a place is heard. A longer one would go on after the end of the new one."""
        for _, samples in over:
            for sample in samples:
                for clip in tuple(sample.left(new)):
                    clip.muted = True

    def _undo_empty(self, found):
        """Nothing was played, but the empty clips lie over what was there before. True if all of that is back."""
        saved = self.tape.saved
        for track, clip in found:
            if hasattr(track, "delete_clip") and not getattr(clip, "has_envelopes", False):
                track.delete_clip(clip)
        yield
        for track, copy, muted in saved:
            yield from self._lay(track, copy, muted)
        return not self.tape.lost and all(self._lies(track, copy) for track, copy, _ in saved)

    @staticmethod
    def _lies(track, copy):
        return next((c for c in track.arrangement_clips if _close(c.start_time, copy.start_time)
                     and _close(c.end_time, copy.end_time) and same_content(copy, c)), None)

    def _lay(self, track, copy, muted=False):
        """Put a copy back on the main lane of its track."""
        clip = self._lies(track, copy)
        if clip is None:
            track.duplicate_clip_to_arrangement(copy, copy.start_time)
            yield
            clip = self._lies(track, copy)
            if clip is None:
                raise ValueError("Live couldn't bring the take back. It is safe on the track %s." % KEPT[0])
        if clip.muted != muted:
            clip.muted = muted

    def _check_open(self, song, take):
        if take.get("gone"):
            raise ValueError("Tap Undo first.")
        if song.is_playing and not self.moved:
            raise ValueError("Stop playback first.")
        if take["song"] != self.song_file():
            raise ValueError("Play the song of this take first.")

    def _open(self, take):
        """Make an older take the one that counts, and play it back for Keep or Redo."""
        song = self._song()
        if song.is_playing or song.record_mode:
            return
        there, back = [], []
        for clip in take["clips"]:
            track = self.book.track(clip)
            found = self.book.match(main_clips(track), clip)
            if found is None:
                copy = next((c for c in (self.book.match(t.arrangement_clips, clip) for t in song.tracks
                                         if t.name in KEPT) if c is not None), None)
                if copy is None:
                    raise ValueError("Live has this take only in the take lanes of the track %s." % track.name)
                back.append((track, copy))
            there.append(track)
        tape = Tape(take["id"], take["start"], *take["plan"])
        tape.song, tape.stop = take["song"], take["end"]
        tape.tracks = [t for n, t in enumerate(there) if t not in there[:n]]
        others = [t for t in self.book.read() if t["group"] == take["group"] and t["id"] != take["id"]
                  and not t.get("out") and not t.get("gone")]
        over = [(other["id"], self.book.heard(other)) for other in others]
        way = Tape(0, min(clip[2] for clip in take["clips"]), limit=max(clip[3] for clip in take["clips"]))
        yield from self._save_old_clips(song, [track for track, _ in back], way, lane=False)
        for track, copy in back:
            yield from self._lay(track, copy)
        clips = []
        for clip in take["clips"]:
            found = self.book.match(main_clips(self.book.track(clip)), clip)
            if found.muted:
                found.muted = False
            clips.append(found)
        self._silence(over, clips)
        takes = self.book.read()
        for other in takes:
            if other["id"] == take["id"]:
                other.pop("out", None)
                other.pop("under", None)
            elif other["id"] in [number for number, _ in over]:
                other["out"] = 1
        self.book.write(takes)
        self.book.cover(take["song"])
        self._tell_takes()
        self.tape, self.first, self.home = tape, None, None
        self.faults = 0
        yield from self._play_back()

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
            for found in self.book.pieces(track, clip) if gone else main_clips(track):
                place = [clip[1], found.start_time, clip_mark(found)]
                if gone and not found.muted:
                    found.muted = True
                    off.append(place)
                elif not gone and not other and place in take.get("gone", ()):
                    found.muted = False
        if gone:
            take["gone"] = take.get("gone") or off or [0]
        else:
            take.pop("gone", None)
            if other:
                take["out"] = 1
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
        marks = self._takes(song)
        marks += [m for m in map(self._mark, clips) if m not in marks]
        try:
            song.set_data("stagerig_takes", json.dumps(marks[-1000:]))
        except Exception:
            pass  # Then a take counts as a clip of the set after a restart. The recording itself is safe.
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
