"""Invented songs for --demo: the public methods of song.Songs, so the pages can be tried and checked without Studio.

Nothing is read, downloaded or written. The lists are the real ones, in memory only. A title starting with "fail" fails, one
starting with "talk" has no beat, any other title goes through the steps of a new song, "Open Water" isn't there yet, and
"Borrowed Time" asks before it plays.
"""
import re
import threading
import time
import zlib

from api import Refused
from library import Library, fold, short

FLAT = "C Db D Eb E F Gb G Ab A Bb B".split()
SHARP = "C C# D D# E F F# G G# A A# B".split()
# title, artist, tonic of the recording, mode, BPM
SONGS = (
    ("Northbound", "The Halden Trio", 10, "major", 118), ("Open Water", "Marla Quist", 4, "major", 96),
    ("After Hours", "Fenwick & Lowe", 7, "minor", 104), ("Paper Lanterns", "Ida Voss", 9, "major", 88),
    ("Second Street Shuffle", "The Halden Trio", 5, "major", 132), ("Cold Coffee", "Rowan Pike", 2, "minor", 76),
    ("Harbour Lights (Live at the Old Mill, the Long Version)", "Marla Quist and the Tidewater Band", 0, "major", 70),
    ("Glass Elevator", "Nine Foot Wave", 11, "minor", 126), ("Sundial", "Ida Voss", 3, "major", 92),
    ("Kitchen Radio", "Fenwick & Lowe", 8, "major", 112), ("Long Way Down", "Rowan Pike", 6, "minor", 84),
    ("Velvet Static", "Nine Foot Wave", 1, "major", 120), ("Mercy Lane", "Marla Quist", 7, "major", 66),
    ("Borrowed Time", "The Halden Trio", 9, "minor", 100), ("Tin Roof", "Rowan Pike", 2, "major", 140),
    ("Low Tide", "Ida Voss", 10, "minor", 72), ("Marigold", "Fenwick & Lowe", 4, "minor", 108),
    ("Last Train Home Again", "Nine Foot Wave", 0, "major", 128),
)
UNSAVED = {1: "new", 2: "missing"}  # Every other song is saved and offline.
TRACK = 100  # The track of the song that is on, far from the player's own.
DRAFT = "d4af70"  # In the name of a version whose chords aren't there yet.
ASKS, FREE, THREE = 13, 12, 3       # "Borrowed Time" asks, "Mercy Lane" has no steady tempo, "Paper Lanterns" is in 6/8.
# One row of bars: (semitones above the tonic, bass, quality) for each chord in the bar.
ROWS = (
    [(0, 0, "maj")], [(5, 9, "maj")], [(9, 9, "min7")], [(7, 11, "maj"), (7, 7, "7")],
    [(5, 5, "maj9")], [(7, 7, "sus4"), (7, 7, "maj")], [(9, 9, "min7"), (0, 4, "maj")], [(7, 11, "maj")],
)
FORM = (("Intro", 4), ("Verse 1", 8), ("Chorus 1", 8), ("Verse 2", 8), ("Chorus 2", 8), ("Bridge", 7), ("Outro", 5))


def keyname(tonic, mode):
    names = FLAT if (tonic + (3 if mode == "minor" else 0)) % 12 in (1, 3, 5, 6, 8, 10) else SHARP
    return names[tonic % 12] + ("m" if mode == "minor" else "")


class Shelf(Library):
    """The lists of the library, without a disk."""

    def open(self):
        return True

    def _write(self):
        pass


class DemoSongs:
    def __init__(self, rig):
        self.rig, self.live = rig, self
        self.lock = threading.RLock()
        self.seq, self.rev = 0, 1
        self.changed = lambda what: None
        self.active, self.next = None, None
        self.track = rig._ensure_track(TRACK)  # Never taken out: other threads walk over the tracks.
        self.track.update(role="private", has_midi_input=False)
        self.edits, self.keys = {}, {}  # By song: the player's chords and key.
        self.mixes = {}                 # By song: what "change" asked for.
        self.made = {}                  # The same by version, because a change counts from the one that was tapped.
        self.state = dict(UNSAVED)
        self.online_on, self.advance, self.studio_state = True, False, "ready"
        self.work, self.count, self.timers = None, 0, []  # work: what the copy thread says about the list.
        self.job, self.failed, self.joining, self.inside = None, {}, set(), {0, 1, 2}  # job: the song that is on its way.
        self.drafts, self.hearing, self.unheard = [], None, {}  # Songs without chords, the one that is heard now, and why not.
        self.play_next = ""
        self.taps = {}  # The answers to taps that were already taken.
        self.library = Shelf("", "")
        self.songs = list(SONGS)  # And what the player types.
        mine = self.library.list_new("My songs", [dict(title=s[0], artist=s[1]) for s in self.songs])
        for n, item in enumerate(self.library.data["setlists"][mine]["items"]):
            item["id"] = f"i_{n}"
        self.library.data["setlists"] = {mine: self.library.data["setlists"][mine]}
        self.library.data["lists"] = [mine]

    # --- What Songs offers beside the pages ---
    def receive(self, address, args):
        return False

    def poll(self):
        """Once a second. The songs without chords are heard one after the other, while nothing plays."""
        with self.lock:
            if self.rig.is_playing or self.joining or self.next:
                return
            on = self._song_of(self.active) if self.active and self.active["draft"] else None
            if on is not None and on not in self.drafts:
                self.active = self._as_active(on)
                self._tell()
            i = next((i for i in self.drafts if i not in self.unheard), None)
            if i is None or self.hearing:
                return
            self.count += 1
            self.hearing = dict(id=f"j_{self.count}", song=i, stage="analyzing", percent=0)
            for at, percent in ((0.5, 12), (1.0, 34), (1.5, 58), (2.0, 81)):
                self._soon(at, self.hearing.update, dict(percent=percent))
            self._soon(2.5, self._heard, i)
            self._tell()

    def _heard(self, i):
        """The list has the finished song now. Live plays its draft until it stands still, see poll, with the chords of the song."""
        self.hearing = None
        if self._name(i)[0].lower().startswith("talk"):
            self.unheard[i] = ("No beat found, so this song has no chords.", "")
        else:
            draft = self._rendition(i)
            self.drafts.remove(i)
            if self.active and self.active["rendition"] == draft:
                self.active = dict(self.active, rev=self._rev(i), key=keyname(*self._key(i)))
        self._news()

    def sync(self):
        pass

    reset = forget = sync

    def close(self):
        for timer in self.timers:
            timer.cancel()

    def busy(self):
        return False

    def span(self):
        song = self.active and self.chart(self.active["rendition"])
        return {"id": song["rendition"], "song": "", "title": song["title"], "start": 0.0, "end": song["end"]} if song else None

    def active_id(self):
        return self.active["rendition"] if self.active else None

    # --- What the pages read ---
    def _name(self, i):
        return self.songs[i][0], self.songs[i][1]

    def _key(self, i):
        tonic, mode = self.keys.get(i, self.songs[i][2:4])
        return (tonic + self.mixes.get(i, {}).get("pitch", 0)) % 12, mode

    def _bpm(self, i):
        return float(self.songs[i][4] * self.mixes.get(i, {}).get("factor", 1.0))

    def _rendition(self, i):
        if i in self.drafts:
            return f"r_{DRAFT}{i:06x}"
        mix = self.mixes.get(i)
        return f"r_{(zlib.crc32(repr(sorted(mix.items())).encode()) & 0xffffff if mix else 0):06x}{i:06x}"

    def _rev(self, i):
        return f"{zlib.crc32(repr((self.keys.get(i), self.edits.get(i), i in self.drafts)).encode()):010x}"

    def _meter(self, i):
        return self.mixes.get(i, {}).get("meter") or ([6, 8] if i == THREE else [4, 4])

    def row(self, i):
        title, artist = self._name(i)
        state = "offline" if self.state.get(i) is None else "missing"
        saved, draft = state == "offline", i in self.drafts
        why, offer = self.unheard.get(i, ("", ""))
        return dict(short(title), id=self._rendition(i) if saved else f"i_{i}", artist=artist, seconds=200 + 7 * i, state=state,
                    key=keyname(*self._key(i)) if saved and not draft else "", bpm=self._bpm(i) if saved and not draft else None,
                    rendition=self._rendition(i) if saved else None, draft=draft, live=saved and i in self.inside,
                    joining=i in self.joining, check=False, why=why, offer=offer)

    def _number(self, title):
        """Which song a row means, or None for a title that isn't on the list above."""
        name = fold(short(title)["title"])  # A row carries the short one.
        return next((i for i, song in enumerate(self.songs) if fold(short(song[0])["title"]) == name), None)

    def _rows(self):
        out = []
        for item in self.library.items(self.library.current()):
            i = self._number(item["title"])
            row = dict(short(item["title"]), artist=item["artist"], key="", bpm=None, seconds=None, state="missing", rendition=None,
                       draft=False, live=False, joining=False, check=False, why="", offer="") if i is None else self.row(i)
            if self.job and self.job["item"] == item["id"]:
                row["state"] = "working"
            elif item["get"]:
                row["state"] = "waiting"
            elif row["state"] != "offline" and item["id"] in self.failed:
                row["why"], row["offer"] = self.failed[item["id"]]
                row["state"] = "failed"
            out.append(dict(row, id=item["id"]))
        return out

    def now(self, role="control"):
        with self.lock:
            out = dict(seq=self.seq, active=self.active)
            if role != "control":
                return out
            jobs = []
            if self.job:
                jobs.append(dict(self.job, kind="download", rendition=None))
            if self.hearing:
                i = self.hearing["song"]
                jobs.append(dict(id=self.hearing["id"], kind="analysis", item="", rendition=self._rendition(i),
                                 title=short(self._name(i)[0])["title"], stage="analyzing", percent=self.hearing["percent"]))
            return dict(out, next=self.next or self._following(), jobs=jobs, live=dict(text="", prepare=None, check=False),
                        studio=dict(state=self.studio_state, online=self.online_on, size=0 if self.studio_state == "ready" else 170,
                                    provider="GPU", stems=True, busy=""))

    def _following(self):
        """Once the active song is over, the one below it in the list is one tap away."""
        titles = [r["title"] for r in self._rows()]
        if not self.active or self.active["title"] not in titles or \
                self.rig.performance.song_time < self.chart(self.active["rendition"])["end"]:
            return None
        n = titles.index(self.active["title"]) + 1
        i = self._number(titles[n]) if n < len(titles) else None
        if i is None or self.state.get(i) is not None:
            return None
        return self._request(i, id="", item=self._rows()[n]["id"], phase="prepared", source="setlist", button="Play")

    def home(self, local=False):
        with self.lock:
            rows, lists = self._rows(), self.library
            missing = sum(r["state"] in ("missing", "failed") for r in rows)
            return dict(rev=self.rev, local=local, advance=self.advance, found=[], trouble="",
                        set=dict(id=lists.current(), name=lists.name_of(lists.current()), total=len(rows), missing=missing,
                                 work=self.work, songs=rows),
                        sets=lists.lists(), undo=lists.undo_line(), recent=[])

    def find(self, text):
        words = re.findall(r"\w+", str(text).casefold())
        hits = [i for i in range(len(self.songs)) if words and all(w in " ".join(self._name(i)).casefold() for w in words)]
        return [self.row(i) for i in hits[:8]]

    def online(self, text):
        return [f"{str(text).strip()} {tail}" for tail in ("live", "acoustic")] if self.online_on else []

    def chart(self, rendition, rev=""):
        try:
            i = int(rendition[-6:], 16)
            self.songs[i]
        except (ValueError, IndexError, TypeError):
            return None
        if i in self.drafts:
            return dict(short(self.songs[i][0]), full=self.songs[i][0], format=2, rendition=rendition, recording=f"k_{i:012x}",
                        rev=self._rev(i), artist=self.songs[i][1], tier="fast", bpm=120.0, meter=[4, 4], bar=4.0, pulse=4, start=0.0,
                        end=2.0 * (200 + 7 * i), lock=False, tonic=0, mode="major", shift=0, sections=[], chords=[], check=0,
                        mute=[], factor=1.0, draft=True, map=[[0.0, 0.0]])
        tonic, mode = self._key(i)
        meter, shift = self._meter(i), self.mixes.get(i, {}).get("pitch", 0)
        num, den = meter
        bar = num * 4 / den
        pulse = 2 if meter == [6, 8] else num
        base = self.songs[i][2] + shift  # A corrected key names the chords differently, it does not move them.
        chords, sections, at = [], [], bar
        for name, bars in FORM:
            sections.append([at, at + bars * bar, name])
            for b in range(bars):
                spans = ROWS[(b + 3 * name.startswith("Ch")) % len(ROWS)]
                for n, (root, bass, quality) in enumerate(spans):
                    size = bar / len(spans)
                    chords.append([at + n * size, at + (n + 1) * size, (base + root) % 12, (base + bass) % 12, quality,
                                   int((b + n) % 7 == 5)])
                at += bar
        chords[10][2:4] = chords[-1][2:4] = -1, -1  # A break, and the last bar.
        if i == 6:  # The longest names a chart can have.
            chords[1][2:5] = 10, 8, "hdim7"
            chords[2][2:5] = 1, 11, "minmaj7"
        for edit in self.edits.get(i, []):
            for c in chords:
                if c[0] <= edit["beat"] < c[1]:
                    c[2:] = (edit["root"] + shift) % 12 if edit["root"] >= 0 else edit["root"], \
                            (edit["bass"] + shift) % 12 if edit["bass"] >= 0 else edit["bass"], edit["quality"], 2
        out = dict(short(self.songs[i][0]), full=self.songs[i][0], format=2, rendition=rendition, recording=f"k_{i:012x}",
                   rev=self._rev(i), artist=self.songs[i][1], tier="pro", draft=False,
                   bpm=self._bpm(i), meter=meter, bar=bar, pulse=pulse, start=bar, end=at, lock=True, tonic=tonic,
                   mode=mode, shift=shift, sections=sections, chords=chords, check=0,
                   mute=self.mixes.get(i, {}).get("mute", []), factor=self.mixes.get(i, {}).get("factor", 1.0))
        if i == FREE or not self.mixes.get(i, {}).get("lock", True):
            # Bar lines that wander a little around the steady ones.
            beats, line = [], bar
            while line < at:
                beats.append([round(line, 2), round(line * 60 / out["bpm"], 3)])
                line += bar + (0.5 if len(beats) % 5 == 2 else -0.5 if len(beats) % 5 == 4 else 0)
            out.update(lock=False, map=beats)
        if rendition[2:8] == DRAFT:  # Live still plays the first recording, at 120 BPM.
            times = 120 / out["bpm"]
            out.update(tier="pro", bpm=120.0, lock=False, draft=True, bar=bar * times, start=bar * times, end=at * times,
                       sections=[[a * times, b * times, name] for a, b, name in sections],
                       chords=[[c[0] * times, c[1] * times, *c[2:]] for c in chords],
                       map=[[n * bar * times, n * bar * times / 2] for n in range(1, round(at / bar))])
        return out

    def file(self, rendition, kind):
        chart = self.chart(rendition)
        if not chart or chart["draft"] or kind == "wav":
            return None  # The demo has no audio.
        return f"{chart['full']} - {chart['artist']}\nKey {keyname(chart['tonic'], chart['mode'])}, {chart['bpm']:g} BPM\n"

    def places(self):
        with self.lock:
            rows = self._rows()
        missing = [dict(title=r["title"], why="not downloaded") for r in rows if r["state"] != "offline"]
        return dict(total=len(rows), ready=len(rows) - len(missing), size=640, small=2, missing=missing,
                    drives=[dict(id="d_1", name="USB drive E, GIG", free=14200), dict(id="d_2", name="USB drive F, OLD", free=310),
                            dict(id="d_3", name="This PC, Documents", free=88000)],
                    found=[dict(id="f_1", name="Friday", offline=18, total=18, where="USB drive E")])

    def pc(self):
        with self.lock:
            return dict(studio=self.now()["studio"], message="", work=None, forced=False, reveal="",
                        space=dict(songs=640, cache=1200, studio=2600, free=88000),
                        songs=[self.row(i) for i in range(len(self.songs)) if self.state.get(i) is None])

    def pc_do(self, body):
        with self.lock:
            kind = body.get("do")
            if kind == "online":
                self.online_on = bool(body.get("on"))
            elif kind not in ("repair", "stop", "recheck_gpu", "free_space", "reveal", "remove"):
                raise ValueError("Unknown action.")
            self._tell()
            return dict(ok=True)

    # --- Taps ---
    def do(self, body, local=False):
        with self.lock:
            kind = str(body.get("do", ""))
            handler = getattr(self, "_do_" + kind, None)
            if not handler:
                raise ValueError("Unknown action.")
            tap = body.get("tap")
            if tap and tap in self.taps:  # The phone asked again: the same answer, nothing twice.
                return dict(ok=True, **dict(self.taps[tap], song=self.now()))
            answer = handler(body) or {}
            if tap:
                self.taps[tap] = answer
            return dict(ok=True, **answer)

    def _reply(self):
        return dict(song=self.now())

    def _song_of(self, body):
        name = str(body.get("item") or body.get("rendition") or "")
        for row in self._rows():
            if row["id"] == name:
                body["text"] = row["title"]
                return self._number(row["title"])
        try:
            i = int(name[-6:], 16) if name.startswith("r_") else int(name[2:])
            self.songs[i]
        except (ValueError, IndexError):
            text = str(body.get("text", "")).strip()
            if not text:
                raise ValueError("Type a title or a link.") from None
            hits = self.find(text)
            i = int(hits[0]["id"][2:]) if hits else None
        return i

    def _request(self, i, **more):
        saved, heard = self.state.get(i) is None, self.state.get(i) is None and i not in self.drafts
        title, artist = self._name(i)
        out = dict(short(title), id="", item="", rendition=self._rendition(i) if saved else None, rev=self._rev(i) if saved else None,
                   artist=artist, key=keyname(*self._key(i)) if heard else "", bpm=self._bpm(i) if heard else None,
                   meter=self._meter(i) if saved else None, seconds=200 + 7 * i, phase="finding", percent=None, text="",
                   text_no=0, button="", code="", can_cancel=True, show=False, source="player", offer="")
        out.update(more)
        return out

    # A song that is wanted: every step shows in the list, then it becomes the active one or joins the set.
    def _do_grab(self, body):
        lists, item = self.library, body.get("item")
        rows = {r["id"]: r for r in self._rows()}
        text = str(body.get("text") or "").strip()
        if item not in rows:
            i = int(item[-6:], 16) if item else self._typed(text)
            if i is None and not text:
                raise ValueError("Type a title or a link.")
            title, artist = self._name(i) if i is not None else (text, "")
            item = lists.list_top(lists.current(), dict(title=title, artist=artist, text=text))
        row = next(r for r in self._rows() if r["id"] == item)
        self.failed.pop(item, None)
        if row["state"] == "offline":
            self._bring(self._number(row["title"]))
        else:
            self.count += 1
            lists.set_rows({item}, get=self.count)
            self._start()
        self._tell()
        return dict(self._news(), item=item, song=self.now())

    def _typed(self, text):
        hits = self.find(text)
        return self._number(hits[0]["title"]) if hits else None

    def _start(self):
        wanted = [row for _, row in self.library.wanted()]
        if self.job or not wanted:
            return
        row = wanted[0]
        self.count += 1
        self.job = dict(id=f"j_{self.count}", item=row["id"], title=short(row["title"])["title"], stage="searching", percent=0)
        steps = [(0.5, "downloading", 8), (1.0, "downloading", 22), (1.5, "downloading", 40), (2.0, "downloading", 75),
                 (2.5, "downloaded", 100)]
        if row["title"].lower().startswith("fail"):
            self._soon(1.0, self._ended, row["id"], "This recording can't be downloaded. Choose another version.", "")
            steps = steps[:1]
        else:
            self._soon(2.8, self._ended, row["id"])
        for at, stage, percent in steps:
            self._soon(at, self._step, row["id"], stage, percent)

    def _step(self, item, stage, percent):
        if self.job and self.job["item"] == item:
            self.job.update(stage=stage, percent=percent)

    def _ended(self, item, why=None, offer=""):
        if not self.job or self.job["item"] != item:
            return
        self.job = None
        row = next((r for _, r in self.library.wanted() if r["id"] == item), None)
        self.library.set_rows({item}, get=0)
        if why:
            self.failed[item] = (why, offer)
        elif row:
            i = self._number(row["title"])
            if i is None:  # Any other title is found too.
                i = len(self.songs)
                self.songs.append((row["title"].title(), "Demo artist", 7, "major", 104))
                self.library.set_rows({item}, title=self.songs[i][0], artist=self.songs[i][1])
            self.state.pop(i, None)
            if i not in self.drafts:
                self.drafts.append(i)
            self._bring(i)
        self._start()
        self._news()

    def _bring(self, i):
        if self.rig.is_playing or self.active and i in self.inside:
            self.joining.add(i)
            self._soon(0.6, self._joined, i)
        else:
            self._make_active(i)

    def _joined(self, i):
        self.joining.discard(i)
        self.inside.add(i)
        self._news()

    def _soon(self, seconds, what, *args):
        def go():
            with self.rig.lock, self.lock:
                what(*args)
                self._tell()
        timer = threading.Timer(seconds, go)
        timer.daemon = True
        self.timers = [t for t in self.timers if t.is_alive()] + [timer]
        timer.start()

    def _do_others(self, body):
        row = next((r for r in self._rows() if r["id"] == body.get("item")), None)
        if not row:
            raise ValueError("That song is not in this list.")
        return dict(item=row["id"], choices=[
            dict(id=f"c_{n}", title=row["title"] + tail, artist=row["artist"], seconds=214 + n)
            for n, tail in enumerate((" (Official Video)", " (Live)", " Remastered"), 1)])

    def _do_play(self, body):
        i = self._song_of(body)
        if i is None or self.state.get(i) is not None:
            raise ValueError("This song isn't ready yet.")
        self.play_next = body.get("go") or "play"
        return self._do_load(dict(item=self._rendition(i)))

    def _do_load(self, body):
        i = self._song_of(body)
        self.count += 1
        number = f"q_{self.count}"
        self.next = self._request(1 if i is None else i, id=number)
        self._load(number, 1 if i is None else i)
        return self._tell(reply=True, id=number)

    def _load(self, number, i):
        """A saved song: ask first, or play."""
        if i == ASKS and self.next["code"] != "other":
            self.next.update(phase="prepared", code="other", button="Play anyway",
                             text="This Live set already has music on Drums. It would play along with the song.", text_no=1)
        else:
            self.next.update(phase="loading", can_cancel=False, show=True, button="", text="", code="")
            self._soon(0.4, self._loaded, number, i)

    def _loaded(self, number, i):
        if self.next and self.next["id"] == number:  # Else it was replaced meanwhile.
            self._make_active(i)

    def _as_active(self, i):
        keep = ("rendition", "rev", "title", "kind", "artist", "key", "bpm", "meter")
        song = self._request(i)
        self.rig.tempo = song["bpm"] or 120.0
        rows = self.library.items(self.library.current())
        return dict({k: song[k] for k in keep}, draft=i in self.drafts, by_hand=False, follows=False, why="", coming=None,
                    item=next((row["id"] for row in rows if self._number(row["title"]) == i), ""))

    def _make_active(self, i):
        self.active = self._as_active(i)
        self.next = None
        self.rig.performance.song_is_on(f"i_{i}")  # Its key stays when its chords come.
        self.inside.add(i)
        self.track.update(raw_name=self.active["title"], role="backing", volume=.85)
        if self.play_next:
            self.rig.performance._demo._run(self.play_next == "play")
        self.play_next = ""
        self._seek(0.0)

    def _seek(self, beat):
        self.rig.performance.song_time = beat
        self.rig.performance._last_tick = time.monotonic()
        self.rig._schedule_broadcast(immediate=True)

    def _tell(self, reply=False, **more):
        self.seq += 1
        self.changed("now")
        return dict(more, song=self.now()) if reply else None

    def _mine(self, body):
        if not self.next or body.get("id") != self.next["id"]:
            raise ValueError("That choice has changed. Try again.")
        return self.next

    def _do_cancel(self, body):
        self._mine(body)
        self.next = None
        return self._tell(reply=True)

    def _do_retry(self, body):
        return self._do_load(dict(text=self._mine(body)["title"]))

    def _do_full_mix(self, body):
        return self._do_retry(body)

    def _do_activate(self, body):
        request = self._mine(body)
        if body.get("agree") != request["code"]:
            raise ValueError("That choice has changed. Try again.")
        self.play_next = self.play_next or "play"
        self._load(request["id"], int(request["rendition"][-6:], 16))
        return self._tell(reply=True)

    def _do_jump(self, body):
        if not self.active or body.get("rendition") != self.active["rendition"]:
            raise ValueError("This song is no longer playing.")
        self._seek(float(body["beat"]))

    def _do_change(self, body):
        i = self._song_of(body)
        if i in self.drafts:  # Another mix is made as a whole.
            self.drafts.remove(i)
        want = dict(body.get("want") or {})
        move = want.pop("move", 0)
        now = self.mixes.get(i, {})
        self.made.setdefault(self._rendition(i), now)
        mix = dict(self.made.get(body.get("rendition"), now), **want)
        if move:
            mix["moved"] = mix.get("moved", 0) + move
        self.mixes[i] = mix
        return self._do_load(dict(item=f"i_{i}"))

    def _do_refine(self, body):
        self.unheard.pop(self._song_of(body), None)
        self._news()
        return self._reply()

    def _corrected(self, i):
        self.rev += 1
        if self.active and int(self.active["rendition"][-6:], 16) == i:
            self.active = dict(self.active, rev=self._rev(i), key=keyname(*self._key(i)))
        self.changed("library")
        return self._tell(reply=True, rev=self._rev(i), chart=self.chart(self._rendition(i)))

    def _current(self, body):
        i = self._song_of(body)
        if body.get("rev") != self._rev(i):
            raise ValueError("This song changed. Tap the chord again.")
        return i

    def _do_edit(self, body):
        i = self._current(body)
        shift = self.mixes.get(i, {}).get("pitch", 0)
        edit = {k: body[k] for k in ("beat", "root", "bass", "quality")}
        for k in ("root", "bass"):
            if edit[k] >= 0:
                edit[k] = (edit[k] - shift) % 12
        self.edits.setdefault(i, []).append(edit)
        return self._corrected(i)

    def _do_undo(self, body):
        i = self._current(body)
        chart = self.chart(self._rendition(i))
        span = next((c for c in chart["chords"] if c[0] <= body["beat"] < c[1]), None)
        mine = self.edits.get(i, [])
        for n in range(len(mine) - 1, -1, -1):
            if span and span[0] <= mine[n]["beat"] < span[1]:
                del mine[n]
                break
        return self._corrected(i)

    def _do_key(self, body):
        i = self._current(body)
        if body.get("tonic") is None:
            self.keys.pop(i, None)
        else:
            self.keys[i] = ((int(body["tonic"]) - self.mixes.get(i, {}).get("pitch", 0)) % 12, body["mode"])
        return self._corrected(i)

    def _do_follow(self, body):
        if self.active:
            self.active = dict(self.active, follows=bool(body.get("on")))
        return self._tell(reply=True)

    def _do_delete(self, body):
        i = self._song_of(body)
        if self.active and self._song_of(self.active) == i:
            kept = sum(not take["gone"] for take in self.rig.performance.book or ())
            if self.rig.is_playing:
                raise Refused("Live is playing. Stop it first.")
            if kept and not body.get("agree"):
                raise Refused("This song has 1 take. It stays in Live, muted." if kept == 1 else
                              f"This song has {kept} takes. They stay in Live, muted.", agree="takes")
            self._do_close({})
        self.state[i] = "missing"
        self.inside.discard(i)
        self.drafts = [n for n in self.drafts if n != i]
        rows = [row["id"] for entry in self.library.lists() for row in self.library.items(entry["id"]) if self._number(row["title"]) == i]
        self.library.drop(rows)
        return dict(self._news(), song=self.now())

    def _do_close(self, body):
        self.active = None
        self.track["role"] = "private"
        self.rig._schedule_broadcast(immediate=True)
        return self._tell(reply=True)

    def _do_check(self, body):
        return self._reply()

    def _do_set(self, body):
        self.work = None
        if body.get("op") == "advance":
            self.advance = bool(body.get("on"))
        else:
            self.library.list_do(body.get("op"), body.get("set") or self.library.current(), body)
            wanted = {row["id"] for _, row in self.library.wanted()}
            if self.job and self.job["item"] not in wanted:
                self.job = None
            self._start()
        self._tell()  # The next song may be another one now.
        return self._news()

    def _news(self):
        self.rev += 1
        self.changed("library")
        return dict(home=self.home())

    def _working(self, kind, text):
        rows = self._rows()
        self.work = dict(kind=kind, state="done", done=sum(r["state"] == "offline" for r in rows), total=len(rows), title="",
                         percent=None, text=text, offer="")
        return self._news()

    def _do_prepare(self, body):
        self.count += 1
        self.library.set_rows({r["id"] for r in self._rows() if r["state"] in ("missing", "failed")}, get=self.count)
        self._start()
        return dict(self._news(), song=self.now())

    def _do_stage(self, body):
        self.inside |= {i for i in range(len(self.songs)) if self.state.get(i) is None}
        return dict(self._news(), song=self.now())

    def _do_stop_stage(self, body):
        return self._reply()

    def _do_take(self, body):
        if not body.get("place"):
            return dict(places=self.places())
        return self._working("take", "My songs is on USB drive E. You can unplug it.")

    def _do_open(self, body):
        if not body.get("found"):
            return dict(places=self.places())
        return self._working("open", "Friday is open.")

    def _do_stop_work(self, body):
        self.work = self.job = None
        self.library.set_rows({row["id"] for _, row in self.library.wanted()}, get=0)
        return self._news()
