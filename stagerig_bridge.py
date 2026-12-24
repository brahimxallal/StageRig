"""Third Hand extensions to AbletonOSC. Runs inside Live, without app dependencies."""

from functools import partial
import re
import socket
import struct
import time

try:  # Inside Live these files are a package.
    from .stagerig_follow import Follow
    from .stagerig_take import OURS, Take, add_audio
    from .stagerig_songs import Songs, music_folder
except ImportError:
    from stagerig_follow import Follow
    from stagerig_take import OURS, Take, add_audio
    from stagerig_songs import Songs, music_folder


OWN = "Third Hand Pitch", "StageRig Pitch"  # The second one is from version 2.0. It gets the new name with its next change.
DRUMS = 99  # Sent in place of a key for tracks that must never be transposed.


def _own_pitch(track):
    """The one Pitch effect Third Hand may change. Every other device belongs to the player."""
    return next((d for d in track.devices if d.class_name == "MidiPitcher" and d.name.startswith(OWN)), None)


def _knob(device, track):
    # Class IDs and original names survive renaming and localised labels.
    knob = next((p for p in device.parameters if p.original_name == "Pitch"), None)
    if knob is None or not knob.is_enabled or not device.is_active:
        raise ValueError("Turn on the Third Hand Pitch effect on " + track.name + " in Live.")
    return knob


def _is_drums(track):
    return any(getattr(d, "can_have_drum_pads", False) for d in track.devices)


def _label(key, octave):
    # Two numbers share one knob, so the name keeps them apart when the set is opened again.
    return OWN[0] + (" (key %+d, octave %+d)" % (key, octave) if key or octave else "")


def _read_shift(track, device):
    knob = next((p for p in device.parameters if p.original_name == "Pitch"), None)
    value = int(round(knob.value)) if knob is not None else 0
    match = re.search(r"\(key ([+-]\d+), octave ([+-]\d+)\)$", device.name)
    key, octave = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
    if key + 12 * octave != value:
        # Someone turned the knob in Live. Report what is heard.
        octave = int(value / 12)
        key = value - 12 * octave
    return key, octave


def _status(manager, song, args):
    shifts = []
    for index, track in enumerate(song.tracks):
        if not track.has_midi_input:
            continue
        if _is_drums(track):
            shifts += (index, DRUMS, 0)
        else:
            device = _own_pitch(track)
            if device is not None:
                shifts += (index,) + _read_shift(track, device)
    return (
        1,
        int(any(hasattr(t, "create_audio_clip") for t in song.tracks)),
        int(any(hasattr(t, "insert_device") for t in song.tracks)),
        int(getattr(song, "count_in_duration", 0)),
        int(getattr(song, "is_counting_in", False)),
        999,  # Version 2.0 beta 2 and older read one shared pitch here.
        len(getattr(song, "return_tracks", ())),
        2,  # From here on: track, key and octave for each Third Hand Pitch.
    ) + tuple(shifts)


def _returns(manager, song, args):
    """Names of the return tracks, so the phone can label its send sliders."""
    return (1,) + tuple(track.name for track in getattr(song, "return_tracks", ()))


def _shift(manager, song, args):
    """Set key and octave on several tracks. Changes all of them or none."""
    if len(args) % 3 != 1 or any(type(a) is not int for a in args):
        raise ValueError("Update Third Hand on this PC.")
    plan = []
    for index, key, octave in zip(args[1::3], args[2::3], args[3::3]):
        if not (0 <= index < len(song.tracks) and abs(key) <= 11 and abs(octave) <= 4):
            raise ValueError("The Live set changed. Try again.")
        track = song.tracks[index]
        if not track.has_midi_input or _is_drums(track):
            continue
        device = _own_pitch(track)
        if device is None:
            if not key and not octave:
                continue
            first = track.devices[0] if len(track.devices) else None
            # An untouched Pitch at the start is how older versions of Live provide one.
            if (first is not None and first.class_name == "MidiPitcher" and first.is_active
                    and first.name == getattr(first, "class_display_name", "Pitch") and not _knob(first, track).value):
                device = first
            elif not hasattr(track, "insert_device"):
                raise ValueError("Add a Pitch MIDI effect at the start of " + track.name + " in Live.")
        if device is not None:
            _knob(device, track)
        plan.append((track, device, key, octave))

    inserted, changed = [], []
    try:
        for track, device, key, octave in plan:
            if device is None:
                before = len(track.devices)
                track.insert_device("Pitch", 0)
                if len(track.devices) != before + 1 or track.devices[0].class_name != "MidiPitcher":
                    raise ValueError("Live couldn't add Pitch to " + track.name + ".")
                device = track.devices[0]
                inserted.append((track, device))
            knob = _knob(device, track)
            changed.append((device, device.name, knob, knob.value))
            # Skip what is already right, so Live's undo history stays short.
            if device.name != _label(key, octave):
                device.name = _label(key, octave)
            if knob.value != key + 12 * octave:
                knob.value = key + 12 * octave
    except Exception:
        for device, name, knob, value in changed:
            device.name = name
            knob.value = value
        for track, device in inserted:
            if len(track.devices) and track.devices[0] == device:
                track.delete_device(0)
        raise
    return (1, args[0])


def _all_notes_off(manager):
    # The control surface can reach its assigned MIDI output only.
    for channel in range(16):
        manager._send_midi((0xB0 | channel, 64, 0))   # Sustain off
        manager._send_midi((0xB0 | channel, 123, 0))  # All notes off


def _import_wav(manager, song, args):
    # Only consume completed local Studio renders. Never accept paths over OSC.
    if (len(args) != 2 or type(args[1]) not in (int, float)
            or not re.fullmatch(r"StageRig-[0-9a-f]{12}\.wav", str(args[0]))):
        raise ValueError("Choose a finished Third Hand WAV.")
    root = music_folder()
    path = root / args[0]
    bpm = float(args[1])
    if not (20 <= bpm <= 999 and path.is_file() and path.resolve().parent == root.resolve()):
        raise ValueError("Check the Studio file and tempo.")
    add_audio(song, path, 0.0, "Third Hand cover", bpm)
    return (1,)


class Voice:
    """Sends to Third Hand at once. AbletonOSC's own socket would suffer on Windows while Third Hand is closed."""

    def __init__(self):
        self.asked = None  # When Third Hand last asked for anything
        self.socket = None

    def say(self, address, *values):
        if self.asked is None or time.perf_counter() - self.asked > 5:
            return
        tags, data = ",", b""
        for value in values:
            if isinstance(value, str):
                tags += "s"
                data += self._text(value)
            else:
                tags += "f" if isinstance(value, float) else "i"
                data += struct.pack(">" + tags[-1], value)
        if self.socket is None:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.socket.setblocking(False)
        try:
            self.socket.sendto(self._text(address) + self._text(tags) + data, ("127.0.0.1", 11001))
        except OSError:
            pass  # Third Hand was just closed. It asks again when it is back.

    @staticmethod
    def _text(text):
        data = text.encode("utf-8", "replace")
        return data + b"\0" * (4 - len(data) % 4)


class Pump:
    """AbletonOSC looks at its inbox every 100 ms. We look every 10 ms, so that a tap is heard at once."""

    def __init__(self, osc, parts, voice):
        self.osc, self.parts, self.voice = osc, parts, voice
        self.busy = False
        self.timer = None

    def start(self, manager):
        try:
            self.osc._socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)  # A big set is many packets.
        except (AttributeError, OSError):
            pass
        try:
            manager.register_disconnectable(self)
        except AttributeError:
            pass
        try:
            import Live
            self.timer = Live.Base.Timer(callback=self.run, interval=10, repeat=True)
            self.timer.start()
        except Exception:
            self.timer = None
            self._with_ticks(manager)

    def _with_ticks(self, manager):
        def tick():
            if self.parts:
                self.run()
                manager.schedule_message(1, tick)

        if hasattr(manager, "schedule_message"):
            manager.schedule_message(1, tick)

    def run(self):
        if self.busy:
            return
        self.busy = True
        # Live stops a timer for good when its callback fails. One broken part must not stop the others.
        for work in [self.osc.process] + [part.step for part in self.parts]:
            try:
                work()
            except Exception:
                pass
        self.busy = False

    def disconnect(self):
        """Live drops the script: another set, or the control surface was switched off."""
        if self.timer is not None:
            self.timer.stop()
        for part in self.parts:
            try:
                part.close()
            except Exception:
                pass
        self.parts = []
        if self.voice.socket is not None:
            self.voice.socket.close()


def attach(manager):
    """Register only on a successful AbletonOSC startup."""
    osc = getattr(manager, "osc_server", None)
    if osc is None:
        return
    voice = Voice()
    take, follow = Take(manager, voice.say), Follow(manager, voice.say)

    def role(track):
        if track.name in OURS or track == take.sound.track:
            return "private"
        if take.owns(track):
            return "backing" if songs.active and songs.active[0] == track and not track.mute else "private"
        return "group" if getattr(track, "is_foldable", False) else ""

    follow.role = role
    parts = (take, follow)
    try:
        songs = Songs(manager, voice.say, take)
        take.song_file, take.owns = songs.playing_file, songs.owns
        parts = (take, songs, follow)
    except Exception:
        pass  # Then the app says that songs can't be managed in this Live. Recording and the mixer must still work.

    def panic(song, args):
        if args == [1]:
            take.panic()
            _all_notes_off(manager)
            return (1,)

    handlers = {"/stagerig/panic": panic}
    for address, answer in (("/stagerig/status", _status), ("/stagerig/shift", _shift),
                            ("/stagerig/returns", _returns), ("/stagerig/import", _import_wav)):
        handlers[address] = partial(answer, manager)
    for part in parts:
        handlers.update(part.handlers())

    def local(address, callback):
        numbered = address in ("/stagerig/take", "/stagerig/locate", "/stagerig/play", "/stagerig/put",
                               "/stagerig/song", "/stagerig/sound")

        def handle(args):
            # The pinned OSCServer updates this address for each received packet.
            if osc._remote_addr[0] != "127.0.0.1":
                return
            if address.startswith("/stagerig/stat"):
                voice.asked = time.perf_counter()
            try:
                song = manager.song
                return callback(song() if callable(song) else song, args)
            except ValueError as error:
                message = str(error)
            except Exception:
                message = "Live couldn't complete that action. Check the track and try again."
            return (0, args[0], message) if numbered and args else (0, message)
        return handle

    for address, callback in handlers.items():
        osc.add_handler(address, local(address, callback))
    Pump(osc, parts, voice).start(manager)
