"""Arrangement control for the Third Hand OSC receiver and the offline demo."""

import json
import math
import random
import struct
import time
import wave
from pathlib import Path

from api import Refused
from demo_take import DemoTake
from library import own_folder
from set_songs import find_songs, song_at, take_plan

_NOTES = "C C♯ D E♭ E F F♯ G A♭ A B♭ B".split()
_DEMO_CUES = (("Intro", 0), ("Verse", 16), ("Chorus", 48), ("Bridge", 80), ("Outro", 112))


def _prepare_click():
    """Write one 30 fps frame of guide audio without replacing an existing file."""
    path = own_folder(Path.home() / "Music") / "StageRig-sync-48k.wav"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as output, wave.open(output, "wb") as wav:
            wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            samples = [int(22000 * math.exp(-i / 240) * math.sin(math.pi * i / 20))
                       for i in range(1600)]
            wav.writeframes(struct.pack("<1600h", *samples))
    except FileExistsError:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != 3244:
            raise ValueError("Move the existing StageRig-sync-48k.wav before using the guide.")


# What the script in Live says about the song, and what AbletonOSC calls it. The rest of the program reads the latter.
_FACTS = {"playing": "is_playing", "recording": "record_mode", "click": "metronome", "tempo": "tempo", "beat": "current_song_time",
          "top": "signature_numerator", "bottom": "signature_denominator", "root": "root_note", "scale": "scale_name"}
_LISTENED = ("beat", "record_mode", "metronome", "tempo", "is_playing")  # AbletonOSC reports these when it was told to.
UPDATE = "Close Ableton Live and open it again to finish the update."
_BOOK_TAPS = {"openTake": "open", "renameTake": "rename", "deleteTake": "delete", "undoTake": "undelete",
              "recapture": "recapture"}
_TAKE_TAPS = ("recordTake", "retake", "stopTake", "keepTake", "replayTake")
FILM_WAIT = 5  # Seconds the camera phone has for its first picture.
FADE = 1.0     # Seconds that a take of only a part goes on after its last bar. The video fades out there.
STEMS_WAIT = 3  # Seconds that the parts of a sound may take. After that the video gets the whole mix alone.
_TAKE_RANK = {"countIn": 0, "recording": 1, "playing": 2, "review": 2, "idle": 3}


class Performance:
    """Calls use the controller's lock. The bridge inside Live runs the take; this follows it."""

    def __init__(self, rig, demo=False):
        self.rig = rig
        self.demo = demo
        self.clap_id = 0
        self._number = 0
        # A bridge can outlive this server, so ids must not start where they started last time.
        self._request = random.randrange(1, 1 << 29)
        self._demo = DemoTake(self) if demo else None
        # The take survives reset(): Live going quiet or "Sync Live" must not forget it.
        self.take, self.playing = "idle", False
        self._loop, self._looped = None, False  # Song, start and end of a part that was asked to repeat, and whether Live has begun it.
        self.take_step = self._rolls = 0
        self._take_id = 0
        self._span = (0.0, -1.0, "")  # start, end and song of the take
        self._view = "arrangement"    # Where Live records it. "session": into the slots of the Session
        self._waiting = None          # A record or redo that Live has not answered with a take yet.
        self._tapped = None           # The last stop, keep or replay: (action, id, deadline)
        self._choices = {}            # id: (flash, keep at the end)
        self._over = set()            # Ids that are finished. Late reports about them are ignored.
        self._told = set()            # (id, state) whose message was shown.
        self._has_takes = demo        # The bridge can run takes.
        self._film_wait = None        # A record or redo that waits for the camera: (kind, intent, film, deadline)
        self._film = None             # The film of the running take: [film, take id, take has begun]
        self._filmed = None, None     # The last film that was kept, and its take.
        self._sounds = {}             # Takes whose sound we still ask Live for: id: [film, times asked]
        self._stems = {}              # Sounds that are here, but not all of their parts: id: what take_sound() will get
        self._again = 0               # The take whose sound Live records once more, for the video that it has
        self.book = None              # The takes that Live's set remembers, newest first. None: not told yet.
        self._deleted = 0             # The take that was deleted last. Only that one can come back from the phone.
        self._opening = 0             # An older take that Live was asked to open.
        self._away = {}               # Videos that have to follow their takes: number: deleted or not
        self.film_failed = ""         # Why the camera didn't start. The player decides how to go on.
        self.keys, self.new_keys = {}, False  # Song: [key, {keyboard: octave}] as the player left it, and whether the file is older.
        self.reset()
        if demo:
            self.book = []
            self.root, self.scale = 2, "Minor"
            self.transpose = 0
            self.can_shift = True
            self.send_names = ["Reverb", "Delay"]
            self.locators = [dict(index=i, name=name, time=beat)
                             for i, (name, beat) in enumerate(_DEMO_CUES)]

    def reset(self):
        self._query_tick = 0
        self._bridge_until = self._take_until = 0.0
        self._status_alone = 0
        self.script = None            # What the script in Live says about itself. None until we know.
        self._answered = None         # When Live answered for the first time without a word of it
        self.view = ""                # What Live shows: "session" or "arrangement"
        self._tells = False           # The script tells everything about the song by itself. An older one has to be asked.
        self._listens, self._silent = False, 0
        self._cue_key, self._cue_parts = None, (None, {})
        self._told_update = False
        self._count_end = 0.0
        self._located = None          # (id, beat, until): the place just asked for.
        self._play_id = 0
        self.live_version = ""
        self.can_import = self.can_insert_pitch = False
        self.can_sound = False        # The bridge can record Live's sound for a video.
        self.root, self.scale = None, ""
        self.can_shift = False
        self._forget_shift()
        self._song = None             # The song that key and octaves belong to, "" without one. None until Live has told us.
        self.keys.pop("", None)
        self._sent = None
        self.numerator = self.denominator = 4
        self.locators = []
        self.set_clips([])
        self._clip_parts = self._book_parts = (0, {})
        self.book = None
        self.song_time = 0.0
        self.recording = False
        self.metronome = False
        self.send_names = []
        self.error = ""

    def _send(self, address, *args):
        (self._demo.send if self.demo else self.rig.send_osc)(address, *args)

    @property
    def old_script(self):
        """Live still runs a script from before version 3. It knows tracks only by their place."""
        return self.script is not None and not self.script["script"]

    @property
    def can(self):
        """What the script in Live can do there. One from before version 3 can nothing of it."""
        return self.script["can"] if self.script else ()

    def need(self, what):
        """Refuse what the script in Live can't do, with what helps."""
        if self.script is None or not self.rig.picture:
            raise Refused("Still reading your Live set. Try again in a moment.", "waiting_for_live", 503, retry=1)
        if what not in self.can:
            if self.old_script or self.update_waits:
                raise Refused(UPDATE, "waiting_for_live", 503, retry=2)
            raise ValueError("This version of Ableton Live can't do that.")

    # --- Transpose and octave ---
    # One key for the whole rig and one octave per keyboard. The Live set stores them in the devices named
    # Third Hand Pitch, so they are read from there first and come back when a set is opened again.
    # They belong to the song that is on. What the player chose for a song is kept on this PC.

    def _forget_shift(self):
        self.transpose = None      # None until Live has told us.
        self.octaves = {}          # Keyboard ID: octave
        self._shifts = {}          # Track: (key, octave) in Live, or None for drums
        self._pending = None       # (number, deadline, wanted) of an unconfirmed change

    def _read_shift(self, args):
        """Take over what Live reports, unless a newer change is still on its way there."""
        if self._pending:
            return
        self._shifts = {args[i]: None if args[i + 1] == 99 else (args[i + 1], args[i + 2])
                        for i in range(0, len(args) - 2, 3)}
        tracks = self.rig.shift_tracks()
        if tracks is None:
            return  # Keyboards are not known yet.
        # Armed sounds are what the player hears, so they win over the rest.
        for track in sorted(tracks, key=lambda t: not t["arm"]):
            shift = self._shifts.get(track["index"])
            if shift:
                if self.transpose is None:
                    self.transpose = shift[0]
                self.octaves.setdefault(track["bus"], max(-4, min(4, shift[1])))
        if self.transpose is None:
            self.transpose = 0
        for track in tracks:
            self.octaves.setdefault(track["bus"], 0)
        self.sync_shift()

    def sync_shift(self, arming=(), again=False):
        """Give armed sounds the shift of their keyboard, and keep every earlier Third Hand Pitch in line."""
        if not self.rig.picture or not self.bridge or not self.can_shift or self.transpose is None:
            return
        if self.old_script and not again:
            return  # The script of version 2.1 knows tracks only by place. Only a tap may be worth that risk.
        wanted = self._wanted(self.transpose, self.octaves, arming)
        if not wanted:
            self._sent = None
            return
        message = [n for index, want in wanted.items() for n in (index, *want)]
        if message == self._sent and not again:
            return  # Live refused this one. Wait for the player to change something.
        self._sent = message
        self._number += 1
        self._pending = (self._number, time.monotonic() + 3, wanted)
        self._send("/stagerig/shift", self._number, *(message if self.old_script else [self._wish(wanted)]))

    def _wanted(self, key, octaves, arming=()):
        """{track: (key, octave)} of all sounds that need our effect or have it already. Empty if all of them are right."""
        wanted, stale = {}, False
        for track in self.rig.shift_tracks() or ():
            index = track["index"]
            want = (key, octaves.get(track["bus"], 0))
            have = self._shifts.get(index, False)
            if have is None:
                continue  # Drums keep their notes.
            if have is False:
                if want == (0, 0) or not (track["arm"] or index in arming):
                    continue
            stale = stale or have != want
            wanted[index] = want
        return wanted if stale else {}

    def _wish(self, wanted):
        controls = self.rig.picture.controls
        rows = [[controls[index, "arm"], *want] for index, want in wanted.items()]
        return json.dumps({"i": self.rig.picture.instance, "v": rows}, separators=(",", ":"))

    def tuned(self, song):
        """What Live has to change for the key and the octaves of a song. The request that loads it takes this along, so that
        its first note is in tune already. "" if there is nothing to change."""
        wanted = self.rig.picture and self._wanted(*self.keys.get(song, (0, {})))
        text = self._wish(wanted) if wanted else ""
        return text if len(text) < 1500 else ""  # One packet has to take it all. More than a hundred sounds follow right after.

    def song_is_on(self, song):
        """Which song is on in Live, "" for none. A song starts at 0, or where the player left it."""
        if song == self._song or self.transpose is None or self.recording or self.old_script:
            return  # Live tells it again every second.
        first, self._song = self._song is None, song
        if first and song not in self.keys:
            return self._keep_shift()  # The set was saved like this.
        self.transpose, octaves = self.keys.get(song, (0, {}))
        self.octaves = dict(octaves)
        self.sync_shift()
        self.rig._schedule_broadcast()

    def _keep_shift(self):
        if self._song is None:
            return
        self.keys[self._song] = [self.transpose, {bus: octave for bus, octave in self.octaves.items() if octave}]
        self.new_keys = True

    def _step(self, intent, value, limit):
        if intent.get("reset") is True:
            return 0
        step = intent.get("step")
        if type(step) is not int or step not in (-1, 1):
            raise ValueError("Choose one step up or down.")
        return max(-limit, min(limit, value + step))

    def _change_shift(self, intent):
        if not self.demo:
            if not self.bridge:
                raise Refused("Close Ableton Live and open it again, then try once more. If it stays, open Third Hand on the PC.",
                              "waiting_for_live", 503, retry=2)
            if not self.can_shift:
                raise Refused("Close and reopen Ableton Live once. If this stays, open Third Hand on the PC.",
                              "waiting_for_live", 503, retry=2)
            if self.transpose is None or not self.rig.picture:
                raise Refused("Still reading your Live set. Try again in a moment.", "waiting_for_live", 503, retry=1)
        self.error = ""
        # Phones send steps, so quick taps and two phones add up.
        if intent["type"] == "transpose":
            self.transpose = self._step(intent, self.transpose, 11)
        else:
            bus = intent.get("bus")
            if not any(t["bus"] == bus for t in self.rig.shift_tracks() or ()):
                raise ValueError("This keyboard is no longer in the Live set.")
            self.octaves[bus] = self._step(intent, self.octaves.get(bus, 0), 4)
        self._keep_shift()
        self.sync_shift(again=True)

    def has_drums_only(self, indices):
        return bool(indices) and all(self._shifts.get(i, False) is None for i in indices)

    @property
    def bridge(self):
        return self._bridge_until > time.monotonic()

    # --- Songs ---

    def set_clips(self, rows):
        """Arrangement clips as the bridge lists them: [track, start, end, source, flags]."""
        self.clips = rows
        self._songs_key = None

    def songs(self):
        armed = self._armed()
        key = (self.rig.tempo, self.numerator, self.denominator, armed,
               tuple((c["name"], c["time"]) for c in self.locators))
        if key != self._songs_key:
            self._songs_key = key
            self._songs = find_songs(key[4], self.clips, armed, self.rig.tempo, self._bar())
        return self._songs

    def _bar(self):
        return self.numerator * 4 / self.denominator

    def _prepared(self):
        live = getattr(getattr(self.rig, "songs", None), "live", None)
        return live.span() if live else None

    def _plan(self, origin, part=None):
        span = self._prepared()
        if part is not None:
            return self._part_plan(span, part)
        if span:  # A prepared song lies alone from bar 1, and the end of its recording is known.
            return {"name": span["title"], "start": -1.0 if origin == "playhead" else 0.0, "end": float(span["end"]),
                    "limit": -1.0, "quiet": 2.0, "sure": True}
        cues = [(c["name"], c["time"]) for c in self.locators]
        return take_plan(self.songs(), cues, self.song_time, origin, self.rig.tempo)

    def _part_plan(self, span, part):
        """The player picked the first and the last bar on the chart, and the take stops by itself."""
        song, start, end = (part.get(key) if isinstance(part, dict) else None for key in ("song", "start", "end"))
        if not span or song != span["id"] or any(type(beat) not in (int, float) for beat in (start, end)) \
                or not 0 <= start < end <= span["end"] + .01:
            raise ValueError("Choose the part again.")
        # The song goes on a moment longer, so that the video can fade out without losing the last beat.
        over = end < span["end"] - .01
        return {"name": span["title"], "start": float(start), "end": float(end), "quiet": 2.0, "sure": True,
                "limit": end + FADE * self.rig.tempo / 60 if over else -1.0}

    def _song_name(self, beat):
        song = song_at(self.songs(), beat)
        return song.name if song else ""

    def set_send_names(self, names):
        """Live shows "A-Reverb" for the first return. The letter is noise on a phone."""
        names = [str(name).removeprefix(f"{chr(65 + i)}-") for i, name in enumerate(names)]
        before, self.send_names = self.send_names, names
        return before != names

    # --- Snapshot ---

    @property
    def can_record(self):
        return self.demo or (self.rig.connected and self._take_until > time.monotonic())

    def snapshot(self):
        start, end, song = self._span
        plan = self._plan("start") if self.can_record else None
        remaining = max(0.0, self._count_end - time.monotonic()) if self.take == "countIn" else 0
        if self._loop and self.rig.is_playing and self._loop[0] == (self._prepared() or {}).get("id"):
            self._looped = True
        elif self._looped:  # A loop ends with its playback or its song, whoever stopped it.
            self._loop, self._looped = None, False
        return {
            "looping": self._looped and list(self._loop[1:]),
            "live_version": self.live_version,
            "bridge": self.bridge,
            "can_import": self.bridge and self.can_import,
            "can_insert_pitch": self.bridge and self.can_insert_pitch,
            "locators": self.locators,
            "song_time": self.song_time,
            "beats_per_bar": self._bar(),
            "recording": self.recording,
            "metronome": self.metronome,
            "send_names": self.send_names,
            "take": "countIn" if self._film_wait else self.take,
            "film_failed": self.film_failed,
            "take_step": self.take_step,
            "takes": self._takes_view(),
            "take_info": None if self.take == "idle" else
            {"playing": self.playing, "song": song, "start": start, "end": None if end < 0 else end, "view": self._view},
            "plan": plan and {"song": plan["name"], "start": plan["start"],
                              "end": None if plan["end"] < 0 else plan["end"], "sure": plan["sure"]},
            "can_record": self.can_record,
            "can_rehearse": self.demo or bool(getattr(getattr(self.rig, "picture", None), "can_rehearse", False)),
            "set_songs": [{"name": s.name, "start": s.start, "end": s.end} for s in self.songs()],
            "clap_id": self.clap_id,
            "count_in": round(remaining, 2),
            "key": f"{_NOTES[self.root]} {self.scale}".strip() if self.root is not None else "",
            "can_shift": self.can_shift and (self.demo or self.bridge),
            "transpose": self.transpose if self.demo or self.bridge else None,
            "performance_error": self.error,
            "live": self._live(),
        }

    def _live(self):
        """What runs in Live, and what the phones may offer there. None until it is known."""
        if not self.rig.connected or self.script is None:  # The demo has no script either.
            return None
        version = self.script["live"] or [int(number) for number in self.live_version.split(".") if number]
        return {"script": self.script["script"], "major": version[0] if version else 0, "version": ".".join(map(str, version)),
                "view": self.view, "can": self.script["can"], "update": UPDATE if self.update_waits else ""}

    def script_health(self):
        """The same for /api/health, with the errors that the script survived."""
        live, script = self._live(), self.script or {}
        state = "silent" if live is None else "restart_live" if self.update_waits else "ok" if live["script"] else "old"
        return dict(live or {}, state=state, faults=script.get("faults", 0), last_fault=script.get("fault", ""))

    @property
    def update_waits(self):
        """The newest script lies on the disk, but Live still runs another one. Only a restart of Live changes that."""
        done = getattr(self.rig, "osc_install", {})
        return bool(self.script is not None and done.get("fingerprint") and self.script.get("files") != done["fingerprint"]
                    and done.get("status") in ("already_installed", "updated", "installed_offline", "live_running"))

    # --- Messages from Live ---

    def sync(self):
        self._clip_parts = self._book_parts = (0, {})  # A restarted Live counts its readings from the start again.
        self._tells, self._listens, self._silent = False, False, 0
        self._send("/stagerig/stat*")
        self._send("/stagerig/t*kes")  # Not "takes": an older bridge would answer that with an error.
        self._send("/stagerig/clips")
        self._send("/stagerig/return*")
        self._send("/stagerig/soun*")

    def _ask_osc(self):
        """With an older script, or with AbletonOSC alone, Live has to be asked for everything about the song."""
        self._silent += 1
        if self._silent == 1:
            return  # The first answer of a newer one may still be on its way.
        if not self._listens:
            self._listens = True
            for what in _LISTENED:
                self._send("/live/song/start_listen/" + what)
        for what in ("current_song_time", "record_mode", "is_playing"):
            self._send("/live/song/get/" + what)
        if self._silent % 3 == 2:
            if not self.live_version:
                self._send("/live/application/get/version")
            for what in ("cue_points", "root_note", "scale_name", "signature_numerator", "signature_denominator", "metronome"):
                self._send("/live/song/get/" + what)

    def poll(self):
        """Once a second. Returns True if the phones need a new picture."""
        now = time.monotonic()
        changed = False
        if self._waiting and now >= self._waiting["deadline"]:
            self._give_up("Live didn't confirm recording. Check Live and try again.")
            changed = True
        if self._film_wait and now >= self._film_wait[3]:
            self._no_film("The camera did not start.")
            changed = True
        self._move_videos()
        if self.demo:
            return changed

        send = self._send
        if self.book is None and self._has_takes and self._query_tick % 3 == 0:
            send("/stagerig/t*kes")
        for take_id in list(self._sounds):
            self._ask_sound(take_id)
        for take_id in list(self._stems):
            self._ask_stems(take_id)
        # An unmatched wildcard on stock AbletonOSC is silent.
        send("/stagerig/stat*")  # AbletonOSC '*' matches one or more characters.
        if not self._tells:
            self._ask_osc()
        if self._query_tick % 3 == 0:
            if not self.can_sound:
                send("/stagerig/soun*")
            if not getattr(self.rig, "follows", False):
                send("/stagerig/return*")
                send("/live/song/get/track_data", 0, -1, "track.group_track")
        self._query_tick += 1
        if self.update_waits and not self._told_update:
            self._told_update, self.error = True, UPDATE
            return True
        if self._pending and now >= self._pending[1]:
            self._forget_shift()
            self.error = "Live didn't confirm the change. Check the transpose value."
            return True
        return changed or self.take == "countIn"

    def unpack(self, address, args):
        """The script puts into one packet what AbletonOSC sends in nine. Returns those: [(address, args)]."""
        if address == "/stagerig/stat_live":
            facts = json.loads(args[1])
            if facts["cues"] != self._cue_key:
                self._send("/stagerig/cues")
            return [("/live/song/get/" + what, [facts[name]]) for name, what in _FACTS.items() if name in facts]
        if address == "/stagerig/cues":
            data = json.loads(args[1])
            key, got = self._cue_parts
            got = {**(got if key == data["key"] else {}), data["part"]: data["cues"]}
            self._cue_parts = data["key"], got
            if len(got) == data["parts"]:
                self._cue_key = data["key"]
                return [("/live/song/get/cue_points", [x for part in sorted(got) for cue in got[part] for x in cue])]
        return []

    def receive(self, address, args):
        try:
            return self._receive(address, args)
        except (IndexError, KeyError, AttributeError, TypeError, ValueError, OverflowError):
            # A truncated or malformed datagram must not stop OSC reception.
            return False

    def _receive(self, address, args):
        if self.script is None and address in ("/stagerig/status", "/live/song/get/record_mode"):
            # Not after some answers: at the start several come at once, and can get lost together.
            self._answered = self._answered or time.monotonic()
            if time.monotonic() - self._answered > 2:
                self._know_script({})
        if address == "/live/application/get/version":
            version = f"{int(args[0])}.{int(args[1])}"
            changed = self.live_version != version
            self.live_version = version
            return changed
        if address == "/live/song/get/cue_points":
            if len(args) % 2:
                return False
            cues = [dict(index=i // 2, name=str(args[i]), time=float(args[i + 1]))
                    for i in range(0, len(args), 2)]
            # Live indexes by creation order. Keep that ID for /cue_point/jump.
            cues.sort(key=lambda cue: cue["time"])
            if cues == self.locators or any(not math.isfinite(c["time"]) for c in cues):
                return False
            self.locators = cues
            return True
        if address == "/live/song/get/track_data":
            names = self.rig.last_track_sig
            if not names or len(args) != len(names):
                return False
            changed = False
            for idx, group in enumerate(args):
                label = names[group] if isinstance(group, int) and 0 <= group < len(names) else ""
                track = self.rig.raw_tracks.get(idx)
                if track and track.get("group", "") != label:
                    track["group"] = label
                    changed = True
            return changed
        if address in ("/live/song/get/beat", "/live/song/get/current_song_time", "/stagerig/position"):
            return self._read_position(float(args[0]))
        if address == "/live/song/get/record_mode":
            before, self.recording = self.recording, bool(args[0])
            return before != self.recording
        if address == "/live/song/get/metronome":
            before, self.metronome = self.metronome, bool(args[0])
            return before != self.metronome
        if address == "/stagerig/returns":
            return bool(args) and args[0] == 1 and self.set_send_names(args[1:])
        if address.startswith("/live/song/get/"):
            before = (self.root, self.scale, self.numerator, self.denominator)
            if address == "/live/song/get/root_note" and 0 <= int(args[0]) < 12:
                self.root = int(args[0])
            elif address == "/live/song/get/scale_name":
                self.scale = str(args[0])
            elif address == "/live/song/get/signature_numerator" and 0 < int(args[0]) <= 99:
                self.numerator = int(args[0])
            elif address == "/live/song/get/signature_denominator" and 0 < int(args[0]) <= 64:
                self.denominator = int(args[0])
            return before != (self.root, self.scale, self.numerator, self.denominator)

        if address == "/stagerig/stat_script":
            return self._know_script(json.loads(args[1]))
        if address == "/stagerig/stat_live":
            before, self.view = self.view, str(json.loads(args[1])["view"])
            self._tells = True
            if self._listens:  # It was late. Now everything comes twice.
                self._listens = False
                for what in _LISTENED:
                    self._send("/live/song/stop_listen/" + what)
            return before != self.view
        if address == "/stagerig/stat_shift":
            picture, data = self.rig.picture, json.loads(args[1])
            if not picture or data["i"] != picture.instance:
                return False
            place = {control: index for (index, _), control in picture.controls.items()}
            before = self.transpose, dict(self.octaves)
            self._read_shift([n for number, *shift in data["v"] if number in place for n in (place[number], *shift)])
            return before != (self.transpose, self.octaves)
        if address == "/stagerig/stat_take":
            return self._read_take(args)
        if address == "/stagerig/clips":
            return self._read_clips(args)
        if address == "/stagerig/takes":
            return self._read_book(args)
        if address == "/stagerig/sound":
            return self._read_sound(args)
        if address == "/stagerig/stems":
            return self._read_stem(args)
        if address == "/stagerig/set":
            # A new picture of the set: the clips may have moved with the tracks. The caller reads on.
            if json.loads(args[1])["part"] == 1:
                self._send("/stagerig/clips")
            return False
        if address in ("/stagerig/take", "/stagerig/locate", "/stagerig/play"):
            return args[0] == 0 and self._refused(args[1], str(args[2]))
        if address == "/stagerig/status" and len(args) >= 6 and args[0] == 1:
            before = (self.bridge, self.can_import, self.can_insert_pitch, self.can_shift, self.transpose,
                      dict(self.octaves))
            self._bridge_until = time.monotonic() + 4
            self.can_import, self.can_insert_pitch = bool(args[1]), bool(args[2])
            self.can_shift = len(args) >= 8 and args[7] == 2
            if self.can_shift and self.old_script:
                self._read_shift(args[8:])
            slots_changed = False
            if len(args) >= 7:
                slots = {0: args[6] >= 1, 1: args[6] >= 2}
                slots_changed = slots != getattr(self.rig, "send_slots_ok", None)
                self.rig.send_slots_ok = slots
            # Three status answers without a take between them: an older bridge, which can't run takes.
            self._status_alone += 1
            gone = self._status_alone == 3 and self._has_takes
            if gone:
                self._has_takes = False
                self._waiting = None
                self._set_take("idle", False, 0)
            return gone or slots_changed or before != (self.bridge, self.can_import, self.can_insert_pitch,
                                                       self.can_shift, self.transpose, self.octaves)
        if address in ("/stagerig/shift", "/stagerig/panic"):
            if args[0] != 1:
                self.error = str(args[1])
                if address == "/stagerig/shift":
                    self._forget_shift()  # Nothing changed, so read the real values back.
                    self._send("/stagerig/stat*")
            elif address == "/stagerig/shift" and self._pending and args[1] == self._pending[0]:
                self._shifts.update(self._pending[2])
                self._pending = None
            return True
        return False

    def _know_script(self, said):
        before, self.script = self.script, {"script": "", "live": None, "can": [], **said}
        if self.script["live"]:
            self.live_version = ".".join(map(str, self.script["live"][:2]))
        return before != self.script

    def _read_position(self, beat):
        if not math.isfinite(beat):
            return False
        if self._located and time.monotonic() < self._located[2] and not self.rig.is_playing \
                and abs(beat - self._located[1]) > .01:
            return False  # An answer from before the move.
        if self.song_time == beat:
            return False
        self.song_time = beat
        return True

    def _read_clips(self, args):
        if args[0] != 1:
            return False
        data = json.loads(args[1])
        key, part, parts, rows = data["key"], data["part"], data["parts"], data["clips"]
        rows = [[int(t), float(start), float(end), int(source), int(flags)]
                for t, start, end, source, flags in rows]
        newest, got = self._clip_parts
        if key < newest:
            return False  # A late part of an older reading.
        if key > newest:
            got = {}
        got[part] = rows
        self._clip_parts = (key, got)
        if len(got) < parts:
            return False
        rows = [row for number in sorted(got) for row in got[number]]
        if rows == self.clips:
            return False
        self.set_clips(rows)
        return True

    def _read_book(self, args):
        if args[0] != 1:
            return False
        data = json.loads(args[1])
        key, got = self._book_parts
        if data["key"] < key:
            return False
        got = dict(got) if data["key"] == key else {}
        got[data["part"]] = [
            {"id": int(t["id"]), "name": str(t["name"])[:60], "at": int(t["at"]), "song": str(t["song"]), "gone": bool(t["gone"]),
             "start": float(t["start"]), "end": float(t["end"]), "on": bool(t["on"]),
             "edited": bool(t.get("edited")), "view": str(t.get("view", ""))} for t in data["takes"]]
        self._book_parts = data["key"], got
        if len(got) < data["parts"]:
            return False
        book = [take for part in sorted(got) for take in got[part]]
        before, self.book = self.book, book
        was = {take["id"]: take["gone"] for take in before or ()}
        for take in book:
            if was.get(take["id"], False) != take["gone"]:
                self._away[take["id"]] = take["gone"]
        self._move_videos()
        return book != before

    def _move_videos(self):
        camera = self.rig.camera
        for number, gone in list(self._away.items()) if camera else ():
            if camera.put_away(number, gone):
                del self._away[number]

    def _takes_view(self):
        """The takes of the song that is on, newest first. A take that was just deleted stays for Undo."""
        if self.book is None:
            return None
        span, camera = self._prepared(), self.rig.camera
        song = span["song"] if span else ""
        return [{**{key: take[key] for key in ("id", "name", "at", "start", "end", "on", "gone")},
                 "open": take["id"] == self._take_id and self.take == "review",
                 "video": bool(camera and camera.has_video(take["id"])),
                 **{key: take[key] for key in ("edited", "view") if take[key]}}
                for take in self.book if take["song"] == song and (not take["gone"] or take["id"] == self._deleted)]

    def _book_tap(self, kind, intent):
        number = intent.get("id")
        take = next((t for t in self.book or () if t["id"] == number), None)
        if take is None or type(number) is not int:
            raise ValueError("This take isn't in the list any more.")
        if self._busy():
            raise ValueError("Finish the take first.")
        more = ()
        if kind in ("openTake", "recapture"):
            if self.rig.is_playing and not self.playing:
                raise ValueError("Stop playback first.")
            if kind == "recapture":
                self._capture_again(number)
            self._move_on()
            self._opening = number
            self._over.discard(number)
        elif kind == "renameTake":
            name = intent.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Type a name for the take.")
            more = (name.strip()[:60],)
        elif kind == "deleteTake":
            self._deleted = number
        self._tap_once(_BOOK_TAPS[kind], number, *more)

    def _read_take(self, args):
        """The bridge says where the take stands. Its word counts, unless it is older than what we know."""
        ok, take_id, state, start, end, wait, message = args[:7]
        view = str(args[7]) if len(args) > 7 else "arrangement"  # An older bridge knows only that one.
        start, end, wait = float(start), float(end), float(wait)
        if ok != 1 or state not in _TAKE_RANK or not all(map(math.isfinite, (start, end, wait))):
            return False
        could = self.can_record
        self._take_until = time.monotonic() + 4
        self._has_takes, self._status_alone = True, 0
        changed = could != self.can_record
        waiting = self._waiting
        if waiting:
            # A Redo that failed at once comes back as the first take, with the reason.
            failed = message and waiting["action"] == "redo" and take_id == self._take_id
            if take_id != waiting["id"] and not failed:
                return changed  # Sent before Live had our request.
            self._waiting = None
            if failed:
                waiting, self._span = None, waiting["before"][2]
            elif waiting["action"] == "record" and self._take_id:
                self._over.add(self._take_id)  # The bridge kept it before recording again.
        elif take_id:
            now = "playing" if self.playing else self.take
            late = take_id == self._take_id and _TAKE_RANK[state] < _TAKE_RANK[now]
            opened = take_id == self._opening and state == "playing"  # It was over, and now it is open again.
            if state != "idle" and not opened and (late or take_id in self._over):
                return changed

        previous = (self.take, self.playing, self._take_id, self._span, self._view)
        song = self._span[2]
        if waiting:
            song = waiting["song"]
        elif take_id != self._take_id or not take_id:
            song = self._song_name(start)
        self._span, self._view = (start, end, song), view
        if state == "idle":
            self._over.update(i for i in (take_id, self._take_id) if i)
        elif self.take in ("countIn", "recording") and self._take_id and take_id != self._take_id and not waiting:
            self._over.add(self._take_id)  # A cancelled or empty Redo went back to the take before.
        if state == "countIn":
            until = time.monotonic() + wait
            again = previous[0] == "countIn" and previous[2] == take_id and self._count_end
            self._count_end = min(until, self._count_end) if again else until
        entered = state == "recording" and (previous[0] != "recording" or previous[2] != take_id)
        if entered and self._choices.get(take_id, (False,))[0]:
            self.clap_id += 1
        self._set_take("review" if state == "playing" else state, state == "playing", take_id)
        if self._opening and take_id == self._opening and state in ("playing", "review"):
            self._opening = 0
            if self.rig.camera:
                self._filmed = self.rig.camera.show_take(take_id), take_id
        if not message:
            self._told.discard((take_id, state))
        elif (take_id, state) not in self._told:
            self._told.add((take_id, state))
            self.error = message
            changed = True
        return changed or previous != (self.take, self.playing, self._take_id, self._span, self._view)

    def _set_take(self, take, playing, take_id):
        if (take, playing, take_id) != (self.take, self.playing, self._take_id):
            self.take_step += 1
            self._tapped = None
        self.take, self.playing, self._take_id = take, playing, take_id
        if self._film and not self._waiting:
            if take_id == self._film[1] and take in ("recording", "review"):
                self._film[2] = True
            if take not in ("countIn", "recording"):
                film, number, begun = self._film
                self._film = None
                begun = begun and (take == "idle" or take_id == number)  # An empty Redo fell back to the take before.
                self.rig.camera.cut(film, begun)  # A take that was cancelled while counting in leaves no video.
                if begun:
                    self._filmed = film, number
                if begun and not self.demo:
                    self._sounds[number] = [film, 0]
                    self.rig.camera.wants_sound(film)
                    self._ask_sound(number)

    def _give_up(self, message):
        """Live did not take a record or redo: show what was there before."""
        take, playing, self._span = self._waiting["before"]
        self._waiting = None
        self._set_take(take, playing, self._take_id)
        self.take_step += 1
        self.error = message

    def _refused(self, number, message):
        if self._waiting and number == self._waiting["id"]:
            self._give_up(message)
        elif self._tapped and number == self._tapped[1]:
            what, camera, self._tapped = self._tapped[0], self.rig.camera, None
            if what[0] == "recapture":
                self._sounds.pop(what[1], None)
            elif what[0] == "open" and camera and camera.has_video(what[1]):
                self._filmed = camera.show_take(what[1]), what[1]  # Live has only the last takes, but its video is here.
            self.error = message
        elif self._located and number == self._located[0]:
            self._located = None
            self.error = message
            self._send("/live/song/get/current_song_time")
        elif number == self._play_id:
            self._loop, self._looped = None, False
            self.error = message
        else:
            return False
        return True

    # --- The camera phone ---
    # Its first picture comes before Live counts in, so the video always covers the whole take.

    def _film_first(self, kind, intent):
        """True if this record or redo has to wait for the camera."""
        camera = self.rig.camera
        if intent.get("film") is not True or not camera or not camera.expected():
            return False
        trouble = camera.trouble()
        if trouble:
            self._no_film(trouble)
            return True
        song = self._span[2] if kind == "retake" else self._plan("start")["name"]
        film, number = self._filmed
        again = {"instead": film} if film and kind == "retake" and number == self._take_id else {}
        self._film_wait = (kind, intent, camera.roll(song, **again), time.monotonic() + FILM_WAIT)
        self.take_step += 1
        return True

    def _no_film(self, why):
        self._stop_waiting()
        self.film_failed = why
        self.take_step += 1

    def _stop_waiting(self):
        if self._film_wait:
            film, self._film_wait = self._film_wait[2], None
            self.rig.camera.cut(film, False)

    def film_started(self, film):
        """The camera is filming. Everything is checked again, because Live may have moved on meanwhile."""
        if not self._film_wait or self._film_wait[2] != film:
            return
        kind, intent, _, _ = self._film_wait
        self._film_wait = None
        try:
            self._begin(kind, intent, film)
        except ValueError as e:
            self.error = str(e)
        if not self._film:
            self.rig.camera.cut(film, False)
        self.take_step += 1

    # --- The sound of a film ---
    # Live records the whole mix, and next to it each instrument, the song and the effects on their own if it can.

    def _capture_again(self, number):
        """Live is about to play this take once more, so that the video it has gets the sound that Live makes now."""
        camera = self.rig.camera
        film = camera and camera.has_video(number) and camera.show_take(number)
        if not film:
            raise ValueError("This take has no video.")
        self._again, self._sounds[number] = number, [film, 0]

    def _ask_sound(self, number):
        film, asked = self._sounds[number]
        if number == self._again and self.playing:
            return  # Live still plays the take for it.
        if not self.can_sound or asked >= 15:
            del self._sounds[number]
            self._no_sound(number, film, "Live did not answer." if self.can_sound else
                           "Close and reopen Ableton Live once. If this stays, open Third Hand on the PC.")
            return
        self._sounds[number][1] += 1
        self._send("/stagerig/sound", number)

    def _no_sound(self, number, film, why):
        if number == self._again:
            self.error = "The video keeps the sound it had. " + why
        else:
            self.rig.camera.no_sound(film, why)

    def _read_sound(self, args):
        """Where Live put the sound of a filmed take, or why there is none."""
        now = time.perf_counter()
        if args[0] != 1:
            return False
        self.can_sound = True
        number, text = args[1], args[2]
        if number not in self._sounds or not text:
            return False
        report = json.loads(text)
        film, _ = self._sounds.pop(number)
        if "why" in report:
            self._no_sound(number, film, str(report["why"])[:100])
            self._have_sound(number)
            return True
        # Both clocks are the one of Windows. If they ever aren't, the way of this message is the only link.
        lag = now - float(report["now"])
        count = max(0, min(int(report.pop("parts", 0)), 64))
        self._stems[number] = dict(film=film, report=report, ahead=0.0 if -.001 < lag < .5 else lag, song=self._prepared(),
                                   missing=set(range(count)), parts={}, until=time.monotonic() + STEMS_WAIT)
        self._ask_stems(number)
        return True

    def _ask_stems(self, number):
        """The parts come one by one, because they don't fit into one packet. The video doesn't wait long for them."""
        sound = self._stems[number]
        late = sound["missing"] and time.monotonic() >= sound["until"]
        if sound["missing"] and not late:
            for place in sorted(sound["missing"]):
                self._send("/stagerig/stems", number, place)
            return
        del self._stems[number]
        parts, report = sound["parts"], sound["report"]
        if parts and not late:
            report["stems"] = [parts[place] for place in sorted(parts)]
        self.rig.camera.log("take-sound", parts=len(parts), late=bool(late), alone=str(report.pop("alone", ""))[:100])
        self.rig.camera.take_sound(sound["film"], report, sound["ahead"], lambda: self._have_sound(number),
                                   lambda: self._bar_lines(sound["song"]))

    def _read_stem(self, args):
        number, place, text = args[1:4]
        sound = self._stems.get(number)
        if not sound or place not in sound["missing"]:
            return False
        sound["parts"][place] = json.loads(text)
        sound["missing"].discard(place)
        if not sound["missing"]:
            self._ask_stems(number)
        return True

    def _have_sound(self, number):
        """Live can take its extra tracks away again."""
        self._send("/stagerig/sound", number, 1)

    def _bar_lines(self, song):
        """The bars of a song that keeps its own free timing, as soon as it was heard. None: they are those of Live. This may read
        the disk."""
        chart = song and self.rig.songs.chart(song["id"])
        return [beat for beat, _ in chart["map"]] if chart and not chart["lock"] and len(chart["map"]) > 1 else None

    # --- Taps ---

    def _armed(self):
        return frozenset(i for i, track in self.rig.raw_tracks.items() if track.get("arm"))

    def _ask(self, address, *values):
        self._request += 1
        self._send(address, self._request, *values)
        return self._request

    def _bars(self, intent):
        bars = intent.get("bars", 2)
        if type(bars) is not int or bars not in (0, 1, 2, 4):
            raise ValueError("Choose a count-in of 0, 1, 2 or 4 bars.")
        return bars

    def _flash_wanted(self, intent):
        if intent.get("clapper") is not True:
            return False
        if not self.demo:
            if not self.bridge or not self.can_import:
                raise ValueError("This Live setup can't add a sync guide.")
            _prepare_click()
        return True

    def _move_on(self):
        """Who goes on somewhere else keeps the take. Only Keep itself also brings the sync guide."""
        flash, after = self._choices.get(self._take_id, (False, 0))
        if self.take == "review" and flash:
            self._ask("/stagerig/take", "keep", 1, after)
            return True

    def _start_take(self, action, values, span, choices, film):
        """Send record or redo and show the count-in at once."""
        self._film = film and [film, self._request + 1, False]
        if film and self.can_sound:
            values += (1,)
        before = (self.take, self.playing, self._span)
        self._forget_loop()
        self.error = ""
        self._count_end = 0.0
        self._tapped = None
        # Waiting is set first, because the demo answers at once.
        self._waiting = dict(id=self._request + 1, action=action, deadline=time.monotonic() + 3,
                             before=before, song=span[2])
        self._choices[self._request + 1] = choices
        self.take, self.playing, self._span = "countIn", False, span
        self.take_step += 1
        self._opening = 0
        if film:
            self.rig.camera.belongs(film, self._request + 1)
        self._ask("/stagerig/take", action, *values)

    def _tap_once(self, action, *values):
        """A repeated tap, or one from a second phone, is sent only once until Live reacts."""
        what = (action, *values) if action in _BOOK_TAPS.values() else action  # In the list, each take is on its own.
        if self._tapped and self._tapped[0] == what and time.monotonic() < self._tapped[2]:
            return
        self.error = ""
        self._tapped = (what, self._request + 1, time.monotonic() + 3)
        self.take_step += 1
        self._ask("/stagerig/take", action, *values)

    def _take_tap(self, kind, intent):
        rolling = self.take in ("countIn", "recording") or self._film_wait
        # Tapped on an old picture. Only Stop means the same during the whole take.
        step = intent.get("step", self.take_step)
        if step != self.take_step and not (kind == "stopTake" and rolling and type(step) is int
                                            and self._rolls <= step < self.take_step):
            return
        if kind in ("recordTake", "retake"):
            if not rolling:
                self.film_failed = ""
                self._rolls = self.take_step + 1
                self._begin(kind, intent)
        elif kind == "stopTake":
            if self._film_wait or self.film_failed:
                self._stop_waiting()
                self.film_failed = ""
                self.take_step += 1
            elif rolling or self.playing:
                self._tap_once("stop")
        elif kind == "keepTake":
            if rolling:
                raise ValueError("Stop the take before keeping it.")
            if self.take == "review":
                flash, after = self._choices.get(self._take_id, (False, 0))
                self._tap_once("keep", int(flash), after)
                if not after and self._take_id:
                    # Keep puts the playhead at the start. A Record tapped right away must not plan from the end.
                    self.song_time = self._span[0]
                    self._located = (0, self.song_time, time.monotonic() + .5)
        elif self.take == "review" and not self.playing:
            self._tap_once("replay")

    def _begin(self, kind, intent, film=None):
        """Check a record or redo, let the camera go first, then start it."""
        if kind == "retake":
            if self.take != "review":
                raise ValueError("There is no take to redo.")
            flash = self._flash_wanted(intent)
            after = self._choices.get(self._take_id, (False, 0))[1]
            if film or not self._film_first(kind, intent):
                self._start_take("redo", (self._bars(intent),), self._span, (flash, after), film)
        else:
            self._record(intent, film)

    def _record(self, intent, film):
        if not self.can_record:
            raise ValueError("Close and reopen Ableton Live once, then record. If this stays, open Third Hand on the PC.")
        if self.rig.is_playing and not self.playing:
            raise ValueError("Stop playback first.")
        if not self._armed():
            raise ValueError("No sound is on. Tap one on Stage, then record.")
        bars = self._bars(intent)
        flash = self._flash_wanted(intent)
        origin = "playhead" if intent.get("from") == "playhead" and not intent.get("part") else "start"
        plan = self._plan(origin, intent.get("part"))
        if not film and self._film_first("recordTake", intent):
            return
        start = self.song_time if plan["start"] < 0 else plan["start"]
        self._move_on()
        values = (plan["start"], plan["end"], plan["limit"], plan["quiet"], bars)
        self._start_take("record", values, (start, plan["end"], plan["name"]),
                         (flash, int(origin == "playhead")), film)

    def _stop(self):
        self._forget_loop()
        if self._has_takes and (self.take in ("countIn", "recording") or self.playing):
            self._tap_once("stop")
            return
        self._send("/live/song/stop_playing")
        if self.recording:
            self._send("/live/song/set/record_mode", 0)
        self.recording = self.rig.is_playing = False

    def _forget_loop(self):
        """A loop that was asked for and stopped before Live began it. One that plays ends with the playback."""
        if not self._looped:
            self._loop = None

    def panic(self):
        self._forget_loop()
        for number in (self._take_id, self._waiting and self._waiting["id"]):
            if number:
                self._over.add(number)
        self._waiting = None
        self._stop_waiting()
        self.film_failed = ""
        self._set_take("idle", False, self._take_id)
        self.recording = False
        self._send("/live/song/set/record_mode", 0)
        self._send("/live/song/stop_all_clips")
        if self.bridge:
            self._send("/stagerig/panic", 1)

    def _busy(self):
        # With the bridge, record armed in Live while stopped is no take: Play switches it off.
        return self._film_wait or self.take in ("countIn", "recording") or (
            self.recording and (self.rig.is_playing or not self._has_takes))

    def perform(self, intent):
        kind = intent.get("type")
        if kind in ("jumpLocator", "toStart"):
            if kind == "jumpLocator":
                index = intent.get("index")
                if type(index) is not int or not 0 <= index < len(self.locators):
                    raise ValueError("This locator is no longer in Live.")
            if self._busy():
                raise ValueError("Finish recording before jumping.")
            if kind == "toStart":
                song = song_at(self.songs(), self.song_time)
                self._locate(song.start if song and self._has_takes else 0.0)
                return True
            beat = next(c["time"] for c in self.locators if c["index"] == index)
            if self._has_takes and (self.playing or not self.rig.is_playing):
                self._locate(beat)
            else:
                # While Live plays, its launch quantization decides when to jump.
                self._send("/live/song/cue_point/jump", index)
        elif kind == "metronome":
            self.metronome = intent.get("on") is True
            self._send("/live/song/set/metronome", int(self.metronome))
        elif kind == "play":
            if self._busy():
                raise ValueError("Finish the take before starting playback.")
            if not self.rig.is_playing:
                self._loop, self._looped = None, False
            if intent.get("part") is not None:
                if self.rig.is_playing:
                    raise ValueError("Stop playback before playing a part.")
                if not self.demo and not getattr(getattr(self.rig, "picture", None), "can_rehearse", False):
                    raise ValueError("Close and reopen Ableton Live once, then tap Play. If this stays, open Third Hand on the PC.")
                span = self._prepared()
                plan = self._part_plan(span, intent["part"])
                self._move_on()
                self._loop = (span["id"], plan["start"], plan["end"]) if intent.get("loop") is True else None
                self._play_id = self._ask("/stagerig/play", plan["start"], plan["end"],
                                          int(intent.get("loop") is True), span["song"])
                return True
            if not self._has_takes:
                self._send("/live/song/continue_playing")
                return True
            # -1 is Live's own playhead, which is more exact than the last beat the phone got.
            beat = -1.0
            if self._located and time.monotonic() < self._located[2]:
                beat = float(self._located[1])
            if self._move_on() and beat < 0:
                beat = float(self.song_time)
            self._play_id = self._ask("/stagerig/play", beat)
        elif kind == "stop":
            self._stop()
        elif kind in _BOOK_TAPS:
            self._book_tap(kind, intent)
        elif kind in _TAKE_TAPS:
            self._take_tap(kind, intent)
        elif kind in ("transpose", "octave"):
            self._change_shift(intent)
        else:
            return False
        return True

    def _locate(self, beat):
        """Put the playhead there, so that the next Play or Record starts there."""
        beat = float(beat)
        if self._has_takes:
            self._move_on()
            self._located = (self._request + 1, beat, time.monotonic() + .5)
            self._ask("/stagerig/locate", beat)
        else:
            self._send("/live/song/set/current_song_time", beat)
        self.song_time = beat  # A Record tapped before Live reports back must not use the old place.
