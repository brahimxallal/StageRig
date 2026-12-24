"""The book of takes: what was recorded, which take of a place counts, and how an older one comes back.

Runs inside Live next to stagerig_take.py and is saved with the set. Nothing here throws music away. A take that was
replaced stays on a muted track, and a deleted one is only muted and no longer shown.
"""

import json
import random
import time

try:
    from .stagerig_songs import clip_mark, main_clips
except ImportError:
    from stagerig_songs import clip_mark, main_clips


KEPT = "Third Hand kept", "StageRig kept"  # Muted tracks with the copies of what was replaced
BOOK = "stagerig_book"     # The takes, saved with the set
TOKEN = "stagerig_track"   # Saved with a track that was recorded on, so that it is found again under another name
MOST = 200                 # Takes that the set remembers
SHOWN = 60                 # Takes that the phone hears of
NEAR = 0.01                # Beats that count as the same place
GONE = "This take isn't in the list any more."


def close(a, b):
    return abs(a - b) < NEAR


def events(clip):
    """The notes of a clip as they are heard, at their beats in the Arrangement.

    A clip that was cut keeps the hidden notes. Its start marker says where the visible part begins."""
    notes = clip.get_notes_extended(0, 128, -8192.0, 16384.0)
    more = [(getattr(n, "probability", 1), getattr(n, "velocity_deviation", 0), getattr(n, "release_velocity", 64))
            for n in notes]
    if getattr(clip, "looping", False):  # It repeats, so only the same clip at the same place counts as the same.
        place = (clip.start_time, clip.end_time, clip.loop_start, clip.loop_end)
        return sorted((n.pitch, n.start_time, n.duration, n.velocity, n.mute) + m + place for n, m in zip(notes, more))
    start, end = clip.start_time, clip.end_time
    origin = start - getattr(clip, "start_marker", 0.0)
    return sorted((n.pitch, round(origin + n.start_time, 6), n.duration, n.velocity, n.mute) + m
                  for n, m in zip(notes, more) if start - 1e-6 <= origin + n.start_time < end - 1e-6)


def same_content(one, two):
    """Whether everything that is heard of `two` is also in `one`, at the same place."""
    if one.is_audio_clip or two.is_audio_clip:
        return one.is_audio_clip == two.is_audio_clip and one.file_path == two.file_path
    saved = events(one)
    if one.start_time < two.start_time or one.end_time > two.end_time:
        # A cut can leave the tail of a clip that is already saved whole.
        saved = [n for n in saved if two.start_time - 1e-6 <= n[1] < two.end_time - 1e-6]
    return saved == events(two)


class Sample:
    """What a clip on the main lane sounded like before something may be recorded over it."""

    def __init__(self, track, clip):
        self.track, self.start, self.end = track, clip.start_time, clip.end_time
        self.file = clip.file_path if clip.is_audio_clip else None
        self.notes = None if clip.is_audio_clip else set(events(clip))

    def left(self, new):
        """The clips that are still heard of it. `new` has the clips that were recorded meanwhile."""
        for clip in main_clips(self.track):
            if (clip.start_time > self.start - NEAR and clip.end_time < self.end + NEAR and not clip.muted
                    and clip.is_audio_clip == (self.notes is None) and not any(clip == c for c in new)
                    and (clip.file_path == self.file if clip.is_audio_clip else self.notes.issuperset(events(clip)))):
                yield clip


class Book:
    def __init__(self, song):
        self._song = song        # Asks for the set that is open.

    # --- What is written ---

    def read(self):
        try:
            takes = json.loads(self._song().get_data(BOOK, "[]"))
            return [t for t in takes if isinstance(t, dict) and {"id", "group", "start", "clips"} <= set(t)]
        except Exception:
            return []

    def write(self, takes):
        self._song().set_data(BOOK, json.dumps(takes[-MOST:], separators=(",", ":")))

    def find(self, number, takes):
        for take in takes:
            if take["id"] == number:
                return take
        raise ValueError(GONE)

    def add(self, tape, clips, replaced):
        """A new take. `replaced`: the takes that are not heard any more because of it."""
        takes = self.read()
        old = [take for take in takes if take["id"] in replaced]
        for take in old:
            take["out"] = 1
        number = tape.id or random.randrange(1 << 30, (1 << 31) - 1)
        same = [take for take in takes if take["song"] == tape.song]
        takes.append({
            "id": number, "group": old[0]["group"] if old else number, "at": int(time.time()), "song": tape.song,
            "name": "Take %d" % (max([take.get("nr", 0) for take in same] or [0]) + 1),
            "nr": max([take.get("nr", 0) for take in same] or [0]) + 1,
            "start": tape.start, "end": tape.stop, "plan": [tape.planned, tape.limit, tape.quiet],
            "clips": [[self.token(track), track.name, c.start_time, c.end_time, clip_mark(c)] for track, c in clips]})
        self.write(takes)
        return number

    # --- Where a take is ---

    def token(self, track):
        """Finds the track again when it was renamed or moved. Without one the name has to do."""
        try:
            token = track.get_data(TOKEN, "")
            same = [t for t in self._song().tracks if t.get_data(TOKEN, "") == token] if token else []
            if len(same) > 1:  # A copied track brings the token of the first one, whose takes keep it.
                clip = next((c for take in reversed(self.read()) for c in take["clips"] if c[0] == token), None)
                if self.owner(same, clip) != track:
                    token = ""
            if not token:
                token = "%012x" % random.getrandbits(48)
                track.set_data(TOKEN, token)
            return token
        except Exception:
            return ""

    def owner(self, tracks, clip):
        """Which of a track and its copies has the take. Live puts a copy behind the track it was made from."""
        if clip:
            tracks = [t for t in tracks if self.match(main_clips(t), clip)] or tracks
            tracks = [t for t in tracks if t.name == clip[1]] or tracks
        return tracks[0]

    def track(self, clip):
        token, name = clip[0], clip[1]
        tracks = list(self._song().tracks)
        found = []
        if token:
            found = [t for t in tracks if hasattr(t, "get_data") and t.get_data(TOKEN, "") == token]
        if found:
            return self.owner(found, clip)
        found = [t for t in tracks if t.name == name]
        if len(found) != 1:
            raise ValueError("The track %s of this take isn't in Live any more." % name)
        return found[0]

    @staticmethod
    def match(clips, clip):
        """The clip of a take among these, whole and unchanged."""
        for other in clips:
            if close(other.start_time, clip[2]) and close(other.end_time, clip[3]) and clip_mark(other) == clip[4]:
                return other
        return None

    def pieces(self, track, clip):
        """The clip of a take, or what later recordings over a part of it have left. The kept copy tells what is its own."""
        whole = self.match(main_clips(track), clip)
        if whole is not None:
            return [whole]
        for kept in self._song().tracks:
            copy = self.match(kept.arrangement_clips, clip) if kept.name in KEPT else None
            if copy is not None:
                return list(Sample(track, copy).left([]))
        return []

    def heard(self, take):
        """What of a take lies on the main lane and is on."""
        samples = []
        for clip in take["clips"]:
            try:
                track = self.track(clip)
            except ValueError:
                continue
            samples += [Sample(track, found) for found in self.pieces(track, clip) if not found.muted]
        return samples

    def cover(self, song):
        """A take can lie wholly under a longer one from another place. Then nobody hears it any more."""
        takes = self.read()
        for take in takes:
            if take["song"] == song and not take.get("out") and not take.get("gone") and not any(
                    x.notes is None or x.notes for x in self.heard(take)):  # A sliver without a note is no music.
                take["under"] = 1
        self.write(takes)

    def replaced(self, tape, tracks, first):
        """The takes that end with this recording: the one to redo, or one from the same start on the same tracks."""
        takes = [take for take in self.read() if not take.get("out") and not take.get("gone")]
        if first is not None:
            group = [take["group"] for take in takes if take["id"] == first]
            return [take for take in takes if take["id"] == first or take["group"] in group]
        over = []
        for take in takes:
            if take["song"] == tape.song and close(take["start"], tape.start):
                try:
                    if all(self.track(clip) in tracks for clip in take["clips"]):
                        over.append(take)
                except ValueError:
                    pass
        return over

    # --- For the phone ---

    def list(self):
        return [{"id": take["id"], "name": take["name"], "at": take["at"], "song": take["song"], "start": take["start"],
                 "end": take["end"], "on": not take.get("out") and not take.get("under"), "gone": bool(take.get("gone"))}
                for take in self.latest()]

    def latest(self):
        """The last ones of every song, so that much practice on one song doesn't push out the takes of another."""
        left, rows = {}, []
        for take in reversed(self.read()):
            left[take["song"]] = left.get(take["song"], SHOWN) - 1
            if left[take["song"]] >= 0:
                rows.insert(0, take)
        return rows
