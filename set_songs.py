"""The songs of a Live set: where each one starts and ends, and what Record should do.

Names say where a song could start. The backing decides whether it does, and where it ends.
"""

import math
import re
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass

FAR = math.inf
NOT_BACKING = 1 | 2  # Clip flags: a take of the player, or a clip nobody hears.
MIN_SONG = 60.0      # Seconds. Anything closer to the last start is a part of that song.
PAUSE_BARS = 16      # A silence this long ends a song, whatever is parked after it.
TAIL = 8.0           # Seconds a take may run past a certain end, to let the last chord ring.

_END_NAMES = {"song end", "end", "the end", "end of song", "stop", "autostop", "stopbot", "setstop", "pause",
              "fine", "fin", "ende", "einde"}
# Part names in English, German, French, Spanish and Italian, without accents.
_PARTS = (r"intro(duction|duccion|duzione)?|einleitung|vorspiel|vers(e|es|o)?|couplet|strophe|strofa|strofe|estrofa|"
          r"pre[- ]?(chorus|refrain|coro|estribillo|ritornello)|chorus|refrain|coro|estribillo|ritornello|"
          r"post[- ]?chorus|hook|bridge|brucke|bruecke|pont|ponte|puente|brug|middle( ?8| eight)?|break(down)?|drop|"
          r"build([- ]?up)?|rise|solo|instrumental|inst|interlude|interludio|zwischenspiel|turn(around)?|tag|vamp|"
          r"outro|nachspiel|schluss|final|finale|ending|coda|head|theme|riff|groove|([a-h][- ]?)?teil|part|section|"
          r"count([- ]?(in|off))?|click|pick[- ]?up|modulation|key change|start|begin")
# Only these may stand before a part: "Guitar solo" is one, "London Bridge" is a song.
_BEFORE = (r"guitar|bass|drum|drums|piano|keys|keyboard|organ|synth|sax|saxophone|trumpet|trombone|horn|brass|violin|"
           r"strings|flute|harmonica|vocal|vox|percussion|lead|rhythm|acoustic|electric|big|small|long|short|quiet|loud|"
           r"soft|full|slow|fast|main|new|early|late|first|second|third|fourth|last|final|half|double|1st|2nd|3rd|4th|"
           r"erste|zweite|dritte|letzte|premier|dernier|primera?|segund[ao]|ultim[ao]")
_PART = re.compile(r"^(?:\d+ ?[.)] ?)?(?:(?:%s)[ -])*(?:%s)"
                   r"(?:[\s\-.:]*(?:\d+|[a-h]|x ?\d+|\d+x|\(.*\)))*$" % (_BEFORE, _PARTS))
_SHORT_PART = re.compile(r"^(?:[a-h]\d?|(?:v|c|ch|b|br|pc|int|inst|ta|tag|o|i)\d*)$")
_OPENING = re.compile(r"^(?:\d+ ?[.)] ?)?(intro(duction|duccion|duzione)?|einleitung|vorspiel|count([- ]?(in|off))?|"
                      r"click|pick[- ]?up|start|begin)\b")


@dataclass
class Song:
    name: str
    start: float
    end: float = None    # None = unknown, so a take never stops by itself.
    next: float = None   # Where the next song starts.
    sure: bool = False   # The end is certain.
    named: bool = True   # The set itself says a song starts here, not only a silence.


def _plain(text):
    """Lower case without accents, so that "Pré-refrain" is read like "pre-refrain"."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


def locator_kind(name):
    """What a locator says: end, ignore, mark (a part), dot (a song), unnamed, section or title."""
    raw = name.strip()
    if raw.startswith("["):  # A ClyphX action.
        return ("end" if "SETSTOP" in raw.upper() else "ignore"), ""
    if raw.startswith("*"):
        return "ignore", ""
    # AbleSet notation: {notes}, [times] and #tags belong to the name they follow.
    text = " ".join(re.sub(r"\{[^}]*\}|\[[^\]]*\]|#\w+", " ", raw).split())
    if text.startswith(">"):
        return "mark", text.lstrip("> ")
    if text.startswith(".") and text.strip(". "):
        return "dot", text.strip(". ")
    plain = _plain(text)
    if plain.rstrip("!.") in _END_NAMES or plain.startswith("song end"):
        return "end", ""
    if not re.search(r"[^\W\d_]", text):
        return "unnamed", ""
    if _PART.match(plain) or _SHORT_PART.match(plain):
        return "section", text
    return "title", text


class _Backing:
    """The clips the player plays along to."""

    def __init__(self, clips, armed, bar):
        rows = sorted((start, end, source, track) for track, start, end, source, flags in clips
                      if not flags & NOT_BACKING and track not in armed)
        self.bar = bar
        self.clips = rows
        self.starts = [row[0] for row in rows]
        self.reach = []  # The furthest end among the clips up to each one.
        self.tracks = {}
        for start, end, source, track in rows:
            self.reach.append(max(end, self.reach[-1]) if self.reach else end)
            self.tracks.setdefault(track, []).append((start, end, source))
        self.track_starts = {t: [c[0] for c in mine] for t, mine in self.tracks.items()}

    def silent_before(self, beat, bars=1):
        count = bisect_left(self.starts, beat - 1)
        return count > 0 and self.reach[count - 1] <= beat - bars * self.bar + .01

    def carries_on(self, beat, since, until):
        """Whether the same material plays on both sides of a place. Then it is inside one song."""
        same = other = 0.0
        for track, mine in self.tracks.items():
            starts = self.track_starts[track]
            here = bisect_left(starts, beat - 1)
            before = [c for c in mine[:here] if c[1] > since]
            after = mine[here:bisect_left(starts, until)]
            if any(end > beat + 4 * self.bar for _start, end, _source in mine[:here]):
                same += 1
            elif before and after:
                known = {source for _start, _end, source in before if source}
                heard = sum(end - start for start, end, _source in after)
                if sum(end - start for start, end, source in after if source in known) >= heard / 2:
                    same += 1
                else:
                    other += 1
            elif before or after:
                other += .5
        return same > other


def _marked_starts(marks, backing, least):
    """The songs the locators point to. A name alone is not enough where the music just carries on."""
    def base(text):
        return re.sub(r"[\s\d]+$", "", text.lower())

    titles = [base(text) for _time, kind, text in marks if kind == "title"]
    parts_marked = any(kind == "mark" for _time, kind, _text in marks)
    last = max([end for _start, end, _source, _track in backing.clips] + [m[0] for m in marks], default=0)
    songs, after_end = [], True
    for i, (beat, kind, text) in enumerate(marks):
        if kind == "end":
            after_end = True
            continue
        if kind in ("ignore", "mark"):
            continue
        if not songs or kind == "dot" or after_end or (kind == "title" and parts_marked):
            songs.append(Song(text if kind in ("title", "dot") else "", beat))  # The set says so itself.
        else:
            later = [t for t, k, _text in marks[i + 1:] if k in ("title", "dot", "end")]
            since = songs[-1].start
            nothing_after = not later and not any(end > beat + 1 for _s, end, _src, _t in backing.clips)
            long_enough = beat - since >= least and (nothing_after or min(later, default=last) - beat >= least)
            silent = backing.silent_before(beat)
            could_be = ((kind == "title" and titles.count(base(text)) == 1 and (silent or long_enough))
                        or (kind == "section" and _OPENING.match(_plain(text)) and silent)
                        or (kind == "unnamed" and silent and long_enough))
            until = min((t for t in later if t - beat >= least), default=FAR)
            if could_be and not backing.carries_on(beat, since, until):
                songs.append(Song(text if kind == "title" else "", beat, named=silent and beat - since >= least))
        after_end = False
    return songs


def _unmarked_starts(backing, least):
    """Without locators a song starts after a silence, if other material follows it."""
    if not backing.clips:
        return []
    last = backing.reach[-1]
    songs = [Song("", backing.starts[0])]
    for beat in sorted(set(backing.starts)):
        if (backing.silent_before(beat, 2) and beat - songs[-1].start >= least and last - beat >= least
                and not backing.carries_on(beat, songs[-1].start, FAR)):
            songs.append(Song("", beat, named=False))
    return songs


def _find_end(song, ends, backing):
    bar = backing.bar
    limit = FAR if song.next is None else song.next
    marked = [t for t in ends if song.start + bar < t <= limit + bar]
    if marked:
        return marked[0], True
    inside = [(start, end) for start, end, _source, _track in backing.clips
              if end > song.start + 1 and start < limit - 1]
    if not inside:
        return None, False
    edge = inside[0][1]
    for start, end in inside[1:]:
        if start - edge >= PAUSE_BARS * bar:
            break
        edge = max(edge, end)
    if edge > limit - 1:  # The music flows into the next song.
        return None, False
    return edge, False


def find_songs(locators, clips, armed=(), tempo=120.0, beats_per_bar=4.0):
    """locators: (name, beat) pairs. clips: the bridge's rows [track, start, end, source, flags]."""
    least = MIN_SONG * tempo / 60
    backing = _Backing(clips, set(armed), beats_per_bar)
    marks = sorted(((float(beat), *locator_kind(name)) for name, beat in locators), key=lambda m: m[0])
    songs = _marked_starts(marks, backing, least) or _unmarked_starts(backing, least)
    if not songs:
        return []
    if backing.clips and 0 < songs[0].start - backing.starts[0] < least:
        songs[0].start = backing.starts[0]  # Backing before the first locator belongs to the first song.
    for song in songs:  # A locator placed a hair late must not cut the first note.
        song.start = min([t for t in backing.starts if 0 < song.start - t <= 1] + [song.start])
    ends = [beat for beat, kind, _text in marks if kind == "end"]
    for song, following in zip(songs, songs[1:] + [None]):
        song.next = following.start if following else None
        song.end, marked = _find_end(song, ends, backing)
        if marked:
            song.sure = True
        elif song.end is not None:
            # Certain if nothing comes after it, or the set itself names what does.
            song.sure = following.named if following else backing.reach[-1] <= song.end
    return songs


def song_at(songs, beat):
    """The song under the playhead. In the silence after a song the next one, after the last the last."""
    if not songs:
        return None
    here = [i for i, song in enumerate(songs) if song.start <= beat + .01]
    if not here:
        return songs[0]
    i = here[-1]
    if songs[i].end is not None and beat >= songs[i].end and i + 1 < len(songs):
        return songs[i + 1]
    return songs[i]


def take_plan(songs, locators, beat, origin, tempo=120.0):
    """What Record would do with the playhead at beat. origin is "playhead" or "start". -1.0 means none."""
    song = song_at(songs, beat)
    name, start = (song.name, song.start) if song else ("", 0.0)
    if origin == "playhead":
        start = -1.0
    else:
        # A locator under the playhead that is not a part of a song: start right there.
        for label, time in locators:
            kind, text = locator_kind(label)
            if kind in ("title", "dot", "unnamed") and abs(time - beat) <= .05:
                song = song_at(songs, time)
                if song and 0 <= time - song.start <= 1:
                    name, start = song.name, song.start
                else:
                    name, start = text, float(time)
                break
    head = beat if start < 0 else start
    end = song.end if song and song.end is not None and song.end > head + .5 else None
    limit = song.next if song and song.next is not None and song.next > head + .5 else None
    following = next((other for other in songs if song and other.start == song.next), None)
    if following and not following.named and end is not None:
        limit = None  # Only a silence says a song starts there. A take must not be cut in the middle of one.
    sure = end is not None and song.sure
    if sure:
        ring = end + TAIL * tempo / 60
        limit = ring if limit is None else min(limit, ring)
    return {"name": name, "start": float(start), "end": -1.0 if end is None else float(end),
            "limit": -1.0 if limit is None else float(limit), "quiet": 2.0 if sure else 10.0, "sure": sure}
