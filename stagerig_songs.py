"""Prepared songs inside Ableton Live, one part of the Third Hand bridge.

A song is one audio track with one recording at bar 1. Many can wait in the set, muted, and at most one is heard.
Third Hand changes only tracks that carry its note and that the note of the set knows. Everything else is the player's.
A request runs in small pieces, one per step, because Live applies many changes only after a call has ended.
After a switch, the songs that Third Hand added and nobody needs any more leave the set again."""

import json
import logging
import os
import random
import re
import stat
import time
import zlib
from pathlib import Path

try:
    from .stagerig_live import records
except ImportError:
    from stagerig_live import records


def music_folder():
    """Where the recordings are, the same as own_folder() in library.py. Live sets point into the folder of version 2.0
    and older, when this was called StageRig, so a PC that has only that one keeps it."""
    old, new = (Path.home() / "Music" / name for name in ("StageRig", "Third Hand"))
    return old if old.is_dir() and not new.is_dir() else new


KEY = "stagerig_songs"     # our notes, which Live saves with the track and with the set
WAV = re.compile(r"StageRig-([0-9a-f]{12})\.wav\Z")
LOOK = 0.5                 # seconds between two looks at the set
READ = 5.0                 # seconds until the notes are read again, because Undo changes them without a word
SETTLE = 1.0               # seconds Live gets to do what it was told
TICK = 0.15                # seconds between two positions
PACKET = 7600              # bytes, Live's socket takes 8 KB
NORMAL = 0.4                # the gain of a clip that nobody has changed: 0 dB
KEEP = 300                 # names that one request can protect: a full list and what was put into the set
OLD = 50                   # removed songs that stay known, so Live's Undo brings them back as ours
CAN = ["remove", "renew", "shift"]  # What the part of version 2.1 couldn't do. The app looks here before it asks.
BROKEN = "Close and reopen Ableton Live once. Third Hand was updated."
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
    clips = list(track.arrangement_clips)
    return (not len(track.devices) and not any(slot.has_clip for slot in getattr(track, "clip_slots", ()))
            and not any(len(lane.arrangement_clips) for lane in getattr(track, "take_lanes", ()))
            and len(clips) <= 1 and all(recording(clip) == file for clip in clips))


def _mix(track):
    """How a track is set. A new value here is the player's work on it."""
    mixer = track.mixer_device
    pan = getattr(mixer, "panning", None)
    return [round(mixer.volume.value, 3), round(pan.value, 3) if pan is not None else 0.0,
            [round(send.value, 3) for send in mixer.sends]]


def _sound(clip):
    """What the player can change on a recording without moving it."""
    return [str(getattr(clip, name, "")) for name in ("name", "gain", "pitch_coarse", "pitch_fine")]


def is_steps(clip):
    """A clip of Live 13's step sequencer. A script can copy it, but Live refuses to read its notes."""
    return not clip.is_audio_clip and int(getattr(clip, "midi_clip_type", 0)) == 1


def clip_mark(clip):
    """What a clip holds, to know it again later: its file, or a checksum of its notes."""
    if clip.is_audio_clip:
        return recording(clip)
    if is_steps(clip):
        return "steps"  # Never recorded by us, so it only has to differ from every take.
    notes = sorted((n.pitch, round(n.start_time, 3), round(n.duration, 3), int(n.velocity))
                   for n in clip.get_notes_extended(0, 128, 0.0, 1000000.0))
    return "%08x" % (zlib.crc32(repr(notes).encode()) & 0xffffffff)


def find_take(song, take):
    """The clip of a take if it still is what Third Hand recorded, else None."""
    match = None
    for track in song.tracks:
        if track.name == take["track"]:
            for clip in main_clips(track):
                if (abs(clip.start_time - take["start"]) < 0.001 and abs(clip.end_time - take["end"]) < 0.001
                        and clip_mark(clip) == take["mark"]):
                    if match is not None:
                        return None  # A copied take is no longer unambiguous.
                    match = clip
    return match


def show_takes(song, takes, file):
    """Switches the takes of one song on and those of all other songs off. True if a note changed.

    A take of song A would sound under song B. A clip that the player changed stays as it is, and only what Third Hand
    switched off is switched on again. Takes without a song belong to the player's own Arrangement."""
    changes = []
    for take in takes:
        if not take.get("song"):
            continue
        clip = find_take(song, take)
        if clip is None:
            continue
        off = take["song"] != file
        if (off and not clip.muted) or (not off and take.get("off")):
            changes.append((clip, take, off, clip.muted))
    applied = []
    try:
        for clip, take, off, was in changes:
            applied.append((clip, was))
            clip.muted = off
    except Exception:
        for clip, was in reversed(applied):
            _put(clip, "muted", was)
        raise
    for _, take, off, _ in changes:
        if off:
            take["off"] = 1
        else:
            del take["off"]
    return bool(changes)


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


def _restore_note(thing, note):
    try:
        if _note(thing) != note:
            thing.set_data(KEY, json.dumps(note))
        return _note(thing) == note
    except Exception:
        return False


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


def _away(song, track):
    """The track plays a loop of the Session, or nothing since that was stopped, and not what lies in the Arrangement."""
    if hasattr(track, "back_to_arranger"):     # since Live 12.0.5
        return track.back_to_arranger
    return getattr(song, "back_to_arranger", False) and getattr(track, "playing_slot_index", -1) != -1


def _put(thing, name, value):
    """Sets one value if it isn't there yet. True once Live shows it. A fault is no reason to skip the rest."""
    try:
        now = getattr(thing, name)
        if now == value or isinstance(value, float) and abs(now - value) < 0.005:
            return True
        setattr(thing, name, value)
    except Exception as error:
        log.warning("Third Hand couldn't set %s: %s", name, error)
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
        self.shift = lambda song, wish: None   # The bridge sets key and octave of the sounds with it,
        self.hush = lambda: None               # and ends the notes that still sound with this.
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
        self.seen, self.done = set(), []
        self.work = self.job = self.search = self.told = None
        self.cancelled = self.moving = False
        self.stale = True                      # the tracks changed, so read the notes again
        self.next_look = self.next_read = self.next_tick = 0.0
        self.turn = 0
        self.listeners = []
        for name, listener in (("tracks", self._tracks_changed), ("is_playing", self._moved),
                               ("is_counting_in", self._moved)):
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
        if song != self.song:
            self.close()
            self._begin(song)
        if self.told is None or self.stale and not self.work:
            self._look()
            self._tell()
        return 1, self._packet()

    def _ask(self, song, args):
        if song != self.song:
            self.close()
            self._begin(song)
        if (len(args) != 2 or type(args[0]) is not int or not 0 < args[0] < 2 ** 31
                or not isinstance(args[1], str) or len(args[1].encode("utf-8", "replace")) > PACKET):
            raise ValueError(BROKEN)
        number = args[0]
        if number in self.seen:
            return 1, number                   # its answer was lost, nothing happens twice
        try:
            order = json.loads(args[1])
        except (TypeError, ValueError, RecursionError):
            order = None
        if not isinstance(order, dict) or type(order.get("session")) is not int:
            raise ValueError(BROKEN)
        if order.get("session") != self.session:
            self._finish(number, "set")
        elif order.get("do") == "cancel":
            if type(order.get("about")) is not int or not 0 < order["about"] < 2 ** 31 or number == order["about"]:
                raise ValueError(BROKEN)
            self.seen.add(number)
            self._cancel(order["about"])   # no result of its own, it would push out the ones that count
        elif self.work:
            raise ValueError("Live is still loading a song. Try again in a moment.")
        else:
            self.job = self._start(order)
            self.work, self.cancelled = [number, order["do"], "start"], False
            self.seen.add(number)
            self._tell()                       # an answer to a poll must not be older than the request
        return 1, number

    def _start(self, order):
        """Checks a request completely and returns the work, which runs piece by piece."""
        do = order.get("do")
        if do in ("close", "follow"):
            order["plays"] = self.plays
        if do == "close":
            return self._close(order)
        if do == "remove" and WAV.match(str(order.get("file"))):
            order["agree"] = str(order.get("agree", "")).split()
            return self._remove(order)
        if do == "follow" and type(order.get("on")) is bool:
            return self._follow(order)
        if do not in ("load", "prepare", "place", "renew"):
            raise ValueError(BROKEN)
        meter = order.get("meter")
        if (not WAV.match(str(order.get("file"))) or not isinstance(meter, list) or len(meter) != 2
                or type(meter[0]) is not int or not 1 <= meter[0] <= 32 or type(meter[1]) is not int
                or meter[1] not in (1, 2, 4, 8, 16)):
            raise ValueError(BROKEN)
        keep, preload = order.get("keep", []), order.get("preload", [])
        agree = order.get("agree", "")
        if (type(order.get("plays")) is not int or type(order.get("bytes")) is not int
                or not isinstance(agree, str) or set(agree.split()) - {"check", "other"}
                or any(not isinstance(names, list) or len(names) > KEEP
                       or any(not isinstance(name, str) or not re.fullmatch("[0-9a-f]{12}", name) for name in names)
                       for names in (keep, preload))):
            raise ValueError(BROKEN)
        _number(order, "plays", 0, 2 ** 31)
        _number(order, "bytes", 1, 2 ** 40)
        for name, low, high in (("seconds", 1, 7200), ("bpm", 20, 999), ("beats", 1, 100000)):
            order[name] = float(_number(order, name, low, high))
        order["title"] = plain(order.get("title", "")) or "Song"
        order["shift"] = order["shift"] if isinstance(order.get("shift"), str) else ""
        order["play"] = order.get("play") is True
        order["stop"] = order["play"] or order.get("stop") is True
        order["along"] = do == "prepare" or order["stop"]
        order["agree"], order["keep"], order["preload"] = agree.split(), keep, preload
        order["tidy"] = order.get("tidy") is True      # only an app that sends a complete `keep` asks for it
        return {"load": self._load, "prepare": self._prepare, "place": self._place, "renew": self._better}[do](order)

    def _cancel(self, about):
        if self.work and self.work[0] == about:
            self.cancelled = True              # looked at until the switch begins
        elif type(about) is int and about not in self.seen:
            self._finish(about, "cancelled")   # it was lost, and may still arrive

    def _finish(self, number, code="", detail=""):
        self.done = self.done[-7:] + [[number, code, detail]]
        self.seen.add(number)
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

    def _moved(self):
        """Live says that it started or stopped. If Live can't be read right now, the next step looks again."""
        try:
            self._watch()
        except Exception:
            pass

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
        if moving and now + 1e-6 >= self.next_tick or self.moving and not moving:
            self.next_tick = now + TICK
            self.moving = moving
            if not moving:
                self.next_tick = 0.0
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
            log.warning("Third Hand couldn't finish a song request", exc_info=True)
            code = "failed"
        self.job = self.work = None
        self.stale = True
        self._look()
        self._finish(number, code, detail)
        self.song.end_undo_step()  # What comes next is a step of its own in Live's Undo, also after a request that failed.

    # What is in the set

    def _look(self):
        """Reads what is really there. Live is the only source for what is active."""
        try:
            self.clip = any(hasattr(place, "create_audio_clip") for track in self.song.tracks
                            for place in [track, *list(getattr(track, "clip_slots", ()))[:1]])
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
        if book and (not isinstance(book.get("tokens"), list) or not isinstance(book.get("on"), str)):
            book = None
        self.data = book is not None
        self.book = book or {"v": 1, "tokens": [], "on": "", "mixed": 0}
        known = self.book["tokens"] + self.book.get("old", [])
        mine = []
        if known:
            for track in self.song.tracks:
                note = _note(track)
                if note and SONG <= set(note) and note["id"] in known:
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
            elif not note["follows"] and abs(self.song.tempo - note["bpm"]) > 0.02:
                why = "tempo"
            elif _silent(track) or _away(self.song, track):
                why = "muted"
            elif getattr(track, "muted_via_solo", False):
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
                or abs(clip.loop_start) > 0.02 or not self._whole(clip, note)
                or note["follows"] and not self._straight(clip, note)):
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
        busy = self._busy()
        return {"plays": self.plays, "free": not busy, "take": busy == "take", "clip": self.clip, "data": self.data, "active": active,
                "review": getattr(self.take, "state", "idle") == "review",
                "songs": sorted(([name, state] for name, state in songs.items()), key=lambda s: s[0] != first),
                "more": 0, "found": self.found, "work": self.work and list(self.work), "done": self.done, "can": CAN}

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
        take = self.take.state if self.take is not None else ""
        if (records(self.song) or take in ("countIn", "recording")
                or take and take != "playing" and getattr(self.take, "jobs", None)):
            return "take"
        return "playing" if self.running or take == "playing" else ""

    def _may(self, order):
        """Ends the request if the player took it back, or if Live was started since the tap and that matters.

        A silent track can join while Live plays, and a tap on Play means now."""
        if self.cancelled:
            raise Refused("cancelled")
        busy = self._busy()
        if busy == "take" or busy and not order.get("along"):
            raise Refused(busy)
        if not order.get("along") and order.get("plays", self.plays) != self.plays:
            raise Refused("played")

    def _stop(self, order):
        """Live stops before the song changes. A take that is being played back stays, as after Keep."""
        if self._busy():
            self.song.stop_playing()
            if not (yield from self._until(lambda: not self._busy(), 3 * SETTLE)):
                raise Refused(self._busy())
        order.update(along=False, plays=self.plays)
        self._may(order)

    def _start_playing(self):
        """From bar 1, where the switch has put the marker. Loops of the Session don't come along."""
        song = self.song
        if any(getattr(track, "playing_slot_index", -1) >= 0 for track in song.tracks):
            song.stop_all_clips(0)
        _put(song, "back_to_arranger", False)  # also lit by loops that were stopped before, and the song is silent then
        if hasattr(song, "start_time"):
            song.start_playing()
        else:
            song.continue_playing()            # older versions of Live start from the last seek

    def _path(self, order):
        """The recording on this PC. Only a finished file of our own folder counts, never a path from outside."""
        path = music_folder() / order["file"]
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
        if order.get("preload") and order["preload"] != self.book.get("preload"):
            self.book["preload"] = order["preload"]    # the set remembers it when Third Hand is closed
            self._save(self.song, self.book)

    def _until(self, ready, seconds=SETTLE):
        """Gives Live a moment to do what it was told, and says if it did."""
        end = time.perf_counter() + seconds
        while True:
            yield
            if ready():
                return True
            if time.perf_counter() >= end:
                return False

    def _others(self, order, chosen):
        """What would be heard together with the song. Another recording of ours is never allowed."""
        song, music = self.song, []
        takes = [find_take(song, take) for take in (self.take.takes() if self.take is not None else ())
                 if take.get("song")]
        for track in song.tracks:
            if track == chosen or self.owns(track) or getattr(track, "is_foldable", False) or _silent(track):
                continue
            for clip in main_clips(track):
                if clip.muted or clip.start_time >= order["beats"] or clip.end_time <= 0:
                    continue
                if WAV.match(recording(clip)):
                    raise Refused("double", plain(track.name, 24))
                name = plain(track.name, 24)
                if name in music or clip in takes:
                    continue
                if clip.is_audio_clip or is_steps(clip) or len(clip.get_notes_extended(0, 128, 0.0, 1000000.0)):
                    music.append(name)
        tempo = song.master_track.mixer_device.song_tempo.automation_state != 0
        if (music or tempo) and "other" not in order["agree"]:
            raise Refused("other", {"music": music[:3], "tempo": tempo})

    def _find(self, order):
        """The track of ours with this recording, or None if it has to be added.

        A script that was closed during an import leaves an empty track of ours behind. That one goes first."""
        if order["file"] in self.twice:
            raise Refused("two")
        for track, note in list(self.mine):
            if (note["file"] == order["file"] and note["long"] is None and note.get("made")
                    and not main_clips(track) and track.mute and track.name == note["name"]
                    and _holds_only(track, order["file"])):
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
                    alone = not copied and not note and _holds_only(track, order["file"])
                    rank = (abs(clip.start_time) < 0.001, alone, not track.mute)
                    if best is None or rank > best[0]:
                        best = rank, track, clip, alone, copied
        return best and best[1:]

    # A new track

    def _claim(self, track, order, made):
        """From now on this track is ours. The set learns it first, so that no note is ever without its number.

        `made`: Third Hand added the track. A track that the player brought is never deleted to make room."""
        note = {"v": 1, "id": "%012x" % random.getrandbits(48), "name": track.name, "follows": False,
                "out": _output(track), "long": None, "used": 0, "made": made}
        if made:
            note["set"] = [_output(track), _mix(track), track.color, track.current_monitoring_state]
        note.update((key, order[key]) for key in ("file", "title", "seconds", "bpm", "beats", "meter"))
        self.book["tokens"].append(note["id"])
        try:
            self._save(self.song, self.book)
            self._save(track, note)
        except Exception:
            self.book["tokens"].remove(note["id"])
            self._save(self.song, self.book)
            raise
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
        added = self._new_track(order)
        if added is None:
            if self._busy():                   # no track goes away while the player hears the set
                if not order["stop"]:
                    raise Refused("room")
                self._spare(order)             # and it goes on if there is none to give
                yield from self._stop(order)
            self._delete(self._spare(order))
            yield
            self._may(order)
            added = self._new_track(order)
        if added is None:
            raise Refused("room")
        track, note = added
        try:
            self.work[2] = "import"
            yield                              # the app hears that Live will be silent now
            self._may(order)
            self._check_owner(track, note)
            if main_clips(track) or not track.mute:
                raise Refused("check", "changed")
            try:
                yield from self._import(track, path)
            except Refused:
                raise
            except Exception as error:
                log.warning("Third Hand couldn't add a recording: %s", error)
                raise Refused("import")
            yield
            self._check_owner(track, note)
            yield from self._mend(track, note)
        except Exception:
            # Never rediscover the new track by index after yielding to the player.
            self._read_notes()
            if (self.owns(track) and track.mute and track.name == note["name"]
                    and _holds_only(track, note["file"]) and _note(track) == note):
                self._delete(track)
            raise
        return track, note

    def _import(self, track, path):
        """Live 12.0 and 12.1 add a file only to a slot of the Session. From there it is copied to bar 1."""
        if hasattr(track, "create_audio_clip"):
            track.create_audio_clip(path, 0.0)
            return
        slot = track.clip_slots[0]
        try:
            slot.create_audio_clip(path)
            clip = slot.clip
            wanted = [(clip, name, False) for name in ("looping", "warping")]
            if not (yield from self._until(lambda: all([_put(*one) for one in wanted]))):
                raise Refused("import")
            yield                              # the length follows a moment after the warp switch
            track.duplicate_clip_to_arrangement(clip, 0.0)
            yield
        finally:
            if slot.has_clip:
                slot.delete_clip()

    def _check_owner(self, track, note):
        self._read_notes()
        if note["file"] in self.twice:
            raise Refused("two")
        if not any(track == mine and saved == note for mine, saved in self.mine):
            raise Refused("check", "gone")

    def _new_track(self, order):
        song = self.song
        before = list(song.tracks)
        armed = [track for track in before if track.can_be_armed and track.arm]
        selected = song.view.selected_track

        def restore():
            for other in armed:
                if not other.arm:
                    other.arm = True
            if song.view.selected_track != selected:
                song.view.selected_track = selected

        try:
            try:
                song.create_audio_track(-1)
            except Exception as error:
                if type(error).__name__ == "LimitationError" or "no room" in str(error).lower():
                    return None
                raise
            finally:
                new = [track for track in song.tracks if track not in before]
                if len(new) == 1:
                    track = new[0]
                    track.mute = True
                    if track.can_be_armed and track.arm:
                        track.arm = False
                restore()
            if len(new) != 1:
                raise Refused("room")
            track.name = order["title"]
            return track, self._claim(track, order, True)
        except Exception:
            # No step has elapsed. Even a failing create can have appended a track.
            new = [track for track in song.tracks if track not in before]
            if len(new) == 1 and _holds_only(new[0], order["file"]):
                self._delete(new[0])
            restore()
            raise

    def _delete(self, track, keep_known=False):
        """`keep_known`: Live's Undo can bring the track back, and then it is still ours."""
        token = next((note["id"] for mine, note in self.mine if mine == track), None)
        for index, other in enumerate(self.song.tracks):
            if other == track:
                self.song.delete_track(index)
                break
        self.mine = [mine for mine in self.mine if mine[0] != track]
        if token in self.book["tokens"]:
            self.book["tokens"].remove(token)
            if keep_known:
                self.book["old"] = (self.book.get("old", []) + [token])[-OLD:]
            self._save(self.song, self.book)

    def _spare(self, order):
        """The song that was used longest ago and may go."""
        spare = self._spares(order)
        if not spare:
            raise Refused("room")
        return min(spare, key=lambda one: one[0])[1]

    def _spares(self, order, older=True):
        """(last use, track) of each song that may go. It must be untouched, silent and not needed soon.

        older: also those of a version that didn't write down how it made them, or that they were put in on purpose."""
        takes = {take.get("song") for take in (self.take.takes() if self.take is not None else ())}
        keep = {*order["keep"], *order.get("preload", ()), *self.book.get("preload", ())}
        return [(note["used"], track) for track, note in self.mine
                if note.get("made") and (older or "set" in note) and track.mute and note["file"] not in (self.book["on"], order["file"])
                and note["file"] not in takes and note["file"][9:21] not in keep and self._untouched(track, note)]

    def _untouched(self, track, note):
        """The track is still as Third Hand made it, so nothing of the player's goes with it."""
        if (track.name != note["name"] or not _holds_only(track, note["file"]) or self._wrong(track, note)
                or note["follows"] or track.solo or track.can_be_armed and track.arm
                or getattr(track, "group_track", None) is not None):
            return False
        mixer = track.mixer_device
        if any(getattr(knob, "automation_state", 0) for knob in (mixer.volume, getattr(mixer, "panning", None), *mixer.sends)):
            return False
        now = [_output(track), _mix(track), track.color, track.current_monitoring_state]
        if "set" in note:
            same = now == note["set"]
        else:                                          # added before this was written down: Live's own values
            volume, pan, sends = now[1]
            same = volume == 0.85 and not pan and not any(sends)
        clip = self._clip(track, note)
        if "sound" in note:
            return same and _sound(clip) == note["sound"]
        return same and abs(getattr(clip, "gain", NORMAL) - NORMAL) < .001 and not (
            getattr(clip, "pitch_coarse", 0) or getattr(clip, "pitch_fine", 0))

    def _tidy(self, order):
        """The new song is on. The one before it, and those of requests that were overtaken, leave the set. The switch
        has just checked that no take runs and that Live stands still.

        Whatever goes wrong here, the switch has succeeded."""
        if not order["tidy"]:
            return
        try:
            self._read_notes()
            for _, track in self._spares(order, older=False):
                self._delete(track, keep_known=True)
        except Exception:
            log.warning("Third Hand couldn't remove a song that nobody needs", exc_info=True)

    def _mend(self, track, note):
        """Lets the recording play as it is: switched on, not looped, and warped only if it follows Live."""
        clip = self._clip(track, note)
        if clip is None:
            raise Refused("import")
        wanted = (("muted", False), ("looping", False), ("warping", note["follows"]))

        def right():
            return all([_put(clip, name, value) for name, value in wanted])

        if not right() and not (yield from self._until(right)):
            raise Refused("import")
        yield                                  # the length follows a moment after the warp switch
        self._check_owner(track, note)
        if self._clip(track, note) != clip or len(main_clips(track)) != 1:
            raise Refused("check", "changed")
        if note["long"] is None:
            beats, tempo = clip.end_time - clip.start_time, self.song.tempo
            if abs(beats * 60 / tempo - note["seconds"]) > 0.25 or abs(clip.loop_start) > 0.02:
                raise Refused("cut")
            note["long"], note["sound"] = [beats, tempo], _sound(clip)
            self._save(track, note)

    # The requests

    def _prepare(self, order):
        self._ready(order)
        found = self._find(order)
        if found is None:
            self._check_stranger(order)
            yield from self._add(order)
        elif self._wrong(*found) == "changed" and (found[0].mute or not self._busy()):
            yield from self._mend(*found)      # never the one that the player hears. Play puts it right
        self._may(order)

    def _load(self, order):
        self._ready(order)
        found = self._find(order)
        if found is None:
            self._check_stranger(order)
        self._others(order, found[0] if found else None)
        if found is None:
            found = yield from self._add(order)
        elif self._wrong(*found) == "changed":
            if order["stop"] and not found[0].mute:
                yield from self._stop(order)
            yield from self._mend(*found)
        if order["stop"]:
            yield from self._stop(order)       # only now, so the music goes on until the song is there
        followed = yield from self._renew(order, *found)
        yield from self._switch(order, *found)
        if followed:
            try:
                yield from self._follow(dict(order, on=True))
            except Refused as no:
                if no.args[0] != "warp":
                    raise                      # Else it plays at its own tempo now, and the phone shows that.
        self._settle(order)

    def _settle(self, order):
        """The song is on. The ones that nobody needs leave, the sounds get the key of this one, and then it may play."""
        self._tidy(order)
        if order["shift"]:
            try:
                self.shift(self.song, order["shift"])
            except Exception as error:         # The app sees it, asks again and tells the player what is wrong.
                log.warning("Third Hand couldn't set the key of a song: %s", error)
        if order["play"]:
            self._start_playing()

    def _renew(self, order, track, note):
        """The same recording with a better name and better numbers, because its analysis ended after it came into Live.

        What was played to a song lies in its old bars, so one with takes keeps them. True if the song followed Live's
        tempo: its warp markers lie on the old beats, so that has to begin again."""
        self._may(order)
        new = {key: order[key] for key in (("title",) if self._takes_of(note["file"]) else ("title", "bpm", "beats", "meter"))}
        if note.get("made") and track.name == note["name"] != order["title"]:
            track.name = order["title"]        # Until version 2.1 every name began with ours.
            new["name"] = track.name
        followed = note["follows"] and note["bpm"] != new.get("bpm", note["bpm"])
        note.update(new, follows=note["follows"] and not followed)  # The one in self.mine, so both stay the same.
        self._save(track, note)
        if followed:
            yield from self._mend(track, note)
        return followed

    def _better(self, order):
        """The analysis of the song that is on has ended. Nobody tapped, so a take that waits for Keep stays open."""
        self._ready(order)
        if getattr(self.take, "state", "idle") != "idle":
            raise Refused("take")
        order["agree"] = ["check", "other"]    # It is on already, with everything that is around it.
        if self.book["on"] == order["file"] and not self._takes_of(order["file"]) and self._find(order):
            yield from self._load(order)

    def _takes_of(self, file):
        """How many takes of a song the phone has in its list."""
        return sum(take["song"] == file and not take["gone"] for take in self.take.book.list()) if self.take is not None else 0

    def _check_stranger(self, order):
        """A familiar name alone cannot give us ownership. Only an explicit place can."""
        found = self._stranger(order)
        if found:
            raise Refused("found", plain(found[0].name, 24))

    def _place(self, order):
        self._ready(order)
        if self._find(order):
            yield from self._load(order)
            return
        stranger = self._stranger(order)
        if stranger is None:
            raise Refused("gone")
        track, clip, alone, copied = stranger
        if copied:
            raise Refused("two")
        if abs(clip.start_time) > 0.001:
            raise Refused("moved")
        if not alone:
            raise Refused("shared")
        self._others(order, track)
        if order["stop"]:
            yield from self._stop(order)
        yield from self._take_over(track, order)
        self._settle(order)

    def _take_over(self, track, order):
        """Makes a track ours that already has the recording. If that fails, it is the player's again, as before."""
        clip = [c for c in main_clips(track) if recording(c) == order["file"]][0]
        before = [(clip, name, getattr(clip, name)) for name in ("warping", "looping", "muted")]
        written = track.get_data(KEY, "")
        old = self.song.get_data(KEY, "")
        note = None
        try:
            note = self._claim(track, order, False)
            yield from self._mend(track, note)
            yield from self._switch(order, track, note)
        except Exception:
            if note is not None:
                self._read_notes()
                if not self.owns(track):
                    raise Refused("uncertain")
            self.mine = [mine for mine in self.mine if mine[0] != track]
            self.song.set_data(KEY, old)
            if track not in self.song.tracks:
                raise Refused("check", "gone")
            track.set_data(KEY, written)
            if clip not in main_clips(track) or not (yield from self._until(lambda: all([_put(*one) for one in before]))):
                raise Refused("uncertain")
            raise

    def _switch(self, order, track, note):
        """Turns one song on and all others off, with tempo, meter and bar 1. It works completely or not at all."""
        song = self.song
        self._may(order)                       # the last moment to take it back
        self._check_target(order, track, note)
        self.work[2] = "switch"
        before = [(mine, "mute", bool(mine.mute)) for mine, _ in self.mine]
        places = [(song, name, float(getattr(song, name))) for name in ("start_time", "current_song_time")
                  if hasattr(song, name)]
        speed = []
        another = self.book["on"] != note["file"]
        loop = [(song, "loop", bool(song.loop))] if another else []
        if another:
            self.hush()
        try:
            for mine, _ in self.mine:
                if mine != track and not mine.mute:
                    mine.mute = True
            for thing, name, _ in loop:        # It was for the song before, and this one would never get past it.
                setattr(thing, name, False)
            for thing, name, _ in places:
                setattr(thing, name, 0.0)
            at_start = yield from self._until(lambda: all(abs(getattr(song, name)) < 0.001 for _, name, _ in places))
            # Pressing Play uses start_time, but some versions of Live may show it late. Only Loop really moves it.
            if not at_start and (abs(song.current_song_time) >= 0.001 or getattr(song, "loop", False)):
                raise Refused("cue", "loop" if getattr(song, "loop", False) else "")
            self._may(order)
            self._check_target(order, track, note)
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
            self._may(order)
            self._check_target(order, track, note)
            if abs(song.current_song_time) > 0.001 or not self._only(track, note):
                raise Refused("switch")
            self._remember(track, note)
        except Exception:
            if not (yield from self._back(before, speed, places + loop)):
                raise Refused("uncertain")
            raise

    def _check_target(self, order, track, note):
        self._check_owner(track, note)
        why = self._wrong(track, note)
        if why and not (why == "routed" and "check" in order["agree"]):
            raise Refused("check", why)
        self._others(order, track)

    def _show_takes(self, file):
        if self.take is None:
            return
        try:
            self.take.show(file)
            self.take.leave()   # Keep a review only after the switch has succeeded.
        except Exception:
            log.warning("Third Hand couldn't switch the takes", exc_info=True)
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
            self._read_notes()    # A player may have removed a note or copied a track during the switch.
            done = [_put(*one) for one in before if self.owns(one[0])]
            done += [_put(*one) for one in speed]
            if all(done) and not self.running:
                done += [_put(*one) for one in places]
            return all(done)

        # A setter can queue a move and then raise. Queue its inverse even if Live still shows the old beat.
        if not speed and not self.running:
            for thing, name, value in places:
                setattr(thing, name, value)
        yield
        return (yield from self._until(right))

    def _remember(self, track, note):
        """Keep the review open until both notes and the new selection of takes are in place."""
        updated = dict(note, used=int(time.time()), out=_output(track))
        book = dict(self.book, on=note["file"])
        try:
            self._save(track, updated)
            self._save(self.song, book)
            self._show_takes(note["file"])
        except Exception:
            if not all([_restore_note(track, note), _restore_note(self.song, self.book)]):
                raise Refused("uncertain")
            raise
        self.book = book

    def _close(self, order):
        """No song is on afterwards, and the player's own set is as before."""
        self._ready(order)
        self.work[2] = "switch"
        previous = self.book["on"]
        before = [(mine, "mute", bool(mine.mute)) for mine, _ in self.mine]
        try:
            for mine, _ in self.mine:
                if not mine.mute:
                    mine.mute = True
            if not (yield from self._until(lambda: self._only(None))):
                raise Refused("switch")
            self._may(order)
            self.book["on"] = ""
            self._save(self.song, self.book)
            self._show_takes("")
        except Exception:
            restored = yield from self._back(before, [], [])
            self.book["on"] = previous
            if not restored or not _restore_note(self.song, self.book):
                raise Refused("uncertain")
            raise

    def _remove(self, order):
        """The player deletes this song on the phone, so its track leaves the set. Its takes stay on their own tracks."""
        self._read_notes()
        ours = [(track, note) for track, note in self.mine if note["file"] == order["file"]]
        on, other, takes = self.book["on"] == order["file"], self._stranger(order), self._takes_of(order["file"])
        if not (ours or on or other or takes):
            return                             # Nothing of it is here, so Live may go on playing.
        self._ready(order)
        if order["file"] in self.twice:
            raise Refused("two")
        if other:
            raise Refused("found", plain(other[0].name, 24))  # The recording goes too, and this track would be silent.
        if takes and "takes" not in order["agree"]:
            raise Refused("takes", str(takes))
        if "changed" not in order["agree"] and not all(note.get("made") and self._untouched(track, note) for track, note in ours):
            raise Refused("changed")
        if on:
            yield from self._close(order)
        for track, _ in ours:
            self._delete(track, keep_known=True)

    def _follow(self, order):
        """The active song follows Live's tempo, or keeps its own."""
        self._ready(order)
        self._look()
        if not self.active or self.active[0] is None or not self.owns(self.active[0]):
            raise Refused("gone")
        if self.active[2] not in ("", "muted", "soloed", "routed"):
            raise Refused("warp")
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
            self._may(order)
            self._check_owner(track, note)
            if self._clip(track, note) != clip:
                raise Refused("gone")
            if on and not (self._straight(clip, note) and self._whole(clip, dict(note, follows=True))):
                raise Refused("warp")
            note["follows"] = on
            self._save(track, note)
        except Exception as error:
            note["follows"] = was
            self._read_notes()
            if not self.owns(track) or self._clip(track, note) != clip:
                yield from self._until(lambda: _put(*before[1]))
                raise Refused("uncertain")
            restored = yield from self._until(lambda: all([_put(*one) for one in before]))
            if not restored or not _restore_note(track, note):
                raise Refused("uncertain")
            raise error

    def _straight(self, clip, note):
        """Live's warp markers lie on the beats of the song, so its bars stay where the chart has them."""
        markers = list(clip.warp_markers)
        return len(markers) > 1 and all(abs(m.beat_time - m.sample_time * note["bpm"] / 60) < 0.02 for m in markers)

    def _meter(self):
        return [self.song.signature_numerator, self.song.signature_denominator]
