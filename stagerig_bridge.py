"""StageRig extensions to AbletonOSC. Runs inside Live, without app dependencies."""

import re
from pathlib import Path


OWN = "StageRig Pitch"
DRUMS = 99  # Sent in place of a key for tracks that must never be transposed.


class BridgeError(ValueError):
    """Messages that are safe to send to a controller."""


def _own_pitch(track):
    """The one Pitch effect StageRig may change. Every other device belongs to the player."""
    return next((d for d in track.devices if d.class_name == "MidiPitcher" and d.name.startswith(OWN)), None)


def _knob(device, track):
    # Class IDs and original names survive renaming and localised labels.
    knob = next((p for p in device.parameters if p.original_name == "Pitch"), None)
    if knob is None or not knob.is_enabled or not device.is_active:
        raise BridgeError("Turn on the StageRig Pitch effect on " + track.name + " in Live.")
    return knob


def _is_drums(track):
    return any(getattr(d, "can_have_drum_pads", False) for d in track.devices)


def _label(key, octave):
    # Two numbers share one knob, so the name keeps them apart when the set is opened again.
    return OWN + (" (key %+d, octave %+d)" % (key, octave) if key or octave else "")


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
        2,  # From here on: track, key and octave for each StageRig Pitch.
    ) + tuple(shifts)


def _returns(manager, song, args):
    """Names of the return tracks, so the phone can label its send sliders."""
    return (1,) + tuple(track.name for track in getattr(song, "return_tracks", ()))


def _shift(manager, song, args):
    """Set key and octave on several tracks. Changes all of them or none."""
    if len(args) % 3 != 1 or any(type(a) is not int for a in args):
        raise BridgeError("Update StageRig on this PC.")
    plan = []
    for index, key, octave in zip(args[1::3], args[2::3], args[3::3]):
        if not (0 <= index < len(song.tracks) and abs(key) <= 11 and abs(octave) <= 4):
            raise BridgeError("The Live set changed. Try again.")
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
                raise BridgeError("Add a Pitch MIDI effect at the start of " + track.name + " in Live.")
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
                    raise BridgeError("Live couldn't add Pitch to " + track.name + ".")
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


def _panic(manager, song, args):
    # The control surface can reach its assigned MIDI output only.
    if args != [1]:
        return
    for channel in range(16):
        manager._send_midi((0xB0 | channel, 64, 0))   # Sustain off
        manager._send_midi((0xB0 | channel, 123, 0))  # All notes off
    return (1,)


def _import_wav(manager, song, args):
    # Only consume completed local Studio renders. Never accept paths over OSC.
    if len(args) not in (2,5) or not re.fullmatch(r"StageRig-[0-9a-f]{12}\.wav", str(args[0])):
        raise BridgeError("Choose a finished StageRig WAV.")
    root = Path.home() / "Music" / "StageRig"
    path = root / args[0]
    bpm = float(args[1])
    if not (20 <= bpm <= 999 and path.is_file() and not path.is_symlink() and path.resolve().parent == root.resolve()):
        raise BridgeError("Check the Studio file and tempo.")
    if len(args)==5:
        num,den,label=args[2:]
        if (type(num) is not int or not 2<=num<=12 or type(den) is not int or den not in (2,4,8)
                or not isinstance(label,str) or not re.fullmatch("[ -~]{1,48}",label)):
            raise BridgeError("Invalid song metadata.")
        return _new_clip(song,path,0.0,bpm,(num,den,label))
    return _new_clip(song, path, 0.0, bpm)


def _clapper(manager, song, args):
    path = Path.home() / "Music" / "StageRig" / "StageRig-sync-48k.wav"
    if len(args) != 1 or not 0 <= args[0] <= 1576800 or not path.is_file() or path.is_symlink():
        raise BridgeError("Check the guide click and recording position.")
    return _new_clip(song, path, float(args[0]))


def _new_clip(song, path, position, bpm=None, details=None):
    if song.is_playing or song.record_mode or song.session_record:
        raise BridgeError("Stop playback and recording before adding audio.")
    if not any(hasattr(t, "create_audio_clip") for t in song.tracks):
        if bpm is not None:
            song.tempo = bpm
            return (0,)
        raise BridgeError("Drag the Studio WAV into Arrangement in this version of Live.")

    # A new audio track keeps every existing Arrangement clip intact.
    previous_tempo = song.tempo
    meter = details and hasattr(song, "signature_numerator") and hasattr(song, "signature_denominator")
    if details:
        previous_time = song.current_song_time
    if meter:
        old = song.signature_numerator, song.signature_denominator
    previous_tracks = tuple(song.tracks)
    song.create_audio_track(-1)
    if len(song.tracks) != len(previous_tracks) + 1 or song.tracks[-1] in previous_tracks:
        raise BridgeError("Live could not append an audio track. Check the track limit.")
    track = song.tracks[-1]
    try:
        if bpm is None:
            track.name = "StageRig sync"
            track.mute = True
        else:
            track.name = "StageRig cover"
            song.tempo = bpm
        if details:
            track.name = details[2]
            if meter:
                song.signature_numerator, song.signature_denominator = details[:2]
        if not hasattr(track, "create_audio_clip"):
            raise BridgeError("Drag the Studio WAV into Arrangement.")
        track.create_audio_clip(str(path), position)
        if details:
            clips=getattr(track,"arrangement_clips",())
            if clips:
                clip=clips[-1]
                if hasattr(clip,"looping"):
                    clip.looping=False
                if hasattr(clip,"warping"):
                    clip.warping=True
            song.current_song_time=0.0
    except Exception:
        if bpm is not None:
            song.tempo = previous_tempo
        if details:
            song.current_song_time=previous_time
            if meter:
                song.signature_numerator,song.signature_denominator=old
        if song.tracks[-1] == track and (details or not track.arrangement_clips):
            song.delete_track(len(song.tracks) - 1)
        raise
    return (1,)


def attach(manager):
    """Register only on a successful AbletonOSC startup."""
    osc = getattr(manager, "osc_server", None)
    if osc is None:
        return

    def local(callback):
        def handle(args):
            # The pinned OSCServer updates this address for each received packet.
            if osc._remote_addr[0] != "127.0.0.1":
                return
            try:
                song = manager.song
                return callback(manager, song() if callable(song) else song, args)
            except BridgeError as error:
                return (0, str(error))
            except Exception:
                return (0, "Live couldn't complete that action. Check the track and try again.")
        return handle

    osc.add_handler("/stagerig/status", local(_status))
    osc.add_handler("/stagerig/shift", local(_shift))
    osc.add_handler("/stagerig/returns", local(_returns))
    osc.add_handler("/stagerig/panic", local(_panic))
    osc.add_handler("/stagerig/stat_schema", local(lambda manager,song,args:(2,)))
    osc.add_handler("/stagerig/import_v2", local(_import_wav))
    osc.add_handler("/stagerig/import", local(_import_wav))
    osc.add_handler("/stagerig/clapper", local(_clapper))

    # Native count-in completion should reach the phone before the next poll.
    song = manager.song
    song = song() if callable(song) else song
    if hasattr(song, "add_is_counting_in_listener") and hasattr(manager, "register_slot"):
        def notify_count():
            osc.send("/stagerig/counting", (int(song.is_counting_in),), ("127.0.0.1", 11001))

        try:
            manager.register_slot(song, notify_count, "is_counting_in")
        except (AttributeError, TypeError, RuntimeError):
            pass  # Periodic status remains available across Live versions.
