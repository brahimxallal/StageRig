"""Invented songs for --demo: the public methods of song.Songs, so the pages can be tried and checked without Studio.

Nothing is read, downloaded or written. The setlists are the real ones, in memory only. A title starting with "fail" fails, one that is not on the list goes through
the steps of a new song, "Open Water" is new too, and "Borrowed Time" asks before it loads.
"""
import re
import threading
import time
import zlib

from library import Library, fold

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
    """The setlists of the library, without a disk."""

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
        self.edits, self.keys = {}, {}  # By song: the player's chords and key.
        self.mixes = {}                 # By song: what "change" asked for.
        self.state = dict(UNSAVED)
        self.online_on, self.advance, self.studio_state = True, False, "ready"
        self.work, self.count, self.timers = None, 0, []
        self.taps = {}  # The answers to taps that were already taken.
        self.library = Shelf("", "")
        tonight = self.library.list_new("Tonight", [dict(title=s[0], artist=s[1]) for s in SONGS])
        for n, item in enumerate(self.library.data["setlists"][tonight]["items"]):
            item["id"] = f"i_{n}"

    # --- What Songs offers beside the pages ---
    def receive(self, address, args):
        return False

    def poll(self):
        pass

    sync = reset = forget = poll

    def close(self):
        for timer in self.timers:
            timer.cancel()

    def busy(self):
        return False

    def span(self):
        return None

    def active_id(self):
        return self.active["rendition"] if self.active else None

    # --- What the pages read ---
    def _name(self, i):
        return SONGS[i][0], SONGS[i][1]

    def _key(self, i):
        tonic, mode = self.keys.get(i, SONGS[i][2:4])
        return (tonic + self.mixes.get(i, {}).get("pitch", 0)) % 12, mode

    def _bpm(self, i):
        return float(SONGS[i][4] * self.mixes.get(i, {}).get("factor", 1.0))

    def _rendition(self, i):
        mix = self.mixes.get(i)
        return f"r_{(zlib.crc32(repr(sorted(mix.items())).encode()) & 0xffffff if mix else 0):06x}{i:06x}"

    def _rev(self, i):
        return f"{zlib.crc32(repr((self.keys.get(i), self.edits.get(i))).encode()):010x}"

    def _meter(self, i):
        return self.mixes.get(i, {}).get("meter") or ([6, 8] if i == THREE else [4, 4])

    def row(self, i):
        title, artist = self._name(i)
        state = "offline" if self.state.get(i) is None else "missing"
        saved = state == "offline"
        return dict(id=self._rendition(i) if saved else f"i_{i}", title=title, artist=artist, key=keyname(*self._key(i)) if saved else "",
                    bpm=self._bpm(i) if saved else None, seconds=200 + 7 * i, state=state,
                    live=saved and i < 3, fix="" if saved else "prepare", why="")

    def _number(self, title):
        """Which song a setlist row means, or None for a title that isn't on the list above."""
        return next((i for i, song in enumerate(SONGS) if fold(song[0]) == fold(title)), None)

    def _rows(self):
        out = []
        for item in self.library.items(self.library.current()):
            i = self._number(item["title"])
            row = dict(title=item["title"], artist=item["artist"], key="", bpm=None, seconds=None, state="missing",
                       live=False, fix="prepare", why="") if i is None else self.row(i)
            out.append(dict(row, id=item["id"]))
        return out

    def now(self, role="control"):
        with self.lock:
            out = dict(seq=self.seq, active=self.active)
            if role != "control":
                return out
            return dict(out, next=self.next or self._following(),
                        live=dict(text="", prepare=None, check=False),
                        studio=dict(state=self.studio_state, online=self.online_on, size=0 if self.studio_state == "ready" else 170,
                                    provider="GPU", stems=True, busy=""))

    def _following(self):
        """Without a request, the song after Active in the setlist is Next."""
        titles = [r["title"] for r in self._rows()]
        n = titles.index(self.active["title"]) + 1 if self.active and self.active["title"] in titles else len(titles)
        i = self._number(titles[n]) if n < len(titles) else None
        if i is None or self.state.get(i) is not None:
            return None
        return self._request(i, id="", item=self._rows()[n]["id"], phase="prepared", source="setlist",
                             button="" if self.rig.is_playing else "Load")

    def home(self, local=False):
        with self.lock:
            rows, lists = self._rows(), self.library
            missing = [r["title"] for r in rows if r["state"] != "offline"]
            recent = [self.row(i) for i in (6, 3)]
            return dict(rev=self.rev, local=local, advance=self.advance, rig_songs=0, found=[], trouble="",
                        set=dict(id=lists.current(), name=lists.name_of(lists.current()), offline=len(rows) - len(missing),
                                 total=len(rows), missing=missing, work=self.work, songs=rows),
                        sets=lists.lists(), undo=lists.undo_line(),
                        recent=[r for r in recent if r["title"] not in [row["title"] for row in rows]])

    def find(self, text):
        words = re.findall(r"\w+", str(text).casefold())
        hits = [i for i in range(len(SONGS)) if words and all(w in " ".join(self._name(i)).casefold() for w in words)]
        return [self.row(i) for i in hits[:8]]

    def online(self, text):
        return [f"{str(text).strip()} {tail}" for tail in ("live", "acoustic")] if self.online_on else []

    def chart(self, rendition, rev=""):
        try:
            i = int(rendition[-6:], 16)
            SONGS[i]
        except (ValueError, IndexError, TypeError):
            return None
        tonic, mode = self._key(i)
        meter, shift = self._meter(i), self.mixes.get(i, {}).get("pitch", 0)
        num, den = meter
        bar = num * 4 / den
        pulse = 2 if meter == [6, 8] else num
        base = SONGS[i][2] + shift  # A corrected key names the chords differently, it does not move them.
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
        chords[10][2:4] = -2, -2
        chords[-1][2:4] = -1, -1
        if i == 6:  # The longest names a chart can have.
            chords[1][2:5] = 10, 8, "hdim7"
            chords[2][2:5] = 1, 11, "minmaj7"
        for edit in self.edits.get(i, []):
            for c in chords:
                if c[0] <= edit["beat"] < c[1]:
                    c[2:] = (edit["root"] + shift) % 12 if edit["root"] >= 0 else edit["root"], \
                            (edit["bass"] + shift) % 12 if edit["bass"] >= 0 else edit["bass"], edit["quality"], 2
        out = dict(format=1, rendition=rendition, rev=self._rev(i), title=SONGS[i][0], artist=SONGS[i][1], tier="pro",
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
        return out

    def file(self, rendition, kind):
        chart = self.chart(rendition)
        if not chart or kind == "wav":
            return None  # The demo has no audio.
        return f"{chart['title']} - {chart['artist']}\nKey {keyname(chart['tonic'], chart['mode'])}, {chart['bpm']:g} BPM\n"

    def places(self):
        with self.lock:
            rows = self._rows()
        missing = [dict(title=r["title"], why="not prepared") for r in rows if r["state"] != "offline"]
        return dict(total=len(rows), ready=len(rows) - len(missing), size=640, small=2, missing=missing,
                    drives=[dict(id="d_1", name="USB drive E, GIG", free=14200), dict(id="d_2", name="USB drive F, OLD", free=310),
                            dict(id="d_3", name="This PC, Documents", free=88000)],
                    found=[dict(id="f_1", name="Tonight", offline=18, total=18, where="USB drive E")])

    def pc(self):
        with self.lock:
            return dict(studio=self.now()["studio"], message="", work=None, forced=False, reveal="",
                        space=dict(songs=640, cache=1200, studio=2600, free=88000),
                        songs=[self.row(i) for i in range(len(SONGS)) if self.state.get(i) is None])

    def pc_do(self, body):
        with self.lock:
            kind = body.get("do")
            if kind == "enable":
                self.studio_state, self.online_on = "ready", True
            elif kind == "online":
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
            SONGS[i]
        except (ValueError, IndexError):
            text = str(body.get("text", "")).strip()
            if not text:
                raise ValueError("Type a title or a link.") from None
            hits = self.find(text)
            i = int(hits[0]["id"][2:]) if hits else None
        return i

    def _request(self, i, **more):
        saved = self.state.get(i) is None
        title, artist = self._name(i)
        out = dict(id="", item="", rendition=self._rendition(i) if saved else None, rev=self._rev(i) if saved else None,
                   title=title, artist=artist, key=keyname(*self._key(i)) if saved else "", bpm=self._bpm(i) if saved else None,
                   meter=self._meter(i) if saved else None, seconds=200 + 7 * i, phase="finding", percent=None, text="",
                   text_no=0, button="", code="", can_cancel=True, show=False, source="player", offer="", choices=[])
        out.update(more)
        return out

    def _do_load(self, body):
        i = self._song_of(body)
        text = str(body.get("text", "")).strip()
        self.count += 1
        number = f"q_{self.count}"
        if i is None:  # A title that is not on the list is found "online" as the second song.
            i = 1
            if text.lower().startswith("fail"):
                self.next = self._request(i, id=number, title=text, artist="", rendition=None, rev=None, key="", bpm=None,
                                          meter=None, seconds=None)
                self._later(0.6, number, phase="failed", offer="retry", text_no=1,
                            text="This recording can't be downloaded. Choose another version.")
                return self._tell(reply=True, id=number)
        saved = self.state.get(i) is None
        self.next = self._request(i, id=number)
        if saved:
            self._later(0, number, phase="prepared")
            self._load(number, i)
        elif not self.online_on:
            self.next.update(phase="failed", offer="online", text_no=1,
                             text="Not in your saved songs. Turn on online search on the PC to find it.")
        else:
            title, artist = self._name(i)
            self.next["choices"] = [dict(id=f"c_{n}", title=title + tail, artist=artist, seconds=214 + n)
                                    for n, tail in enumerate((" (Official Audio)", " (Live)", " Remastered"), 1)]
            for delay, phase, percent in ((0.8, "downloading", 40), (1.6, "separating", 20), (2.4, "beat", None), (3.0, "bars", 70)):
                self._later(delay, number, phase=phase, percent=percent)
            self._later(3.6, number, ready=i)
        return self._tell(reply=True, id=number)

    def _load(self, number, i):
        """A saved song: ask first, wait for Live to stop, or load."""
        if self.rig.is_playing:
            self.next.update(phase="prepared")
        elif i == ASKS and self.next["code"] != "other":
            self.next.update(phase="prepared", code="other", button="Load anyway",
                             text="This Live set already has music on Drums. It would play along with the song.", text_no=1)
        else:
            self.next.update(phase="loading", can_cancel=False, show=True, button="", text="", code="")
            self._later(0.4, number, live=i)

    def _later(self, seconds, number, ready=None, live=None, **change):
        def go():
            with self.rig.lock, self.lock:
                if not self.next or self.next["id"] != number:
                    return  # Cancelled or replaced meanwhile.
                if ready is not None:
                    self.state.pop(ready, None)
                    self.rev += 1
                    self.changed("library")
                    keep = self.next["choices"]
                    self.next = self._request(ready, id=number, choices=keep, phase="prepared")
                    self._load(number, ready)
                elif live is not None:
                    self._make_active(live)
                else:
                    self.next.update(change)
                self._tell()
        if seconds == 0:
            return go()
        timer = threading.Timer(seconds, go)
        timer.daemon = True
        self.timers = [t for t in self.timers if t.is_alive()] + [timer]
        timer.start()

    def _make_active(self, i):
        keep = ("rendition", "rev", "title", "artist", "key", "bpm", "meter")
        song = self._request(i)
        self.active = dict({k: song[k] for k in keep}, by_hand=False, follows=False, why="", coming=None)
        self.next = None
        self.rig.tempo = self.active["bpm"]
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
        if not self.next:  # The following song of the setlist.
            following = self._following()
            if not following:
                raise ValueError("That choice has changed. Try again.")
            return self._do_load(dict(item=following["item"]))
        request = self._mine(body)
        if body.get("agree") != request["code"]:
            raise ValueError("That choice has changed. Try again.")
        if self.rig.is_playing:
            raise ValueError("Live is playing. Stop it, then tap Load.")
        self._load(request["id"], int(request["rendition"][-6:], 16))
        return self._tell(reply=True)

    def _do_jump(self, body):
        if not self.active or body.get("rendition") != self.active["rendition"]:
            raise ValueError("This song is no longer playing.")
        self._seek(float(body["beat"]))

    def _do_change(self, body):
        i = self._song_of(body)
        want = dict(body.get("want") or {})
        move = want.pop("move", 0)
        mix = dict(self.mixes.get(i, {}), **want)
        if move:
            mix["moved"] = mix.get("moved", 0) + move
        self.mixes[i] = mix
        return self._do_load(dict(item=f"i_{i}"))

    def _do_refine(self, body):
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

    def _do_close(self, body):
        self.active = None
        return self._tell(reply=True)

    def _do_check(self, body):
        return self._reply()

    def _do_set(self, body):
        self.work = None
        if body.get("op") == "advance":
            self.advance = bool(body.get("on"))
        else:
            self.library.list_do(body.get("op"), body.get("set") or self.library.current(), body)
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
        rows = self._rows()
        missing = [r["title"] for r in rows if r["state"] != "offline"]
        return self._working("prepare", "%d of %d songs work offline. Not ready: %s." % (
            len(rows) - len(missing), len(rows), ", ".join(missing)))

    def _do_stage(self, body):
        return self._working("prepare", "The saved songs are in Live.")

    def _do_stop_stage(self, body):
        return self._reply()

    def _do_take(self, body):
        if not body.get("place"):
            return dict(places=self.places())
        return self._working("take", "Tonight is on USB drive E. You can unplug it.")

    def _do_open(self, body):
        if not body.get("found"):
            return dict(places=self.places())
        return self._working("open", "Tonight is open.")

    def _do_stop_work(self, body):
        self.work = None
        return dict(home=self.home())
