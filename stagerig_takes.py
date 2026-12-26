"""The book of takes: what was recorded, which take of a place counts, and how an older one comes back.

Runs inside Live next to stagerig_take.py and is saved with the set. A take that was replaced stays on a muted track, and
a deleted one is only muted and no longer shown. Only the last ones stay that way, or a set would fill up with tracks.
What is still heard, in whichever song, and what the player had there before always stays.
"""

import json
import random
import time
import zlib

try:
    from .stagerig_songs import clip_mark, is_steps, main_clips
    from .stagerig_sound import add_track, delete_track
except ImportError:
    from stagerig_songs import clip_mark, is_steps, main_clips
    from stagerig_sound import add_track, delete_track


KEPT = "Third Hand kept", "StageRig kept"  # Muted tracks with the copies of what was replaced
BOOK = "stagerig_book"     # The takes, saved with the set
TOKEN = "stagerig_track"   # Saved with a track that was recorded on, so that it is found again under another name
MOST = 200                 # Takes that the set remembers
BACK = 4                   # Takes that can still come back after they were replaced or deleted
SHOWN = 60                 # Takes that the phone hears of
NEAR = 0.01                # Beats that count as the same place
GONE = "This take isn't in the list any more."
NO_COPY = "Live has no room to keep the old clip on %s. Delete a track you don't need, then try again."


def close(a, b):
    return abs(a - b) < NEAR


def slot_clips(track):
    return [slot.clip for slot in track.clip_slots if slot.has_clip]


def slot_of(track, clip):
    """The slot of the Session in which a clip lies. None for one in the Arrangement."""
    if getattr(clip, "is_arrangement_clip", True):
        return None
    return next((slot for slot in track.clip_slots if slot.has_clip and slot.clip == clip), None)


def delete_clip(track, clip):
    slot = slot_of(track, clip)
    if slot is not None:
        slot.delete_clip()
    elif hasattr(track, "delete_clip"):
        track.delete_clip(clip)


def span(clip):
    """Where a clip lies: its start and end in the Arrangement. In the Session it has only a length, and -1 as its start.

    Live's own start_time of a clip there is the moment when it was started last."""
    if getattr(clip, "is_arrangement_clip", True):
        return clip.start_time, clip.end_time
    return -1.0, clip.length - 1.0


def _at(clip, start, end):
    return close(span(clip)[0], start) and close(span(clip)[1], end)


def events(clip):
    """The notes of a clip as they are heard, at their beats in the Arrangement.

    A clip that was cut keeps the hidden notes. Its start marker says where the visible part begins."""
    start, end = span(clip)
    if is_steps(clip):
        return [(clip.name, start, end)]
    notes = clip.get_notes_extended(0, 128, -8192.0, 16384.0)
    more = [(getattr(n, "probability", 1), getattr(n, "velocity_deviation", 0), getattr(n, "release_velocity", 64))
            for n in notes]
    if getattr(clip, "looping", False):  # It repeats, so only the same clip at the same place counts as the same.
        place = (start, end, clip.loop_start, clip.loop_end)
        return sorted((n.pitch, n.start_time, n.duration, n.velocity, n.mute) + m + place for n, m in zip(notes, more))
    origin = start - getattr(clip, "start_marker", 0.0)
    return sorted((n.pitch, round(origin + n.start_time, 6), n.duration, n.velocity, n.mute) + m
                  for n, m in zip(notes, more) if start - 1e-6 <= origin + n.start_time < end - 1e-6)


def same_content(one, two):
    """Whether everything that is heard of `two` is also in `one`, at the same place."""
    if one.is_audio_clip or two.is_audio_clip:
        return one.is_audio_clip == two.is_audio_clip and one.file_path == two.file_path
    saved, start, end = events(one), *span(two)
    if span(one)[0] < start or span(one)[1] > end:
        # A cut can leave the tail of a clip that is already saved whole.
        saved = [n for n in saved if start - 1e-6 <= n[1] < end - 1e-6]
    return saved == events(two)


def contains(one, two):
    """Whether clip `one` has all of `two` at the same place, so that nobody needs `two`. In doubt it hasn't."""
    (start, end), (first, last) = span(one), span(two)
    if (start > first + NEAR or end < last - NEAR or start < 0 <= first or is_steps(one) or is_steps(two)
            or not same_content(one, two)):
        return False
    if not two.is_audio_clip:
        return True
    if close(start, first) and close(end, last):
        return close(one.start_marker, two.start_marker)
    return bool(one.warping and two.warping and not getattr(one, "looping", False)
                and close(one.start_time - one.start_marker, two.start_time - two.start_marker))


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
        text = self._song().get_data(BOOK, "[]")  # If Live refuses this, nobody may think that there are no takes.
        try:
            return [t for t in json.loads(text) if isinstance(t, dict) and {"id", "group", "start", "clips"} <= set(t)]
        except (TypeError, ValueError):
            return []

    def write(self, takes):
        self._song().set_data(BOOK, json.dumps(takes[-MOST:], separators=(",", ":")))

    def find(self, number, takes):
        for take in takes:
            if take["id"] == number:
                return take
        raise ValueError(GONE)

    def add(self, tape, clips, replaced, covered=()):
        """A new take. `replaced`: the takes that are not heard any more because of it. `covered`: copies of what the
        player had there, with their tracks."""
        takes = self.read()
        old = [take for take in takes if take["id"] in replaced]
        for take in old:
            self.leaves(take, "out")
        number = tape.id or random.randrange(1 << 30, (1 << 31) - 1)
        same = [take for take in takes if take["song"] == tape.song]
        more = {"film": tape.clock, "mix": tape.mix} if tape.filmed else {}
        if tape.view == "session":
            more["view"] = tape.view
        was = [row for take in old for row in take.get("was", ())] + [self.row(track, c) for track, c in covered]
        if was:
            more["was"] = was
        takes.append(dict(more, **{
            "id": number, "group": old[0]["group"] if old else number, "at": int(time.time()), "song": tape.song,
            "name": "Take %d" % (max([take.get("nr", 0) for take in same] or [0]) + 1),
            "nr": max([take.get("nr", 0) for take in same] or [0]) + 1,
            "start": tape.start, "end": tape.stop, "plan": [tape.planned, tape.limit, tape.quiet],
            "clips": [self.row(track, c) for track, c in clips]}))
        self.write(takes)
        return number

    def row(self, track, clip):
        slot = slot_of(track, clip)
        return self.spot(track if slot is None else slot, clip)

    def spot(self, place, clip=None):
        """A track or a slot in words, and what a clip that belongs there is like."""
        lane = hasattr(place, "arrangement_clips")
        track = place if lane else place.canonical_parent
        return [self.token(track), track.name] + ([-1.0, -1.0, ""] if clip is None else [*span(clip), clip_mark(clip)]) + (
            [] if lane else [list(track.clip_slots).index(place)])

    def places(self, spots):
        """(spot, its track or slot) for all that Live still has."""
        for spot in spots:
            try:
                track = self.track(spot)
                yield spot, track.clip_slots[spot[5]] if len(spot) > 5 else track
            except (ValueError, IndexError):
                pass  # The player deleted it.

    # --- Which takes can come back ---

    @staticmethod
    def leaves(take, why, mark=1):
        """Nobody hears this take any more. why: "out" when another one has its place, "under" when a longer one covers it,
        and "gone" when it was deleted."""
        take[why], take["left"] = mark, int(time.time())

    @staticmethod
    def returns(take):
        for key in ("out", "under", "left"):
            take.pop(key, None)

    @staticmethod
    def replaced_ones(takes):
        """The takes that nobody hears, the one that has been waiting longest first."""
        return sorted((t for t in takes if t.get("out") or t.get("gone") or t.get("under")), key=lambda t: t.get("left", t["at"]))

    def staying(self, takes):
        """The numbers of the takes whose copies stay."""
        old = [take["id"] for take in self.replaced_ones(takes)[:-BACK]]
        return {take["id"] for take in takes if take["id"] not in old}

    def has(self, take, clip):
        return any(self.match([clip], part) is not None for part in take["clips"])

    @staticmethod
    def on(take):
        return not (take.get("out") or take.get("under") or take.get("gone"))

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
            tracks = [t for t in tracks if self.match(self.lane(t, clip), clip)] or tracks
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
    def lane(track, clip):
        """The clips among which that of a take lies: on the main lane, or in the slots."""
        return slot_clips(track) if clip[2] < 0 else main_clips(track)

    @staticmethod
    def match(clips, clip):
        """The clip of a take among these, whole and unchanged."""
        for other in clips:
            if _at(other, clip[2], clip[3]) and clip_mark(other) == clip[4]:
                return other
        return None

    def lying(self, take, track, clip):
        """The clip of a take on its track in one piece, or None. The player may have edited it. Then it is known by its
        place, because while a take is heard nothing else is at exactly the same one."""
        clips = self.lane(track, clip)
        found = self.match(clips, clip)
        if found is None and self.on(take):
            if clip[2] < 0:
                clips = [slot.clip for slot in list(track.clip_slots)[clip[5]:clip[5] + 1] if slot.has_clip]
            there = [c for c in clips if _at(c, clip[2], clip[3])]
            others = [other for other in self.read() if other["id"] != take["id"]] if there else ()
            found = next((c for c in there if not any(self.has(other, c) for other in others)), None)
        return found

    def follow(self):
        """The player may have changed a take by hand. It is written down the way it is now, so that this is what comes back
        after a redo. What changed: (the old row, the new one)"""
        takes, changed = self.read(), []
        for take in takes:
            for place, (track, clip) in enumerate(self.on(take) and self.whole(take) or ()):
                old, new = take["clips"][place], self.row(track, clip)
                if old != new:
                    take["clips"][place] = new
                    changed.append((old, new))
        if changed:
            self.write(takes)
        return changed

    def slots(self, take):
        """The slots with the clips of a take in the Session, each with its track."""
        found = []
        for clip in take["clips"]:
            try:
                track = self.track(clip)
            except ValueError:
                continue
            there = self.lying(take, track, clip)
            if there is not None:
                found.append((track, slot_of(track, there)))
        return found

    def whole(self, take):
        """(track, clip) for all clips of a take, or None if one of them doesn't lie on its track in one piece."""
        try:
            tracks = [self.track(clip) for clip in take["clips"]]
        except ValueError:
            return None
        found = [(track, self.lying(take, track, clip)) for track, clip in zip(tracks, take["clips"])]
        return None if any(clip is None for _, clip in found) else found

    def pieces(self, take, track, clip):
        """The clip of a take, or what later recordings over a part of it have left. The kept copy tells what is its own."""
        whole = self.lying(take, track, clip)
        if whole is not None:
            return [whole]
        for kept in self._song().tracks:
            copy = self.match(kept.arrangement_clips, clip) if kept.name in KEPT else None
            if copy is not None:
                return list(Sample(track, copy).left([]))
        return []

    def heard(self, take):
        """What of a take lies on the main lane and is on. One in the Session is heard only when it is started."""
        samples = []
        for clip in take["clips"] if not take.get("view") else ():
            try:
                track = self.track(clip)
            except ValueError:
                continue
            samples += [Sample(track, found) for found in self.pieces(take, track, clip) if not found.muted]
        return samples

    def cover(self, song):
        """A take can lie wholly under a longer one from another place. Then nobody hears it, until something of it is back."""
        takes = self.read()
        for take in takes:
            if take["song"] == song and not take.get("view") and not take.get("out"):
                if any(x.notes is None or x.notes for x in self.heard(take)):  # A sliver without a note is no music.
                    self.returns(take)
                elif self.on(take):
                    self.leaves(take, "under")
        self.write(takes)

    def replaced(self, tape, tracks, first):
        """The takes that end with this recording: the one to redo, or one from the same start on the same tracks.

        In the Session every recording gets slots of its own."""
        takes = [take for take in self.read() if not take.get("out") and not take.get("gone")]
        if first is not None:
            group = [take["group"] for take in takes if take["id"] == first]
            return [take for take in takes if take["id"] == first or take["group"] in group]
        over = []
        for take in takes if tape.view != "session" else ():
            if take["song"] == tape.song and close(take["start"], tape.start) and not take.get("view"):
                try:
                    if all(self.track(clip) in tracks for clip in take["clips"]):
                        over.append(take)
                except ValueError:
                    pass
        return over

    # --- For the phone ---

    def list(self):
        return [{"id": take["id"], "name": take["name"], "at": take["at"], "song": take["song"], "start": take["start"],
                 "end": take["end"], "on": not take.get("out") and not take.get("under"), "gone": bool(take.get("gone")),
                 **{key: take[key] for key in ("view", "edited") if take.get(key)}}
                for take in self.latest()]

    def latest(self):
        """The last ones of every song, so that much practice on one song doesn't push out the takes of another."""
        left, rows = {}, []
        for take in reversed([take for take in self.read() if not take.get("lost") or take.get("film")]):
            left[take["song"]] = left.get(take["song"], SHOWN) - 1
            if left[take["song"]] >= 0:
                rows.insert(0, take)
        return rows


class Kept:
    """The muted tracks with the copies of what was recorded over."""

    def __init__(self, song, book):
        self._song, self.book = song, book

    def tracks(self):
        return [t for t in self._song().tracks if t.name in KEPT]

    def clips(self):
        """Every copy with its track."""
        return [(track, clip) for track in self.tracks() for clip in list(track.arrangement_clips) + slot_clips(track)]

    def save(self, tracks, tape, lane=True, wanted=0):
        """Recording replaces what lies on the main lane. Live keeps takes in lanes, but a script can't get them back.

        So everything in the way is copied to a muted track. If Live has no room for that, its own lane has to do for a
        recording. Without a recording (`lane` is False) nothing is worth losing sight of a take. wanted: the number of a
        take that must not make room."""
        copies = [c for t in self.tracks() for c in t.arrangement_clips]
        for track in tracks:
            for clip in tuple(track.arrangement_clips):
                if clip.end_time <= tape.start + NEAR or 0 <= tape.limit <= clip.start_time + NEAR:
                    continue
                # A previous take's name/start is not proof that its MIDI still exists.
                # Only a copy of the same length can be put back alone. For a silent rest a longer one will do.
                # Nobody can tell whether a step sequencer clip changed since. So it is copied every time.
                copy = next((other for other in copies if other != None and not is_steps(clip)  # noqa: E711
                             and same_content(other, clip) and (
                    close(other.start_time, clip.start_time) and close(other.end_time, clip.end_time)
                    or clip.muted and other.start_time <= clip.start_time + NEAR
                    and other.end_time >= clip.end_time - NEAR)), None)
                if copy is None:
                    try:
                        copy = self._copy(track, clip, tape, wanted)
                    except Exception as error:
                        if lane and self._in_a_lane(track, clip):
                            tape.lost = tape.lost or not clip.muted
                            continue
                        raise self._refusal(error, track, wanted)
                    copies.append(copy)
                    tape.made.append((track, copy))
                elif any(copy == made for _, made in tape.made):  # Layered keyboards play the same, so they share one.
                    tape.made.append((track, copy))
                if close(copy.start_time, clip.start_time) and close(copy.end_time, clip.end_time):
                    tape.saved.append((track, copy, bool(clip.muted)))
                yield

    def save_slots(self, slots, tape, wanted=0):
        """The same for what lies in slots of the Session: it is copied before something else comes there.

        The copy goes into another scene if it can. Who deletes the scene of a bad take still wants the older ones."""
        def free(kept):
            places = [n for n, place in enumerate(kept.clip_slots) if not place.has_clip]
            return kept.clip_slots[min(places, key=lambda n: n == row)] if places else None

        for slot in slots:
            clip = slot.clip
            copy = next((other for _, other in self.clips() if not is_steps(clip) and _at(other, *span(clip))
                         and same_content(other, clip)), None)
            if copy is None:
                track = slot.canonical_parent
                row = list(track.clip_slots).index(slot)
                try:
                    place = self._room(track.has_audio_input, tape, wanted, free)
                    slot.duplicate_clip_to(place)
                    yield
                    copy = self.lies(place, clip)
                    if copy is None:
                        raise RuntimeError("no copy")
                except Exception as error:
                    raise self._refusal(error, track, wanted)
                tape.made.append((slot, copy))
            elif any(copy == made for _, made in tape.made):
                tape.made.append((slot, copy))
            tape.saved.append((slot, copy, bool(clip.muted)))
            yield

    @staticmethod
    def _refusal(error, track, wanted):
        """Without a copy nothing goes on. A ValueError says that the set is full."""
        if isinstance(error, ValueError):
            return ValueError(NO_COPY % track.name)
        return ValueError("Couldn't keep a copy of the old clip on %s. Nothing was %s." % (
            track.name, "changed" if wanted else "recorded"))

    @staticmethod
    def _in_a_lane(track, clip):
        for lane in getattr(track, "take_lanes", ()):
            for other in lane.arrangement_clips:
                if (close(other.start_time, clip.start_time) and close(other.end_time, clip.end_time)
                        and same_content(other, clip)):
                    return True
        return False

    def _copy(self, track, clip, tape, wanted):
        start, end = clip.start_time, clip.end_time
        kept = self._room(track.has_audio_input, tape, wanted, lambda kept: None if any(
            c.start_time < end and c.end_time > start for c in kept.arrangement_clips) else kept)
        kept.duplicate_clip_to_arrangement(clip, start)
        copy = next((c for c in kept.arrangement_clips if close(c.start_time, start) and close(c.end_time, end)
                     and same_content(c, clip)), None)
        if copy is None:
            raise RuntimeError("no copy")
        return copy

    def _room(self, audio, tape, wanted, find):
        """What find() says is free on a muted track. In a full set the take that was replaced first makes room."""
        while True:
            for kept in self.tracks():
                place = find(kept) if kept.has_audio_input == audio else None
                if place is not None:
                    return place
            try:
                return find(add_track(self._song(), audio, KEPT[0]))
            except ValueError:
                if not self._give_up_one(tape, wanted):
                    raise

    def _give_up_one(self, tape, wanted):
        for take in self.book.replaced_ones(self.book.read()):
            copies = [(track, c) for track, c in self.clips() if self.book.has(take, c)]
            if copies and take["id"] != wanted and not any(c == saved for _, c in copies for _, saved, _ in tape.saved):
                for track, copy in copies:
                    delete_clip(track, copy)
                self._drop_empty()
                return True
        return False

    def _drop_empty(self):
        for track in self.tracks():
            if not (len(track.arrangement_clips) or len(track.devices) or any(s.has_clip for s in track.clip_slots)):
                delete_track(self._song(), track)

    def covered(self, tape):
        """The copies of what this recording has covered, with their tracks. Nobody wants those of the takes that it replaces."""
        if tape.view == "session":
            return []  # It has slots of its own.
        replaced = [take for take in self.book.read() if take["id"] in [number for number, _ in tape.over]]
        return [(track, copy) for track, copy, muted in tape.saved
                if not muted and self.lies(track, copy) is None and not any(self.book.has(take, copy) for take in replaced)]

    def below(self, takes):
        """What the player had there before these takes: (track, copy, not muted)."""
        found = []
        for take in takes:
            for row in take.get("was", ()):
                copy = next((c for t in self.tracks() for c in t.arrangement_clips if self.book.has({"clips": [row]}, c)), None)
                try:
                    if copy is not None:
                        found.append((self.book.track(row), copy, False))
                except ValueError:
                    pass  # That track is gone.
        return found

    @staticmethod
    def lies(place, copy):
        """The clip on the main lane of a track, or in a slot, that is the same as this copy, whole."""
        clips = main_clips(place) if hasattr(place, "arrangement_clips") else [place.clip] if place.has_clip else []
        return next((c for c in clips if _at(c, *span(copy)) and same_content(copy, c)), None)

    def lay(self, place, copy, muted=False):
        """Put a copy back where it was: on the main lane of its track, or into its slot."""
        clip = self.lies(place, copy)
        if clip is None:
            if hasattr(place, "arrangement_clips"):
                place.duplicate_clip_to_arrangement(copy, copy.start_time)
            else:
                next(slot for kept in self.tracks() for slot in kept.clip_slots
                     if slot.has_clip and slot.clip == copy).duplicate_clip_to(place)
            yield
            clip = self.lies(place, copy)
            if clip is None:
                raise ValueError("Live couldn't bring the take back. It is safe on the track %s." % KEPT[0])
        clip.muted = muted

    def lay_all(self, back, saved):
        """Put a take back on all its tracks, or on none. saved: what lay there before, with its copies."""
        try:
            for place, copy in back:
                yield from self.lay(place, copy)
        except Exception:
            for place, copy in back:
                clip = self.lies(place, copy)
                if clip is not None:
                    place.delete_clip(*([clip] if hasattr(place, "arrangement_clips") else []))
            for place, copy, muted in saved:
                yield from self.lay(place, copy, muted)
            raise

    def tidy(self, made):
        """Copies that nobody needs go, and so do the tracks that they leave empty.

        made: what was copied as a precaution, with its track or slot. Often it still lies where it was."""
        takes = self.book.read()
        staying = self.book.staying(takes)
        rest = []  # Copies of what the player had there
        for track, copy in self.clips():
            mine = [take["id"] for take in takes if self.book.has(take, copy)]
            sources = [place for place, c in made if c == copy and place != None]  # noqa: E711 The player deleted that one.
            if sources and all(self.lies(place, copy) is not None for place in sources) \
                    or mine and not staying.intersection(mine):
                delete_clip(track, copy)
            elif not mine:
                rest.append((track, copy))
            yield
        while rest:
            track, copy = rest.pop()
            if any(contains(other, copy) for _, other in self.clips() if other != copy):
                delete_clip(track, copy)
            yield
        self._drop_empty()
        takes = self.book.read()  # The phone may have renamed one meanwhile.
        for take in self.book.replaced_ones(takes):
            if not self._somewhere(take):
                take["lost"] = 1
        self.book.write(takes)

    def _somewhere(self, take):
        """Whether Live still has all of a take where a script can get it."""
        try:
            copies = [copy for _, copy in self.clips()]
            return all(self.book.match(self.book.lane(self.book.track(clip), clip), clip) is not None
                       or self.book.match(copies, clip) is not None for clip in take["clips"])
        except ValueError:
            return False


def _controls(track):
    """What the player sets on a track with a phone: fader, balance, sends and the macros of its instrument.

    stagerig_follow.py shows the macros of the same device."""
    mixer = track.mixer_device
    devices = [d for d in track.devices if not d.name.startswith(("Third Hand Pitch", "StageRig Pitch"))]
    main = next((d for d in devices if d.type == 1), None) or next((d for d in devices if d.can_have_chains), None)
    controls = [mixer.volume, mixer.panning, *mixer.sends]
    if main is None and devices:
        main = devices[0]
    if main is not None:
        macros = [p for p in main.parameters if p.original_name != "Device On"]
        controls += macros[:min(8, getattr(main, "visible_macro_count", 8))]
    return controls


class Watch:
    """Whether a filmed take still sounds the way it does in its video. Live says when something changes, nobody asks."""

    def __init__(self, changed):
        self.changed = changed
        self.takes = {}          # Number: its clips with their tracks
        self.ears = []

    def listen(self, take, clips, others):
        """others: tracks that are heard along with the take."""
        self.takes[take["id"]] = clips
        for track, clip in clips:
            slot = slot_of(track, clip)
            if slot is None:
                self._hear(track, "arrangement_clips")
            else:
                self._hear(slot, "has_clip")
            for what in ("muted", "start_marker", "loop_start", "loop_end") + (
                    ("gain", "pitch_coarse", "pitch_fine") if clip.is_audio_clip else ("notes",)):
                self._hear(clip, what)
        for track in [track for track, _ in clips] + others:
            for control in _controls(track):
                self._hear(control, "value")
                self._hear(control, "automation_state")

    def _hear(self, thing, what):
        if not getattr(thing, what + "_has_listener")(self.changed):  # Two takes can share a track, and Live refuses a second one.
            getattr(thing, "add_%s_listener" % what)(self.changed)
            self.ears.append((thing, what))

    def deaf(self):
        for thing, what in self.ears:
            try:
                getattr(thing, "remove_%s_listener" % what)(self.changed)
            except Exception:
                pass  # It was deleted.
        self.ears, self.takes = [], {}

    @staticmethod
    def sound(clips, others):
        """A checksum of what a take sounds like. A control that follows its automation counts wherever it stands now."""
        rows = []
        for _, clip in clips:
            rows.append([*span(clip), clip_mark(clip), bool(clip.muted)] + (
                [clip.gain, clip.pitch_coarse, clip.pitch_fine, clip.start_marker] if clip.is_audio_clip else []))
        for track in [track for track, _ in clips] + others:
            rows.append([[place, round(control.value, 3)] for place, control in enumerate(_controls(track))
                         if control.value and control.automation_state != 1])  # A new return brings a send that is off.
        return "%08x" % (zlib.crc32(json.dumps(rows).encode()) & 0xffffffff)
