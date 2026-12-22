"""StageRig extensions to AbletonOSC. Runs inside Live, without app dependencies."""

import re
from pathlib import Path


def _armed_midi(song):
    return [t for t in song.tracks if t.has_midi_input and t.can_be_armed and t.arm]


def _pitch(track):
    # Class IDs survive user renaming and localised browser labels.
    devices = [d for d in track.devices if d.class_name == "MidiPitcher"]
    if not devices:
        return None
    if len(devices) != 1 or not devices[0].is_active:
        raise ValueError("Use one active Pitch effect on each armed track.")
    params = [p for p in devices[0].parameters if p.original_name == "Pitch"]
    if not params or not params[0].is_enabled:
        raise ValueError("Enable the Pitch control on each armed track.")
    return params[0]


def _status(manager, song, args):
    active = _armed_midi(song)
    try:
        values = {round(p.value) if p is not None else None for p in map(_pitch, active)}
    except ValueError:
        values = set()
    pitch = values.pop() if len(values) == 1 else None
    return (
        1,
        int(any(hasattr(t, "create_audio_clip") for t in song.tracks)),
        int(any(hasattr(t, "insert_device") for t in song.tracks)),
        int(getattr(song, "count_in_duration", 0)),
        int(getattr(song, "is_counting_in", False)),
        pitch if pitch is not None else 999,
        len(getattr(song, "return_tracks", ())),
    )


def _transpose(manager, song, args):
    if len(args) != 1 or type(args[0]) is not int or not -12 <= args[0] <= 12:
        raise ValueError("Choose a shift from −12 to +12.")
    active = _armed_midi(song)
    if not active:
        raise ValueError("Arm a MIDI track first.")
    # Check every layer before changing one. Never touch rack macros or plug-ins.
    targets = [(t, _pitch(t)) for t in active]
    if any(p is None and not hasattr(t, "insert_device") for t, p in targets):
        raise ValueError("Add a Pitch MIDI effect to each armed track in Live.")
    inserted = []
    originals = []
    try:
        for track, param in targets:
            if param is None:
                track.insert_device("Pitch", 0)
                inserted.append((track, track.devices[0]))
                param = _pitch(track)
                if param is None:
                    raise ValueError("Add a Pitch MIDI effect to each armed track in Live.")
            originals.append((param, param.value))
        for param, _ in originals:
            param.value = args[0]
    except Exception:
        for param, value in originals:
            param.value = value
        for track, device in inserted:
            if track.devices[0] == device and device.class_name == "MidiPitcher":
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
    if len(args) != 2 or not re.fullmatch(r"StageRig-[0-9a-f]{12}\.wav", str(args[0])):
        raise ValueError("Choose a finished StageRig WAV.")
    root = Path.home() / "Music" / "StageRig"
    path = root / args[0]
    bpm = float(args[1])
    if not (20 <= bpm <= 999 and path.is_file() and path.resolve().parent == root.resolve()):
        raise ValueError("Check the Studio file and tempo.")
    return _new_clip(song, path, 0.0, bpm)


def _clapper(manager, song, args):
    path = Path.home() / "Music" / "StageRig" / "StageRig-sync-48k.wav"
    if len(args) != 1 or not 0 <= args[0] <= 1576800 or not path.is_file() or path.is_symlink():
        raise ValueError("Check the guide click and recording position.")
    return _new_clip(song, path, float(args[0]))


def _new_clip(song, path, position, bpm=None):
    if song.is_playing or song.record_mode or song.session_record:
        raise ValueError("Stop playback and recording before adding audio.")
    if not any(hasattr(t, "create_audio_clip") for t in song.tracks):
        raise ValueError("Drag the Studio WAV into Arrangement in this version of Live.")

    # A new audio track keeps every existing Arrangement clip intact.
    previous_tempo = song.tempo
    previous_tracks = tuple(song.tracks)
    song.create_audio_track(-1)
    if len(song.tracks) != len(previous_tracks) + 1 or song.tracks[-1] in previous_tracks:
        raise ValueError("Live could not append an audio track. Check the track limit.")
    track = song.tracks[-1]
    try:
        if bpm is None:
            track.name = "StageRig sync"
            track.mute = True
        else:
            track.name = "StageRig cover"
            song.tempo = bpm
        track.create_audio_clip(str(path), position)
    except Exception:
        if bpm is not None:
            song.tempo = previous_tempo
        if song.tracks[-1] == track and not track.arrangement_clips:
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
            except ValueError as error:
                return (0, str(error))
            except Exception:
                return (0, "Live couldn't complete that action. Check the track and try again.")
        return handle

    osc.add_handler("/stagerig/status", local(_status))
    osc.add_handler("/stagerig/transpose", local(_transpose))
    osc.add_handler("/stagerig/panic", local(_panic))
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
