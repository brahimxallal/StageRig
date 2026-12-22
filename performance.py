"""Arrangement control for the StageRig OSC receiver and the offline demo."""

import math
import re
import struct
import threading
import time
import wave
from pathlib import Path

_NOTES = "C C♯ D E♭ E F F♯ G A♭ A B♭ B".split()
_DEMO_CUES = (("Intro", 0), ("Verse", 16), ("Chorus", 48), ("Bridge", 80), ("Outro", 112))


def _prepare_click():
    """Write one 30 fps frame of guide audio without replacing an existing file."""
    path = Path.home() / "Music" / "StageRig" / "StageRig-sync-48k.wav"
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


class Performance:
    """Calls use the controller's lock. Delayed starts re-check the active rig."""

    def __init__(self, rig, demo=False):
        self.rig = rig
        self.demo = demo
        self.clap_id = 0
        self._timer = None
        self._number = 0
        self._last_tick = time.monotonic()
        self.reset()
        if demo:
            self.root, self.scale = 2, "Minor"
            self.transpose = 0
            self.can_shift = True
            self.send_names = ["Reverb", "Delay"]
            self.locators = [dict(index=i, name=name, time=beat)
                             for i, (name, beat) in enumerate(_DEMO_CUES)]

    def reset(self):
        self.schema = 1
        self.active_file = self.pending_file = None
        self._cancel_start()
        self._query_tick = 0
        self._bridge_until = 0.0
        self._import_deadline = 0.0
        self._record_deadline = 0.0
        self._native_bars = 0
        self._count_end = 0.0
        self._marker = 0.0
        self._clapper = self._flashed = False
        self.live_version = ""
        self.can_import = self.can_insert_pitch = False
        self.root, self.scale = None, ""
        self.can_shift = False
        self._forget_shift()
        self._sent = None
        self.numerator = self.denominator = 4
        self.locators = []
        self.song_time = 0.0
        self.recording = False
        self.metronome = False
        self.send_names = []
        self.take = "idle"
        self.error = ""

    # --- Transpose and octave ---
    # One key for the whole rig and one octave per keyboard. The Live set stores them in the devices named
    # StageRig Pitch, so they are read from there first and come back when a set is opened again.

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
        """Give armed sounds the shift of their keyboard, and keep every earlier StageRig Pitch in line."""
        if self.demo or not self.bridge or not self.can_shift or self.transpose is None:
            return
        message, wanted, missing, stale = [], {}, [], False
        for track in self.rig.shift_tracks() or ():
            index = track["index"]
            want = (self.transpose, self.octaves.get(track["bus"], 0))
            have = self._shifts.get(index, False)
            if have is None:
                continue  # Drums keep their notes.
            if have is False:
                if want == (0, 0) or not (track["arm"] or index in arming):
                    continue
                missing.append(index)
            stale = stale or have != want
            wanted[index] = want
            message += (index, *want)
        if not stale:
            self._sent = None
            return
        if message == self._sent and not again:
            return  # Live refused this one. Wait for the player to change something.
        self._sent = message
        self._number += 1
        self._pending = (self._number, time.monotonic() + 3, wanted)
        self.rig.send_osc("/stagerig/shift", self._number, *message)
        for index in missing:
            # A new device moves every rack one slot. Nothing may touch the old slots meanwhile.
            for key in [k for k in self.rig.device_params if k[0] == index]:
                del self.rig.device_params[key]
            self.rig.send_osc("/live/track/get/devices/name", index)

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
                raise ValueError("Install the StageRig bridge and restart Live to transpose.")
            if not self.can_shift:
                raise ValueError("Restart Live to finish the StageRig update.")
            if self.transpose is None:
                raise ValueError("Still reading your Live set. Try again in a moment.")
        self.error = ""
        # Phones send steps, so quick taps and two phones add up.
        if intent["type"] == "transpose":
            self.transpose = self._step(intent, self.transpose, 11)
        else:
            bus = intent.get("bus")
            if not any(t["bus"] == bus for t in self.rig.shift_tracks() or ()):
                raise ValueError("This keyboard is no longer in the Live set.")
            self.octaves[bus] = self._step(intent, self.octaves.get(bus, 0), 4)
        self.sync_shift(again=True)

    def has_drums_only(self, indices):
        return bool(indices) and all(self._shifts.get(i, False) is None for i in indices)

    @property
    def bridge(self):
        return self._bridge_until > time.monotonic()

    def snapshot(self):
        remaining = max(0, self._count_end - time.monotonic())
        return {
            "live_version": self.live_version,
            "bridge": self.bridge,
            "can_import": self.bridge and self.can_import,
            "can_insert_pitch": self.bridge and self.can_insert_pitch,
            "importing": bool(self._import_deadline),
            "locators": self.locators,
            "song_time": self.song_time,
            "beats_per_bar": self.numerator * 4 / self.denominator,
            "recording": self.recording,
            "metronome": self.metronome,
            "send_names": self.send_names,
            "take": self.take,
            "clap_id": self.clap_id,
            "count_in": math.ceil(remaining * self.rig.tempo / 60) if self.take == "countIn" else 0,
            "key": f"{_NOTES[self.root]} {self.scale}".strip() if self.root is not None else "",
            "can_shift": self.can_shift and (self.demo or self.bridge),
            "transpose": self.transpose if self.demo or self.bridge else None,
            "performance_error": self.error,
        }

    def sync(self):
        self.rig.send_osc("/stagerig/stat*")
        self.rig.send_osc("/stagerig/return*")
        self.rig.send_osc("/live/song/start_listen/beat")
        self.rig.send_osc("/live/song/start_listen/record_mode")
        self.rig.send_osc("/live/song/start_listen/metronome")
        self.rig.send_osc("/live/song/get/metronome")
        self.rig.send_osc("/live/application/get/version")
        self.rig.send_osc("/live/song/get/cue_points")
        self.rig.send_osc("/live/song/get/current_song_time")

    def poll(self):
        now = time.monotonic()
        if self.demo:
            if self.rig.is_playing:
                self.song_time += (now - self._last_tick) * self.rig.tempo / 60
            self._last_tick = now
            return self.rig.is_playing or self.take == "countIn"

        send = self.rig.send_osc
        send("/live/song/get/current_song_time")
        send("/live/song/get/record_mode")
        send("/live/song/get/is_playing")
        # An unmatched wildcard on stock AbletonOSC is silent.
        send("/stagerig/stat*")  # AbletonOSC '*' matches one or more characters.
        if self._query_tick % 3 == 0:
            if not self.live_version:
                send("/live/application/get/version")
            send("/stagerig/return*")
            for prop in ("cue_points", "root_note", "scale_name", "signature_numerator",
                         "signature_denominator", "metronome"):
                send("/live/song/get/" + prop)
            send("/live/song/get/track_data", 0, -1, "track.group_track")
        self._query_tick += 1
        if self._pending and now >= self._pending[1]:
            self._forget_shift()
            self.error = "Live didn't confirm the change. Check the transpose value."
            return True
        if self._import_deadline and now >= self._import_deadline:
            self._import_deadline = 0.0
            self.error = "Live didn't confirm the import. Check Arrangement before trying again."
            return True
        if self._record_deadline and now >= self._record_deadline:
            self._record_deadline = 0.0
            if self._pending_seek:
                retake = self._pending_seek[2]
                self._pending_seek = None
                self.take = "review" if retake else "idle"
                what = "Retake" if retake else "Recording"
                self.error = f"Live didn't confirm the playhead position. {what} cancelled."
                return True
            self.take = "idle"
            self.error = "Live didn't confirm recording. Check Arrangement Record."
            return True
        return self.take == "countIn"

    def receive(self, address, args):
        try:
            return self._receive(address, args)
        except (IndexError, TypeError, ValueError, OverflowError):
            # A truncated or malformed datagram must not stop OSC reception.
            return False

    def _receive(self, address, args):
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
        if address in ("/live/song/get/beat", "/live/song/get/current_song_time"):
            beat = float(args[0])
            if not math.isfinite(beat):
                return False
            if self._pending_seek and address == "/live/song/get/current_song_time":
                native, armed, retake = self._pending_seek
                self._pending_seek = None
                self.song_time = beat
                if (time.monotonic() >= self._record_deadline or abs(beat - self._marker) > 0.01 or self.rig.is_playing
                        or self.recording or armed != self._armed()):
                    self._record_deadline = 0.0
                    what = "Retake" if retake else "Recording"
                    self.error = f"Check the playhead and armed tracks. {what} cancelled."
                    self.take = "review" if retake else "idle"
                else:
                    self._begin_record(native)
                return True
            if self.song_time == beat:
                return False
            self.song_time = beat
            return True
        if address == "/live/song/get/record_mode":
            before = (self.recording, self.take)
            self.recording = bool(args[0])
            if self.recording and not self._pending_seek:
                self._record_deadline = 0.0
                if self.take == "recording":
                    self._flash()
            elif self.take == "recording" and not self._record_deadline:
                self.take = "review"
            return before != (self.recording, self.take)
        if address == "/live/song/get/metronome":
            before, self.metronome = self.metronome, bool(args[0])
            return before != self.metronome
        if address == "/stagerig/returns":
            if not args or args[0] != 1:
                return False
            # Live shows "A-Reverb" for the first return. The letter is noise on a phone.
            names = [str(name).removeprefix(f"{chr(65 + i)}-") for i, name in enumerate(args[1:])]
            before, self.send_names = self.send_names, names
            return before != names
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

        if address == "/stagerig/counting" and args == [0] and self.take == "countIn":
            if self._timer is None and not self._pending_seek and self.recording:
                self.take = "recording"
                self._flash()
                return True
        if address == "/stagerig/stat_schema":
            self.schema = int(args[0])
            return True
        if address == "/stagerig/status" and len(args) >= 6 and args[0] == 1:
            before = (self.bridge, self.can_import, self.can_insert_pitch, self.can_shift, self.transpose,
                      dict(self.octaves), self.take)
            self._bridge_until = time.monotonic() + 4
            self.can_import, self.can_insert_pitch = bool(args[1]), bool(args[2])
            self._native_bars = {1: 1, 2: 2, 3: 4}.get(args[3], 0)
            self.can_shift = len(args) >= 8 and args[7] == 2
            if self.can_shift:
                self._read_shift(args[8:])
            slots_changed = False
            if len(args) >= 7:
                slots = {0: args[6] >= 1, 1: args[6] >= 2}
                slots_changed = slots != getattr(self.rig, "send_slots_ok", None)
                self.rig.send_slots_ok = slots
            if (self.take == "countIn" and self._timer is None and not self._pending_seek
                    and self.recording and not args[4]):
                self.take = "recording"
                self._flash()
            return slots_changed or before != (self.bridge, self.can_import, self.can_insert_pitch, self.can_shift,
                                               self.transpose, self.octaves, self.take)
        if address in ("/stagerig/import_v2", "/stagerig/import", "/stagerig/shift", "/stagerig/panic", "/stagerig/clapper"):
            if address in ("/stagerig/import", "/stagerig/import_v2"):
                if args[0]==1 and self._import_deadline:
                    self.active_file=self.pending_file
                self.pending_file=None
                self._import_deadline = 0.0
                self.rig.send_osc("/live/song/get/tempo")
            if args[0] != 1:
                self.error = str(args[1])
                if address == "/stagerig/shift":
                    self._forget_shift()  # Nothing changed, so read the real values back.
                    self.rig.send_osc("/stagerig/stat*")
            elif address == "/stagerig/shift" and self._pending and args[1] == self._pending[0]:
                self._shifts.update(self._pending[2])
                self._pending = None
            return True
        return False

    def _cancel_start(self):
        self._pending_seek = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _armed(self):
        return {i for i, track in self.rig.raw_tracks.items() if track.get("arm")}

    def _flash(self):
        if self._clapper and not self._flashed:
            self.clap_id += 1
            self._flashed = True

    def _start(self, bars, retake, clapper, from_start=False):
        if self.recording or self.rig.is_playing or self.take != ("review" if retake else "idle"):
            raise ValueError("Stop playback and finish the current take first.")
        armed = self._armed()
        if not armed:
            raise ValueError("Arm a track before recording.")
        if type(bars) is not int or bars not in (0, 1, 2, 4):
            raise ValueError("Choose a count-in of 0, 1, 2 or 4 bars.")
        if clapper and not self.demo:
            if not self.bridge or not self.can_import:
                raise ValueError("This Live setup can't add a sync guide.")
            _prepare_click()
        self._clapper, self._flashed = clapper, False
        if not retake:
            self._marker = 0.0 if from_start else max(0.0, self.song_time)
        seek = retake or from_start
        self.error = ""
        self.take = "countIn"
        seconds = self.numerator * 4 / self.denominator * 60 / self.rig.tempo
        native = self._native_bars if self.bridge else 0
        delay = max(0, bars - native) * seconds
        if seek:
            if self.demo:
                self.song_time = self._marker
            else:
                # A stopped transport may apply seeks only on the next Live tick.
                # Never resume recording until Live confirms the exact marker.
                self.rig.send_osc("/live/song/set/current_song_time", float(self._marker))
                delay = max(0.25, delay)
        self._count_end = time.monotonic() + delay + native * seconds
        if delay == 0:
            self._begin_record(native)
            return

        def fire():
            with self.rig.lock:
                if self._timer is not timer:
                    return
                self._timer = None
                stale = not self.demo and time.monotonic() - self.rig.last_rx_mono > 3
                if (stale or not self.rig.connected or self.rig.is_playing or
                        self.recording or armed != self._armed()):
                    self.error = "The rig changed during count-in. Check Live and try again."
                    self.take = "review" if retake else "idle"
                elif seek and not self.demo:
                    self._pending_seek = (native, armed, retake)
                    self._record_deadline = time.monotonic() + 2
                    self.rig.send_osc("/live/song/get/current_song_time")
                else:
                    self._begin_record(native)
                self.rig._schedule_broadcast()

        timer = self._timer = threading.Timer(delay, fire)
        timer.daemon = True
        timer.start()

    def _begin_record(self, native):
        self._marker = max(0.0, self.song_time)
        self.rig.send_osc("/live/song/set/record_mode", 1)
        # start_playing would discard the playhead and use the insert marker.
        self.rig.send_osc("/live/song/continue_playing")
        self.rig.send_osc("/live/song/get/record_mode")
        self.take = "countIn" if native else "recording"
        if self.demo:
            self._last_tick = time.monotonic()
            self.recording = self.rig.is_playing = True
            self._flash()
        else:
            self._record_deadline = max(time.monotonic(), self._count_end) + 3

    def _stop(self):
        if self._timer is not None or self._pending_seek:
            self._cancel_start()
            self._record_deadline = 0.0
            self.take = "idle"
            return
        self.rig.send_osc("/live/song/stop_playing")
        if self.recording or self.take in ("countIn", "recording"):
            self.rig.send_osc("/live/song/set/record_mode", 0)
        if self.take in ("countIn", "recording"):
            self.take = "review" if self.take == "recording" else "idle"
        self._record_deadline = 0.0
        self.recording = self.rig.is_playing = False

    def panic(self):
        self._cancel_start()
        self._record_deadline = 0.0
        self.take = "idle"
        self.recording = False
        self.rig.send_osc("/live/song/set/record_mode", 0)
        self.rig.send_osc("/live/song/stop_all_clips")
        if self.bridge:
            self.rig.send_osc("/stagerig/panic", 1)

    def perform(self, intent):
        kind = intent.get("type")
        send = self.rig.send_osc
        if kind == "jumpLocator":
            index = intent.get("index")
            if type(index) is not int or not 0 <= index < len(self.locators):
                raise ValueError("This locator is no longer in Live.")
            if self.recording or self.take in ("countIn", "recording"):
                raise ValueError("Finish recording before jumping.")
            send("/live/song/cue_point/jump", index)
            if self.demo:
                self.song_time = next(c["time"] for c in self.locators if c["index"] == index)
                self._last_tick = time.monotonic()
        elif kind == "toStart":
            if self.recording or self.take in ("countIn", "recording"):
                raise ValueError("Finish recording before jumping.")
            self._seek(0.0)
        elif kind == "metronome":
            self.metronome = intent.get("on") is True
            send("/live/song/set/metronome", int(self.metronome))
        elif kind == "play":
            if self.take in ("countIn", "recording") or self.recording:
                raise ValueError("Finish the take before starting playback.")
            send("/live/song/continue_playing")
            if self.demo:
                self._last_tick = time.monotonic()
                self.rig.is_playing = True
        elif kind in ("stop", "stopTake"):
            self._stop()
        elif kind in ("recordTake", "retake"):
            self._start(intent.get("bars", 2), kind == "retake", intent.get("clapper") is True,
                        intent.get("from") == "start")
        elif kind == "keepTake":
            if self.take != "review":
                raise ValueError("Stop the take before keeping it.")
            if self._flashed and not self.demo:
                if not self.bridge:
                    raise ValueError("Reconnect Live to add the sync guide.")
                send("/stagerig/clapper", float(self._marker))
            self.take = "idle"
            # Play then starts with the take, not after it. Never jump while Live is playing.
            if not self.rig.is_playing:
                self._seek(self._marker)
        elif kind in ("transpose", "octave"):
            self._change_shift(intent)
        else:
            return False
        return True

    def _seek(self, beat):
        self.rig.send_osc("/live/song/set/current_song_time", float(beat))
        self.song_time = float(beat)  # A Record tapped before Live reports back must not use the old place.
        if self.demo:
            self._last_tick = time.monotonic()

    def jump_section(self, time):
        """Seek to a reviewed Studio section without using Live's locator toggle."""
        with self.rig.lock:
            if not self.rig.connected or self.demo:
                raise ValueError("Connect Live before jumping.")
            if self.recording or self.take in ("countIn", "recording"):
                raise ValueError("Finish recording before jumping.")
            if type(time) not in (float, int) or not 0 <= time <= 1576800:
                raise ValueError("Invalid section position.")
            self.rig.send_osc("/live/song/set/current_song_time", float(time))

    def import_wav(self, path, bpm, chart=None):
        with self.rig.lock:
            if self._import_deadline:
                raise ValueError("Live is already importing a WAV.")
            if self.rig.is_playing or self.recording or self.take in ("countIn", "recording"):
                raise ValueError("Stop recording and playback first.")
            if not 20 <= float(bpm) <= 999 or not Path(path).is_file():
                raise ValueError("Check the Studio file and tempo.")
            self.error = ""
            if not self.bridge or not self.can_import:
                if not chart:
                    raise ValueError("Drag the Studio WAV into Arrangement, or enable the StageRig bridge.")
                self.rig.send_osc("/live/song/set/tempo",float(bpm))
                self.active_file=Path(path).name
                self.error="Tempo sent. Drag the WAV into Arrangement at bar 1."
                return
            self.pending_file = Path(path).name if chart else None
            if chart and self.schema>=2:
                label=re.sub("[^ -~]", "", "StageRig: "+chart["title"])[:48]
                self.rig.send_osc("/stagerig/import_v2",Path(path).name,float(bpm),*chart["time_signature"],label)
            elif chart and chart["time_signature"] != [4,4]:
                raise ValueError("Update the StageRig bridge for this meter.")
            else:
                self.rig.send_osc("/stagerig/import", Path(path).name, float(bpm))
            self._import_deadline = time.monotonic() + 10
