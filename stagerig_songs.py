"""Prepared songs inside Ableton Live, one part of the StageRig bridge.

A song is one audio track with one recording at bar 1. Many can wait in the set, muted, and at most one is heard.
StageRig changes only tracks that carry its note and that the note of the set knows. Everything else is the player's.
A request runs in small pieces, one per step, because Live applies many changes only after a call has ended."""

import json
import logging
import os
import random
import re
import stat
import time
import zlib
from pathlib import Path


KEY = "stagerig_songs"     # our notes, which Live saves with the track and with the set
WAV = re.compile(r"StageRig-([0-9a-f]{12})\.wav\Z")
OLD_NAMES = ("StageRig: ", "StageRig cover")
LOOK = 0.5                 # seconds between two looks at the set
READ = 5.0                 # seconds until the notes are read again, because Undo changes them without a word
SETTLE = 1.0               # seconds Live gets to do what it was told
TICK = 0.15                # seconds between two positions
PACKET = 7600              # bytes, Live's socket takes 8 KB
BROKEN = "Close and reopen Ableton Live once. StageRig was updated."
SONG = {"id", "file", "name", "title", "seconds", "bpm", "beats", "meter", "follows", "out", "long", "used"}

log = logging.getLogger("abletonosc")


class Refused(Exception):
    """Ends a request with a code. The app finds the words for the player."""


def plain(text, limit=48):
    """A name without control characters and broken halves of characters."""
    text = "".join(" " if c < " " or "\x7f" <= c <= "\x9f" or "\ud800" <= c <= "\udfff" else c for c in str(text))
    return " ".join(text.split())[:limit].strip()


def main_clips(track):
    """The clips a track plays, without the lanes of older takes."""
    return [c for c in track.arrangement_clips if not getattr(c, "is_take_lane_clip", False)]


def recording(clip):
    """The file name of an audio clip, or an empty string."""
    return re.split(r"[\\/]", str(clip.file_path or ""))[-1] if clip.is_audio_clip else ""


def _holds_only(track, file):
    """Nothing of the player's is on this track, so it may be deleted."""
    lanes = [track] + list(getattr(track, "take_lanes", ()))
    return (not len(track.devices) and not any(slot.has_clip for slot in getattr(track, "clip_slots", ()))
            and all(recording(clip) == file for lane in lanes for clip in lane.arrangement_clips))


def clip_mark(clip):
    """What a clip holds, to know it again later: its file, or a checksum of its notes."""
    if clip.is_audio_clip:
        return recording(clip)
    notes = sorted((n.pitch, round(n.start_time, 3), round(n.duration, 3), int(n.velocity))
                   for n in clip.get_notes_extended(0, 128, 0.0, 1000000.0))
    return "%08x" % (zlib.crc32(repr(notes).encode()) & 0xffffffff)


def find_take(song, take):
    """The clip of a take if it still is what StageRig recorded, else None."""
    for track in song.tracks:
        if track.name == take["track"]:
            for clip in main_clips(track):
                if (abs(clip.start_time - take["start"]) < 0.001 and abs(clip.end_time - take["end"]) < 0.001
                        and clip_mark(clip) == take["mark"]):
                    return clip
    return None


def show_takes(song, takes, file):
    """Switches the takes of one song on and those of all other songs off. True if a note changed.

    A take of song A would sound under song B. A clip that the player changed stays as it is, and only what StageRig
    switched off is switched on again. Takes without a song belong to the player's own Arrangement."""
    changed = False
    for take in takes:
        if not take.get("song"):
            continue
        clip = find_take(song, take)
        if clip is None:
            continue
        if take["song"] != file and not clip.muted:
            clip.muted = True
            take["off"] = 1
            changed = True
        elif take["song"] == file and take.get("off"):
            clip.muted = False
            del take["off"]
            changed = True
    return changed


def _note(thing):
    """Our note on a track or on the set, {} without one, None for one that this version can't read."""
    text = thing.get_data(KEY, "")
    if not text:
        return {}
    try:
        note = json.loads(text)
    except (TypeError, ValueError):
        return None
    return note if isinstance(note, dict) and note.get("v") == 1 else None


def _output(track):
    """Where a track goes. The normal way, to the main output or to its group, is an empty name in every Live version."""
    kind = track.output_routing_type
    normal = getattr(kind, "category", None) in (3, 5)
    return ["" if normal else kind.display_name, track.output_routing_channel.display_name]


def _silent(track):
    """The track or a group around it is muted."""
    while track is not None:
        if track.mute:
            return True
        track = track.group_track if getattr(track, "is_grouped", False) else None
    return False


def _put(thing, name, value):
    """Sets one value if it isn't there yet. True once Live shows it. A fault is no reason to skip the rest."""
    try:
        now = getattr(thing, name)
        if now == value or isinstance(value, float) and abs(now - value) < 0.005:
            return True
        setattr(thing, name, value)
    except Exception as error:
        log.warning("StageRig couldn't set %s: %s", name, error)
    return False


def _number(order, name, low, high):
    value = order.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(BROKEN)
    return value


class Songs:
    """`take` is the part that records. It is asked for `state` and told `leave()` and `show(file)`."""

    def __init__(self, manager, say, take=None):
        self.manager, self.say, self.take = manager, say, take
        self._begin(self._set())

    def handlers(self):
        return {"/stagerig/song": self._ask, "/stagerig/stat_song": self._stat}

    def _set(self):
        song = self.manager.song
        return song() if callable(song) else song

    def _begin(self, song):
        """Another Live set: nothing that was known or asked before counts."""
        self.song = song
        self.session = random.randrange(1, 2 ** 31)
        self.count = self.plays = 0
        self.running = bool(song.is_playing or song.is_counting_in)
        self.clip = self.data = False
        self.book, self.mine, self.twice, self.why, self.found = {}, [], set(), {}, []
        self.active = None                     # (track, note, why)
        self.seen, self.done = [], []
        self.work = self.job = self.search = self.told = None
        self.cancelled = self.moving = False
        self.stale = True                      # the tracks changed, so read the notes again
        self.next_look = self.next_read = self.next_tick = 0.0
        self.turn = 0
        self.listeners = []
        for name, listener in (("tracks", self._tracks_changed), ("is_playing", self._watch),
                               ("is_counting_in", self._watch)):
            if hasattr(song, "add_%s_listener" % name):
                getattr(song, "add_%s_listener" % name)(listener)
                self.listeners.append((name, listener))
        self._look()                           # a request may arrive before the first step

    def close(self):
        """Live drops the script. A request that still runs ends here."""
        self.job = None
        for name, listener in self.listeners:
            try:
                getattr(self.song, "remove_%s_listener" % name)(listener)
            except Exception:
                pass                           # the set may be gone already
        self.listeners = []

    # For the other parts of the bridge

    def owns(self, track):
        return any(track == mine for mine, note in self.mine)

    def playing_file(self):
        """The recording a new take belongs to, or an empty string."""
        return self.active[1]["file"] if self.active and self.active[2] in ("", "soloed", "routed") else ""

    # Requests

    def _stat(self, song, args):
        if self.told is None:
            self._look()
            self._tell()
        return 1, self._packet()

    def _ask(self, song, args):
        if len(args) != 2 or type(args[0]) is not int:
            raise ValueError(BROKEN)
        number = args[0]
        if number in self.seen:
            return 1, number                   # its answer was lost, nothing happens twice
        try:
            order = json.loads(args[1])
        except (TypeError, ValueError):
            order = None
        if not isinstance(order, dict):
            raise ValueError(BROKEN)
        if order.get("session") != self.session:
            self._finish(number, "set")
        elif order.get("do") == "cancel":
            self._cancel(order.get("about"))   # no result of its own, it would push out the ones that count
        elif self.work:
            raise ValueError("Live is still loading a song. Try again in a moment.")
        else:
            self.job = self._start(order)
            self.work, self.cancelled = [number, order["do"], "start"], False
            self.seen = self.seen[-63:] + [number]
            self._tell()                       # an answer to a poll must not be older than the request
        return 1, number

    def _start(self, order):
        """Checks a request completely and returns the work, which runs piece by piece."""
        do = order.get("do")
        if do == "close":
            return self._close(order)
        if do == "follow" and type(order.get("on")) is bool:
            return self._follow(order)
        if do not in ("load", "prepare", "place"):
            raise ValueError(BROKEN)
        meter = order.get("meter")
        if (not WAV.match(str(order.get("file"))) or not isinstance(meter, list) or len(meter) != 2
                or type(meter[0]) is not int or not 1 <= meter[0] <= 32 or meter[1] not in (1, 2, 4, 8, 16)):
            raise ValueError(BROKEN)
        _number(order, "plays", 0, 2 ** 31)
        _number(order, "bytes", 1, 2 ** 40)
        for name, low, high in (("seconds", 1, 7200), ("bpm", 20, 999), ("beats", 1, 100000)):
            order[name] = float(_number(order, name, low, high))
        order["title"] = plain(order.get("title", "")) or "Song"
        order["agree"] = str(order.get("agree", "")).split()
        order["keep"] = [str(name) for name in list(order.get("keep") or ())[:100]]
        return {"load": self._load, "prepare": self._prepare, "place": self._place}[do](order)

    def _cancel(self, about):
        if self.work and self.work[0] == about:
            self.cancelled = True              # looked at until the switch begins
        elif type(about) is int and about not in self.seen:
            self._finish(about, "cancelled")   # it was lost, and may still arrive

    def _finish(self, number, code="", detail=""):
        self.done = self.done[-7:] + [[number, code, detail]]
        if number not in self.seen:
            self.seen = self.seen[-63:] + [number]
        self._tell()

    # Every step

    def step(self):
        song = self._set()
        if song != self.song:
            self.close()
            self._begin(song)
        self._watch()
        now = time.perf_counter()
        if self.job is not None:
            self._go_on()
        elif now >= self.next_look:
            self.next_look = now + LOOK
            self._look()
            self._tell()
        elif self.search is not None:
            self._search_on()
        self._tick(now)

    def _tracks_changed(self):
        self.stale, self.next_look = True, 0.0

    def _watch(self):
        """Counts the starts. A song that was chosen before a start must not load by itself."""
        running = bool(self.song.is_playing or self.song.is_counting_in)
        if running != self.running:
            self.running = running
            self.plays += running
            self.next_look = 0.0

    def _tick(self, now):
        moving = bool(self.active and self.active[0] is not None and self.song.is_playing
                      and not self.song.is_counting_in)
        if moving and now >= self.next_tick or self.moving and not moving:
            self.next_tick = now + TICK
            self.moving = moving
            self.say("/stagerig/position", float(self.song.current_song_time), float(self.song.tempo), int(moving))

    def _go_on(self):
        """The next piece of the running request."""
        number, code, detail = self.work[0], "", ""
        try:
            next(self.job)
            self._tell()
            return
        except StopIteration:
            pass
        except Refused as no:
            code, detail = (no.args + ("",))[:2]
        except Exception:
            log.warning("StageRig couldn't finish a song request", exc_info=True)
            code = "failed"
        self.job = self.work = None
        self.stale = True
        self._look()
        self._finish(number, code, detail)

    # What is in the set

    def _look(self):
        """Reads what is really there. Live is the only source for what is active."""
        try:
            self.clip = any(hasattr(track, "create_audio_clip") for track in self.song.tracks)
            now = time.perf_counter()
            fresh = self.stale or now >= self.next_read
            if fresh:
                self._read_notes()
                self.next_read = now + READ
            if self.stale:
                self.why = {}
                self.search = self._find_strangers()
                self.stale = False
            heard = [mine for mine in self.mine if not mine[0].mute]
            for place, (track, note) in enumerate(self.mine):
                # Every song is checked, but in a big set only a few of the silent ones at a time.
                if note["id"] not in self.why or not track.mute or place % 10 == self.turn:
                    self.why[note["id"]] = self._wrong(track, note)
            self.turn = (self.turn + 1) % 10
            self.active = self._heard(heard)
        except Exception:
            self.stale = True                  # the set changed while it was read, so once more
            self.next_look = time.perf_counter() + LOOK

    def _read_notes(self):
        """Finds the tracks that are provably ours: our note, known to this set, and not on a copy."""
        book = _note(self.song) if hasattr(self.song, "set_data") else None
        self.data = book is not None
        self.book = book or {"v": 1, "tokens": [], "on": "", "mixed": 0}
        mine = []
        if self.book["tokens"]:
            for track in self.song.tracks:
                note = _note(track)
                if note and SONG <= set(note) and note["id"] in self.book["tokens"]:
                    mine.append((track, note))
        ids = [note["id"] for track, note in mine]
        self.mine = [(track, note) for track, note in mine if ids.count(note["id"]) == 1]
        self.twice = {note["file"] for track, note in mine if ids.count(note["id"]) > 1}

    def _heard(self, heard):
        """The active song with the reason why it isn't heard as it should be."""
        on = [mine for mine in heard or self.mine if mine[1]["file"] == self.book["on"]]
        if not heard and not on:
            if not self.book["on"]:
                return None
            # The track of the song that was on is deleted or copied. The player reads it, we don't just forget.
            lost = {"file": self.book["on"], "title": "", "bpm": 0.0, "beats": 0.0, "meter": [4, 4], "follows": False}
            return None, lost, "two" if self.book["on"] in self.twice else "gone"
        track, note = heard[0] if len(heard) == 1 else (on or heard)[0]
        why = self.why[note["id"]]
        if why in ("", "routed"):
            if len(heard) > 1:
                why = "two"
            elif _silent(track):
                why = "muted"
            elif not note["follows"] and abs(self.song.tempo - note["bpm"]) > 0.02:
                why = "tempo"
            elif track.muted_via_solo:
                why = "soloed"
        return track, note, why

    def _clip(self, track, note):
        """Our recording on a track of ours, the first piece of it if the player cut it."""
        ours = [c for c in main_clips(track) if recording(c) == note["file"]]
        return min(ours, key=lambda c: c.start_time) if ours else None

    def _wrong(self, track, note):
        """Why a song can't be used as it lies there, or an empty string."""
        clip = self._clip(track, note)
        if clip is None:
            return "gone"
        if abs(clip.start_time) > 0.001:
            return "moved"
        if (len(main_clips(track)) > 1 or clip.muted or clip.looping or bool(clip.warping) != note["follows"]
                or abs(clip.loop_start) > 0.02 or not self._whole(clip, note)):
            return "changed"
        return "" if _output(track) == note["out"] else "routed"

    def _whole(self, clip, note):
        """The clip is as long as it was. Live gives beats, and a clip that isn't warped keeps its seconds."""
        if note["long"] is None:
            return False                       # the import never finished
        beats = clip.end_time - clip.start_time
        if note["follows"]:
            return abs(beats - note["beats"]) * 60 / note["bpm"] < 0.25
        long, tempo = note["long"]
        return abs(beats - long) < 0.02 or abs(beats * 60 / self.song.tempo - long * 60 / tempo) < 0.25

    def _find_strangers(self):
        """Recordings of ours on tracks that aren't, one track per step."""
        found = []
        for track in list(self.song.tracks):
            if not self.owns(track):
                for clip in main_clips(track):
                    name = WAV.match(recording(clip))
                    if name and len(found) < 10:
                        found.append([name.group(1), plain(track.name, 24), clip.start_time])
            yield
        self.found = found

    def _search_on(self):
        try:
            next(self.search)
        except StopIteration:
            self.search = None
            self._tell()
        except Exception:
            self.search, self.stale = None, True

    # What the app hears

    def _state(self):
        songs = {}
        for track, note in self.mine:
            name, why = note["file"][9:21], self.why.get(note["id"], "")
            if name not in songs or not why:
                songs[name] = why or ("ready" if track.mute else "on")
        active = None
        if self.active:
            track, note, why = self.active
            active = {key: note[key] for key in ("file", "title", "bpm", "beats", "meter", "follows")}
            active.update(ok=not why, why=why, meter_ok=self._meter() == note["meter"])
        first = active and active["file"][9:21]
        return {"plays": self.plays, "free": not self._busy(), "clip": self.clip, "data": self.data, "active": active,
                "songs": sorted(([name, state] for name, state in songs.items()), key=lambda s: s[0] != first),
                "more": 0, "found": self.found, "work": self.work and list(self.work), "done": self.done}

    def _tell(self):
        """Sends the state if it is new. The count lets the app drop a packet that was overtaken."""
        try:
            state = self._state()
        except Exception:
            self.stale = True                  # a track went away just now. A running request must not end here
            return
        if state != self.told:
            self.told = state
            self.count += 1
            self.say("/stagerig/stat_song", 1, self._packet())

    def _packet(self):
        songs = self.told["songs"]
        shown = min(len(songs), 200)
        while True:
            text = json.dumps(dict(self.told, session=self.session, n=self.count, songs=songs[:shown],
                                   more=len(songs) - shown), ensure_ascii=False, separators=(",", ":"))
            if len(text.encode()) <= PACKET or not shown:
                return text
            shown = max(0, shown - 20)

    # Checks

    def _busy(self):
        if self.take is not None and self.take.state in ("countIn", "recording", "playing"):
            return "take"
        return "playing" if self.running else ""

    def _may(self, order):
        """Ends the request if the player took it back or if Live was started since the tap."""
        if self.cancelled:
            raise Refused("cancelled")
        if self._busy():
            raise Refused(self._busy())
        if order.get("plays", self.plays) != self.plays:
            raise Refused("played")

    def _path(self, order):
        """The recording on this PC. Only a finished file of our own folder counts, never a path from outside."""
        path = Path.home() / "Music" / "StageRig" / order["file"]
        try:
            info = os.lstat(str(path))
        except OSError:
            raise Refused("file")
        if not stat.S_ISREG(info.st_mode) or info.st_size != order["bytes"]:
            raise Refused("file")
        return str(path)

    def _ready(self, order):
        self._may(order)
        self._read_notes()
        if not self.data:
            raise Refused("data")

    def _until(self, ready):
        """Gives Live a moment to do what it was told, and says if it did."""
        end = time.perf_counter() + SETTLE
        while True:
            yield
            if ready():
                return True
            if time.perf_counter() >= end:
                return False

    def _others(self, order, chosen):
        """What would be heard together with the song. Another recording of ours is never allowed."""
        song, music = self.song, []
        takes = [take for take in (self.take.takes() if self.take is not None else ()) if take.get("song")]
        for track in song.tracks:
            if track == chosen or self.owns(track) or getattr(track, "is_foldable", False) or _silent(track):
                continue
            for clip in main_clips(track):
                if clip.muted or clip.start_time >= order["beats"] or clip.end_time <= 0:
                    continue
                if WAV.match(recording(clip)):
                    raise Refused("double", plain(track.name, 24))
                name = plain(track.name, 24)
                if name in music or any(take["track"] == track.name and abs(take["start"] - clip.start_time) < 0.001
                                        and abs(take["end"] - clip.end_time) < 0.001 for take in takes):
                    continue                   # reading the notes of a clip takes time, so only if it matters
                if clip.is_audio_clip or len(clip.get_notes_extended(0, 128, 0.0, 1000000.0)):
                    music.append(name)
        tempo = song.master_track.mixer_device.song_tempo.automation_state != 0
        if (music or tempo) and not self.book["mixed"] and "other" not in order["agree"]:
            raise Refused("other", {"music": music[:3], "tempo": tempo})

    def _find(self, order):
        """The track of ours with this recording, or None if it has to be added.

        A script that was closed during an import leaves an empty track of ours behind. That one goes first."""
        for track, note in list(self.mine):
            if (note["file"] == order["file"] and note["long"] is None and note.get("made")
                    and not main_clips(track) and _holds_only(track, order["file"])):
                self._delete(track)
        mine = [(track, note) for track, note in self.mine if note["file"] == order["file"]]
        whys = [self._wrong(track, note) for track, note in mine]
        for wanted in ("", "changed", "routed"):
            for (track, note), why in zip(mine, whys):
                # A clip that was only switched off, looped or warped is put right without a question.
                if why == wanted and (why != "changed" or self._mendable(track, note)):
                    if why == "routed" and "check" not in order["agree"]:
                        raise Refused("check", why)
                    return track, note
        if mine and "check" not in order["agree"]:
            raise Refused("check", whys[0])
        return None

    def _mendable(self, track, note):
        clip = self._clip(track, note)
        return (len(main_clips(track)) == 1 and abs(clip.loop_start) < 0.02
                and (note["long"] is None or self._whole(clip, note) or bool(clip.warping) != note["follows"]))

    def _stranger(self, order):
        """A track with this recording that isn't ours yet: (track, clip, alone), the best one first."""
        best = None
        for track in self.song.tracks:
            if self.owns(track) or getattr(track, "is_foldable", False):
                continue
            clips = main_clips(track)
            for clip in clips:
                if recording(clip) == order["file"]:
                    note = _note(track)
                    copied = note is None or note.get("id") in self.book["tokens"]
                    alone = len(clips) == 1 and not len(track.devices) and not copied
                    rank = (abs(clip.start_time) < 0.001, alone, not track.mute)
                    if best is None or rank > best[0]:
                        best = rank, track, clip, alone, copied
        return best and best[1:]

    # A new track

    def _claim(self, track, order, made):
        """From now on this track is ours. The set learns it first, so that no note is ever without its number.

        `made`: StageRig added the track. A track that the player brought is never deleted to make room."""
        note = {"v": 1, "id": "%012x" % random.getrandbits(48), "name": track.name, "follows": False,
                "out": _output(track), "long": None, "used": 0, "made": made}
        note.update((key, order[key]) for key in ("file", "title", "seconds", "bpm", "beats", "meter"))
        self.book["tokens"].append(note["id"])
        self._save(self.song, self.book)
        self._save(track, note)
        self.mine.append((track, note))
        self.why[note["id"]] = "gone"          # not ready until it was looked at
        return note

    def _save(self, thing, note):
        thing.set_data(KEY, json.dumps(note, separators=(",", ":")))

    def _add(self, order):
        """Brings the recording into Live on a new, muted track. Whatever fails, only this track goes away again."""
        path = self._path(order)
        if not self.clip:
            raise Refused("clip")
        before = list(self.song.tracks)
        track = None
        try:
            track = self._new_track(order, before)
            if track is None:
                self._make_room(order)
                yield
                before = list(self.song.tracks)
                track = self._new_track(order, before)
            if track is None:
                raise Refused("room")
            self.work[2] = "import"
            yield                              # the app hears that Live will be silent now
            self._may(order)
            try:
                track.create_audio_clip(path, 0.0)
            except Exception as error:
                log.warning("StageRig couldn't add a recording: %s", error)
                raise Refused("import")
            yield
            note = [note for mine, note in self.mine if mine == track][0]
            yield from self._mend(track, note)
        except Exception as error:
            self._discard(track, before, order)
            raise error
        return track, note

    def _new_track(self, order, before):
        """A muted track at the end with our note, or None if Live has no room."""
        song = self.song
        armed = [track for track in before if track.can_be_armed and track.arm]
        selected = song.view.selected_track
        try:
            song.create_audio_track(-1)
        except Exception as error:
            if type(error).__name__ != "LimitationError":
                raise
        new = [track for track in song.tracks if not any(track == old for old in before)]
        if len(new) != 1:
            return None
        track = new[0]
        track.mute = True                      # before anything can be heard
        track.name = "StageRig: " + order["title"]
        self._claim(track, order, True)
        if track.can_be_armed and track.arm:
            track.arm = False
        for other in armed:                    # a new track can take Arm and the selection away
            if not other.arm:
                other.arm = True
        if song.view.selected_track != selected:
            song.view.selected_track = selected
        return track

    def _discard(self, track, before, order):
        """Takes a track of ours away that didn't work out, but only if nobody else has put anything on it."""
        try:
            song = self.song
            new = [t for t in song.tracks if (t == track if track is not None else not any(t == old for old in before))]
            if len(new) == 1 and _holds_only(new[0], order["file"]):
                self._delete(new[0])
        except Exception as error:             # it stays, muted, and the next look tells what is wrong with it
            log.warning("StageRig couldn't remove a track: %s", error)

    def _delete(self, track):
        for index, other in enumerate(self.song.tracks):
            if other == track:
                self.song.delete_track(index)
                break
        self.mine = [mine for mine in self.mine if mine[0] != track]

    def _make_room(self, order):
        """Deletes the song that was used longest ago. It must be untouched, silent and not needed soon."""
        takes = {take.get("song") for take in (self.take.takes() if self.take is not None else ())}
        spare = [(note["used"], place) for place, (track, note) in enumerate(self.mine)
                 if note.get("made") and track.mute and note["file"] not in (self.book["on"], order["file"])
                 and note["file"] not in takes and note["file"][9:21] not in order["keep"]
                 and track.name == note["name"] and _holds_only(track, note["file"]) and not self._wrong(track, note)]
        if not spare:
            raise Refused("room")
        self._delete(self.mine[min(spare)[1]][0])

    def _mend(self, track, note):
        """Lets the recording play as it is: switched on, not looped, and warped only if it follows Live."""
        clip = self._clip(track, note)
        if clip is None:
            raise Refused("import")
        wanted = (("muted", False), ("looping", False), ("warping", note["follows"]))

        def right():
            return all([_put(clip, name, value) for name, value in wanted])

        right()
        if not (yield from self._until(right)):
            raise Refused("import")
        yield                                  # the length follows a moment after the warp switch
        if note["long"] is None:
            beats, tempo = clip.end_time - clip.start_time, self.song.tempo
            if beats * 60 / tempo < note["seconds"] - 0.25 or abs(clip.loop_start) > 0.02:
                raise Refused("cut")
            note["long"] = [beats, tempo]
            self._save(track, note)

    # The requests

    def _prepare(self, order):
        self._ready(order)
        found = self._find(order)
        if found is None:
            old = self._stop_for_stranger(order)
            if old is None:
                yield from self._add(order)
            elif _silent(old):                 # an older version's track is taken over, never a second copy
                yield from self._take_over(old, order)
            else:
                raise Refused("found", plain(old.name, 24))
        elif self._wrong(*found) == "changed":
            yield from self._mend(*found)
        self._may(order)

    def _load(self, order):
        self._ready(order)
        found = self._find(order)
        stranger = None if found else self._stop_for_stranger(order)
        self._others(order, found[0] if found else stranger)
        if stranger is not None:
            found = yield from self._take_over(stranger, order)
        elif found is None:
            found = yield from self._add(order)
        elif self._wrong(*found) == "changed":
            yield from self._mend(*found)
        yield from self._switch(order, *found)

    def _stop_for_stranger(self, order):
        """The recording may lie on a track that isn't ours. A track an older StageRig made is returned to be used."""
        found = self._stranger(order)
        if found is None:
            return None
        track, clip, alone, copied = found
        if copied:
            raise Refused("two")
        if alone and abs(clip.start_time) < 0.001 and track.name.startswith(OLD_NAMES):
            return track
        if not _silent(track) and not clip.muted:
            raise Refused("found", plain(track.name, 24))
        return None

    def _place(self, order):
        """The player put the recording into Live. His tap makes this track ours."""
        self._ready(order)
        found = self._find(order) if any(note["file"] == order["file"] for track, note in self.mine) else None
        if found is None:
            stranger = self._stranger(order)
            if stranger is None:
                raise Refused("gone")
            track, clip, alone, copied = stranger
            if abs(clip.start_time) > 0.001:
                raise Refused("moved")
            if not alone:
                raise Refused("shared")
            self._others(order, track)
            found = yield from self._take_over(track, order)
        else:
            self._others(order, found[0])
            if self._wrong(*found) == "changed":
                yield from self._mend(*found)
        yield from self._switch(order, *found)

    def _take_over(self, track, order):
        """Makes a track ours that already has the recording. If that fails, it is the player's again, as before."""
        clip = [c for c in main_clips(track) if recording(c) == order["file"]][0]
        before = [(clip, name, getattr(clip, name)) for name in ("warping", "looping", "muted")]
        written = track.get_data(KEY, "")
        try:
            note = self._claim(track, order, False)
            yield from self._mend(track, note)
        except Exception as error:
            self.mine = [mine for mine in self.mine if mine[0] != track]
            if not (yield from self._until(lambda: all([_put(*one) for one in before]))):
                raise Refused("uncertain")
            track.set_data(KEY, written)
            raise error
        return track, note

    def _switch(self, order, track, note):
        """Turns one song on and all others off, with tempo, meter and bar 1. It works completely or not at all."""
        song = self.song
        self._may(order)                       # the last moment to take it back
        self._read_notes()                     # the player may have deleted a track meanwhile
        self.work[2] = "switch"
        if self.take is not None:
            self.take.leave()
        before = [(mine, "mute", bool(mine.mute)) for mine, _ in self.mine]
        places = [(song, name, float(getattr(song, name))) for name in ("start_time", "current_song_time")
                  if hasattr(song, name)]
        speed = []
        try:
            for mine, _ in self.mine:
                if mine != track and not mine.mute:
                    mine.mute = True
            for thing, name, _ in places:
                setattr(thing, name, 0.0)
            at_start = yield from self._until(lambda: all(abs(getattr(song, name)) < 0.001 for _, name, _ in places))
            # Pressing Play uses start_time, but some versions of Live may show it late. Only Loop really moves it.
            if not at_start and (abs(song.current_song_time) >= 0.001 or getattr(song, "loop", False)):
                raise Refused("cue", "loop" if getattr(song, "loop", False) else "")
            if self.running or order["plays"] != self.plays:
                raise Refused("playing" if self.running else "played")
            # Live sets the meter at the playhead, so both are remembered and changed at bar 1.
            speed = [(song, "tempo", float(song.tempo)), (song, "signature_numerator", song.signature_numerator),
                     (song, "signature_denominator", song.signature_denominator)]
            if not note["follows"]:
                song.tempo = note["bpm"]
            _put(song, "signature_numerator", note["meter"][0])       # a meter that Live refuses only hides the
            _put(song, "signature_denominator", note["meter"][1])     # beat numbers, the recording plays right
            track.mute = False
            if not (yield from self._until(lambda: self._only(track, note))):
                raise Refused("switch")
        except Exception as error:
            if not (yield from self._back(before, speed, places)):
                raise Refused("uncertain")
            raise error
        self._remember(order, track, note)
        if self.take is not None:
            try:
                self.take.show(note["file"])
            except Exception:
                log.warning("StageRig couldn't switch the takes", exc_info=True)
                raise Refused("uncertain")

    def _only(self, track, note=None):
        """This song and no other one is on, at its tempo. Without a track: none is on."""
        on = [mine for mine, _ in self.mine if not mine.mute]
        if track is None:
            return not on
        return len(on) == 1 and on[0] == track and (note["follows"] or abs(self.song.tempo - note["bpm"]) <= 0.005)

    def _back(self, before, speed, places):
        """Puts everything back, each value on its own and again until Live shows it."""
        def right():
            tracks = list(self.song.tracks)    # one that the player deleted meanwhile can't be put back
            done = [_put(*one) for one in before if any(one[0] == track for track in tracks)]
            done += [_put(*one) for one in speed]
            if all(done) and not self.running:
                done += [_put(*one) for one in places]
            return all(done)

        return (yield from self._until(right))

    def _remember(self, order, track, note):
        """The song is on already, so a fault here only costs a question or a hint later."""
        self.book["on"] = note["file"]
        if "other" in order["agree"]:
            self.book["mixed"] = 1
        note.update(used=int(time.time()), out=_output(track))
        for thing, text in ((track, note), (self.song, self.book)):
            try:
                self._save(thing, text)
            except Exception as error:
                log.warning("StageRig couldn't save a note: %s", error)

    def _close(self, order):
        """No song is on afterwards, and the player's own set is as before."""
        self._ready(order)
        self.work[2] = "switch"
        if self.take is not None:
            self.take.leave()
        before = [(mine, "mute", bool(mine.mute)) for mine, _ in self.mine]
        try:
            for mine, _ in self.mine:
                if not mine.mute:
                    mine.mute = True
            if not (yield from self._until(lambda: self._only(None))):
                raise Refused("switch")
            self.book["on"] = ""
            self._save(self.song, self.book)
            if self.take is not None:
                self.take.show("")
        except Exception as error:
            if not (yield from self._back(before, [], [])):
                raise Refused("uncertain")
            raise error

    def _follow(self, order):
        """The active song follows Live's tempo, or keeps its own."""
        self._ready(order)
        if not self.active or self.active[0] is None or not self.owns(self.active[0]):
            raise Refused("gone")
        track = self.active[0]
        note = [note for mine, note in self.mine if mine == track][0]
        clip, song, on = self._clip(track, note), self.song, order["on"]
        if clip is None:
            raise Refused("gone")
        self.work[2] = "switch"
        before = [(clip, "warping", bool(clip.warping)), (song, "tempo", float(song.tempo))]
        was = note["follows"]
        try:
            song.tempo = note["bpm"]
            clip.warping = on
            if not (yield from self._until(lambda: bool(clip.warping) == on)):
                raise Refused("warp")
            yield                              # Live sets the markers a moment after the switch
            if on and not (self._straight(clip, note) and self._whole(clip, dict(note, follows=True))):
                raise Refused("warp")
            note["follows"] = on
            self._save(track, note)
        except Exception as error:
            note["follows"] = was
            if not (yield from self._until(lambda: all([_put(*one) for one in before]))):
                raise Refused("uncertain")
            raise error

    def _straight(self, clip, note):
        """Live's warp markers lie on the beats of the song, so its bars stay where the chart has them."""
        markers = list(clip.warp_markers)
        return len(markers) > 1 and all(abs(m.beat_time - m.sample_time * note["bpm"] / 60) < 0.02 for m in markers)

    def _meter(self):
        return [self.song.signature_numerator, self.song.signature_denominator]
