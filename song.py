"""Songs: what the player asks for, the work behind it, and what the pages read about it.

Library keeps what lasts, LiveSongs decides what Live plays, Studio makes new recordings. This file joins them.
Locks, always in this order: rig.lock, songs.lock, then the library's own. While one of the first two is held,
nothing here waits, reads the disk or talks to a process, because a tap on a pad waits for the same lock.
"""

from collections import OrderedDict, deque
from contextlib import suppress
from functools import lru_cache
import math
import wave
import json
import os
from pathlib import Path
import subprocess
import threading
import time

import library as lib
from live_songs import LiveSongs
from setlist_folder import Carrier
from studio import Gone, Held, Stopped, Studio
from studio_device import FLAGS, MB, Trouble, device, free, low_priority, memory_tight, need, probe, save_device, studio_root

IDLE = 5.0  # The songs thread ends after this many seconds without work.
CACHE_LIMIT = 4_000_000_000
CHANGED = "This song changed. Tap the chord again."
REPLACED = "This song was replaced."
TAKE = "Finish the take first, then tap Play."
TAPS = ("grab", "play", "others", "load", "cancel", "retry", "full_mix", "activate", "jump", "change", "edit", "undo",
        "settle", "key", "refine", "follow", "close", "check", "set", "prepare", "stage", "stop_stage", "take", "open",
        "stop_work")
PC_TAPS = ("online", "repair", "stop", "recheck_gpu", "free_space", "reveal", "remove")
# Where each step of a new song ends on its one bar, from 0 to 100. The steps before it end where it begins.
BAR = {"finding": (0, 8), "downloading": (8, 40), "separating": (40, 60), "decoding": (40, 43),
       "beat": (43, 80), "bars": (80, 85), "rendering": (85, 90), "chords": (90, 96), "sections": (96, 99)}

# Why a song can't be prepared: what the player reads, and the second way that the page offers.
WHY = {
    "offline": ("No internet on the PC. Saved songs still work.", "retry"),
    "online": ("Online search is off. On the PC, open Songs, the menu, This PC, and turn it on.", "online"),
    "tools": ("The download tools aren't ready. Tap Try again.", "retry"),
    "none": ("New songs need Third Hand on a Windows PC.", ""),
    "not_found": ("Nothing found. Add the artist, or paste a link.", ""),
    "too_long": ("This recording is too long. Choose a shorter one.", ""),
    "refused": ("This recording can't be downloaded. Choose another version.", ""),
    "blocked": ("YouTube refuses this PC right now. Wait a while, then tap Try again.", "retry"),
    "damaged": ("A download was damaged. Tap Try again.", "retry"),
    "start": ("The download tools don't start on this PC. Restart the PC, then tap Try again.", "retry"),
    "slow": ("The download stopped. Tap Try again.", "retry"),
    "beat": ("No beat found. Choose another version.", ""),
    "audio": ("This recording can't be read. Choose another version.", ""),
    "space": ("Free at least %d MB on the PC, then tap Try again.", "space"),
    "memory": ("The PC is short of memory. Close other programs, then tap Try again. What is done is kept.", "retry"),
    "twice": ("This song stopped the download tools twice. Choose another version, or tap Try again.", "retry"),
    "gone": ("The recording is missing on this PC.", "retry"),
    "changed": ("The recording was changed on this PC.", "retry"),
    "failed": ("The song couldn't be prepared. Tap Try again.", "retry"),
}
# The same for the add-on itself. Only the PC shows these.
STUDIO_WHY = {
    "offline": "No internet on the PC. Try again when it is back.",
    "slow": "The download stopped. Try again, it goes on where it stopped.",
    "space": "Free at least %d MB on the PC, then try again.",
    "memory": "The PC is short of memory. Close other programs, then try again. What is done is kept.",
    "damaged": "A download was damaged. Try again.",
    "start": "The download tools don't start on this PC. Restart the PC, then try again.",
}
GETTING = "Getting the download tools"


@lru_cache(maxsize=32)
def waveform(path, mtime_ns):
    """Sample a fixed amount of an exported WAV, independent of chart analysis and song length."""
    with wave.open(str(path), "rb") as audio:
        frames = audio.getnframes()
        if audio.getsampwidth() != 2 or audio.getnchannels() != 2 or frames < 512:
            return []
        width = min(frames // 512, 1024)
        peaks = []
        for i in range(512):
            audio.setpos(i * frames // 512)
            samples = memoryview(audio.readframes(width)).cast("h")
            peaks.append(max(max(samples, default=0), -min(samples, default=0)))
        scale = max(1, max(peaks))
        return [round(255 * math.sqrt(v / scale)) for v in peaks]


class Ask:
    """The working half of a request. The half that waits for Live is in LiveSongs."""

    def __init__(self, text="", wish=None, **more):
        self.id = ""
        self.text = self.title = text           # what was typed, and the name the player reads
        self.artist, self.seconds = "", None
        self.wish = wish or lib.want({})
        self.source = self.version = self.item = self.setlist = ""
        self.name = None                        # (title, artist) that the player gave a setlist row
        self.typed = False                      # a setlist row that still has the words the player typed
        self.go = ""                            # "play" or "stop": what Live does with the song, see LiveSongs
        self.choices, self.explicit = [], False
        self.work = ""                          # "", "make", "check" or "copy": what is left to do
        self.wait = ""                          # "full": goes on when Live stands still
        self.phase, self.percent, self.said, self.offer, self.rev = "finding", None, "", "", ""
        self.note = ""                          # what the player should know about the finished song
        self.mark = None                        # Live as it was at the tap
        self.__dict__.update(more)

    @property
    def key(self):
        """Two requests with the same key are the same work."""
        return self.source or lib.fold(self.text), lib.canonical(self.wish)

    def again(self, **more):
        fields = {k: getattr(self, k) for k in ("title", "artist", "seconds", "source", "version", "item", "setlist",
                                                "name", "typed", "go", "choices", "explicit", "mark")}
        return Ask(self.text, dict(self.wish), **dict(fields, **more))


class Job:
    """One piece of work of the songs thread."""

    def __init__(self, kind, ask=None, **more):
        self.kind, self.ask, self.stop = kind, ask, threading.Event()
        self.keys = {ask.key} if ask else set()
        self.phase, self.percent, self.falls, self.told = "", None, 0, 0.0
        self.phase_start, self.elapsed = None, {}
        self.__dict__.update(more)


class Run:
    """The songs of the list that are on their way, one after the other. What the pages show of the one in work."""

    def __init__(self):
        self.item = self.title = self.text = ""
        self.phase, self.percent = "waiting", 0
        self.floor = 0                          # percent that went to the download tools before the first song
        self.trouble = None                     # why the download tools couldn't be installed
        self.wait, self.again, self.offline, self.crashes, self.renewed = "", 0.0, None, 0, False


class Songs:
    def __init__(self, rig, library=None, studio=None, live=None, clock=time.monotonic, app=""):
        root, output = studio_root(), lib.own_folder(Path.home() / "Music")
        self.rig, self.clock = rig, clock
        self.library = library or lib.Library(root / "library", output)
        self.studio = studio or Studio(root, self.library.output)
        self.cache = self.studio.base.parent / "cache"
        self.live = live or LiveSongs(rig.send_osc, self.library, self._live_changed, clock)
        self.live.changed = self._live_changed
        self.live.listed = self._listed
        self.carrier = Carrier(self.library, app=app, changed=self._carried, busy=self._taking, ready=self._arrived)
        self.changed = lambda what: None        # "now" or "library". Only sets a flag
        self.log = lambda error, **more: None   # the server's list of errors
        self.lock = threading.RLock()
        self.work = threading.Condition(self.lock)
        self.seq = 0
        self.ask = self.job = self.thread = self.run = None
        self.closed = False
        self._count = self._homes = self._made = 0
        self._taps = OrderedDict()              # tap -> [time, done, reply, refusal]
        self._picks = OrderedDict()             # "c_7" -> (request, recording)
        self._ideas = OrderedDict()             # typed text -> (time, suggestions, {suggestion: recording})
        self._refused = set()                   # recordings that the site doesn't give away
        self._idea = None                       # the suggestion that waits for the songs thread
        self._errands = deque()                 # small steps on the disk
        self._refines = []                      # versions whose Pro chart the player asked for
        self._no_pro = set()                    # versions whose Pro chart failed since the start
        self._short = False                     # a separation filled the PC's memory since the start
        self._old = None                        # folders of the old cache that are left to read
        self._setup = ""                        # a sentence while the add-on is or will be installed
        self._chores = []                       # taps on the PC page: "gpu", "space"
        self._message = self._reveal = ""
        self._found, self._looked = [], None
        self._cap, self._model = dict(provider="cpu", forced=False, tested=False), False
        self._pace, self._tight, self._later = "full", False, False
        self._born = clock()
        # Live, as its packets tell it
        self._playing, self._starts = False, 0
        self._heard = self._stood = self._lost = None
        self._phone = False                     # a phone has opened the Songs tab, so the tools will be wanted
        self._pos = None                        # (beat, tempo, when)
        self._past = None                       # (since when the song is over, whether a jump led there)
        self._ends = {}                         # version -> the last beat of its chart
        self._seen = None
        self._played = ""                       # the setlist row that was loaded last
        self._why = {}                          # setlist row -> (why its song isn't there, the second way)
        self._others = {}                       # setlist row -> the recordings that were found
        self._picked = {}                       # setlist row -> the recording that the player chose under "Wrong song?"
        self._marks = {}                        # typed setlist row -> Live as it was at that tap
        self._hold = None                       # a better chart that waits for its moment, see _improve
        self._said, self._said_no, self._in_live = "", 0, []

    def _listed(self):
        """The songs of the open list. Live keeps their tracks."""
        return [row["version"] for row in self.library.items(self.library.current()) if row["version"]]

    @property
    def rev(self):
        """Counts what changes on the home page."""
        return self.library.changes + self._homes

    def _tell(self, *what):
        with self.lock:
            if "library" in what:
                self._homes += 1
            if not what or "now" in what:
                self.seq += 1
        for name in what or ("now",):
            self.changed(name)

    # --- What the pages read ---

    def now(self, role="control"):
        with self.rig.lock, self.lock:
            live = self.live.state()
            out = {"seq": self.seq, "active": self._active(live)}
            if role != "control":
                return out
            run = live["prepare"]
            out["next"] = self._next(live) or self._following_line(live)
            out["live"] = {
                "text": live["message"], "check": live["message"].startswith("Check tracks"),
                "prepare": run and {"done": run["done"], "of": run["of"], "running": run["running"], "text": run["message"]},
            }
            out["studio"] = self._studio()
            out["work"] = self.run and {k: getattr(self.run, k) for k in ("item", "title", "phase", "percent", "text")}
            return out

    def _active(self, live):
        song = live["active"] or live["manual"]
        if not song or not song["id"]:
            return None
        version = self.library.version(song["id"]) or dict(song)
        hold = self._hold if self._hold and self._hold["version"] == song["id"] else None
        coming = hold and hold["beat"] is not None and {"rev": hold["new"], "beat": hold["beat"]} or None
        return {
            "rendition": song["id"], "rev": hold["rev"] if hold else version["revision"],
            **lib.short(version["title"]), "artist": version["artist"], "key": hold["key"] if hold else version["key"],
            "bpm": song["bpm"], "meter": list(song["meter"]), "by_hand": song is live["manual"],
            "follows": bool(song["follows"]), "why": song["why"], "coming": coming,
        }

    def _line(self, version, **more):
        """The next song as the pages read it. version may be unknown yet."""
        about = version and self.library.about(version) or {}
        saved = version and self.library.version(version)
        line = {"id": "", "item": "", "rendition": version or None, "rev": saved["revision"] if saved else None,
                **lib.short(about.get("title", "")), "artist": about.get("artist", ""), "key": about.get("key", ""), "bpm": about.get("bpm"),
                "meter": about.get("meter"), "seconds": about.get("seconds"), "phase": "prepared", "percent": None,
                "text": "", "text_no": 0, "button": "", "code": "", "can_cancel": False, "show": False,
                "source": "player", "offer": ""}
        line.update(more)
        return line

    def _next(self, live):
        song = live["next"]
        if not song:
            return None
        ask = self.ask if self.ask and self.ask.id == song["request"] else Ask(song["title"])
        version, waiting, phase = song["id"] or ask.version, song["state"] == "preparing", ask.phase
        if ask.work in ("make", "check") and phase not in ("failed", "tools") and not self._may(ask.wait):
            phase = "paused"
        line = self._line(version, id=song["request"], item=ask.item, phase=phase if waiting else song["state"],
                          text=ask.said if waiting else song["message"] or ask.note, button=song["button"], code=song["code"],
                          can_cancel=song["state"] != "loading", offer=ask.offer, text_no=self._said_no,
                          percent=ask.percent if waiting else None)
        if not version:
            line.update(lib.short(ask.title), artist=ask.artist, seconds=ask.seconds)
        line["rev"] = line["rev"] or ask.rev or None
        if song["code"] == "file" and self._can():
            line["offer"] = "retry"
        line["show"] = bool(line["rev"]) and (song["state"] == "loading" or not self.rig.connected
                                              or not self._current(live))
        return line

    def _current(self, live):
        song = live["active"] or live["manual"]
        return song["id"] if song else None

    def _following(self, live):
        """The row after the active song in the open setlist, or None."""
        version = self._current(live)
        rows = self.library.items(self.library.current()) if version else []
        here = [n for n, row in enumerate(rows) if row["version"] == version]
        here = [n for n in here if rows[n]["id"] == self._played] or here
        return rows[here[0] + 1] if here and here[0] + 1 < len(rows) else None

    def _following_line(self, live):
        """Once a song is over, the one below it in the list is one tap away."""
        row = self._following(live) if self._over() and not self._taking() else None
        if not row or self._state(row["version"]) != "offline":
            return None
        return self._line(row["version"], item=row["id"], source="setlist", button="Play")

    def _studio(self):
        job, busy = self.job, ""
        if job and job.kind == "refine":
            busy = "Finding Pro chords for %s" % (self.library.about(job.version) or {}).get("title", "a song")
        elif job and job.kind == "model":
            busy = "Getting the part that separates instruments"
        return {
            "state": self._studio_state(), "online": self.library.setting("online"), "size": self.studio.size(),
            "provider": "GPU" if self._cap["provider"] == "dml" else "CPU", "stems": self.studio.stems(), "busy": busy,
        }

    def _studio_state(self):
        return "installing" if self._setup else self.studio.state()

    def _can(self):
        """Whether Third Hand could make a recording again."""
        return self._studio_state() in ("ready", "installing")

    def _state(self, version):
        """offline, working, missing or damaged, as of the last look at the disk."""
        if not version:
            return "missing"
        state = self.library.state(version)
        return "working" if state != "offline" and version in self.carrier.coming() else state

    def _row(self, version, live, item=None):
        """A row of a list: a setlist row, or a saved song.

        state: offline (saved), waiting (for its download), working, failed, missing or damaged. live and joining say
        whether an offline song is in the open set, or on its way there."""
        about = version and self.library.about(version) or {}
        state, (why, offer), item = self._state(version), ("", ""), item or {}
        if state == "offline":
            why = live["misses"].get(version, "")
        elif item:
            ask = self.ask
            why, offer = self._why.get(item["id"], ("", "retry"))
            if ask and ask.item == item["id"] and ask.work and ask.phase != "failed" or \
                    self.run and self.run.item == item["id"]:
                state = "working"
            elif item["get"]:
                state = "waiting"
            elif why:
                state = "failed"
        return {"id": item.get("id") or version, **lib.short(about.get("title") or item.get("title", "")),
                "artist": about.get("artist") or item.get("artist", ""), "key": about.get("key", ""),
                "bpm": about.get("bpm"), "seconds": about.get("seconds"), "state": state, "rendition": version or None,
                "live": version in live["inLive"], "joining": version in live["joining"],
                "check": bool(state == "offline" and about.get("review")), "why": why, "offer": offer}

    def _rows(self, versions=(), items=()):
        with self.rig.lock, self.lock:
            live = self.live.state()
            return [self._row(i["version"], live, i) for i in items] + [self._row(v, live) for v in versions]

    def home(self, local=False):
        self._open()
        self._look(local)
        rev = self.rev  # Read first: a change during the rest gets a later number, and the page asks again.
        setlist = self.library.current()
        items = self.library.items(setlist)
        rows = self._rows(items=items)
        with self.lock:
            found = list(self._found)
        return {
            "rev": rev, "local": bool(local), "advance": self.library.setting("advance"),
            "set": {"id": setlist, "name": self.library.name_of(setlist), "total": len(rows),
                    "missing": sum(r["state"] in ("missing", "damaged", "failed") for r in rows),
                    "work": self._set_work(setlist), "songs": rows},
            "sets": self.library.lists(), "undo": self.library.undo_line(),
            "recent": self._rows(self.library.recent(10, {i["version"] for i in items})),
            "found": found, "trouble": self.library.trouble,
        }

    def _set_work(self, setlist):
        """What the copy thread does with this setlist."""
        carried = self.carrier.work
        if not carried or carried["setlist"] != setlist:
            return None
        return dict({k: v for k, v in carried.items() if k != "setlist"}, title=lib.short(carried["title"])["title"])

    def find(self, text):
        self._open()
        text = str(text)[:200]
        return (self._rows(self.library.find(text)) + self._rows(items=self.library.waiting(text)))[:8]

    def online(self, text):
        """Titles from the internet while the player types. Without online search no part of the text leaves the PC."""
        text = " ".join(str(text).split())
        if not 3 <= len(text) <= 120 or "://" in text:
            return []
        self._open()
        self._look_at_studio()
        key, now = lib.fold(text), self.clock()
        with self.lock:
            if self.closed or not self.library.setting("online") or self._studio_state() != "ready":
                return []
            known = self._ideas.get(key)
            if known and now - known[0] < 600:
                return list(known[1])
            if self._idea:  # A newer text replaces the one that waits.
                self._idea.stop.set()
                self._idea.done.set()
            if self.job and self.job.kind not in ("errand", "idea") or self.ask and self.ask.work:
                return []
            idea = self._idea = Job("idea", text=text, done=threading.Event(), found=[])
            self._wake()
        idea.done.wait(8)
        with self.lock:
            idea.stop.set()
            if self._idea is idea:
                self._idea = None
        return idea.found

    def chart(self, rendition, rev=""):
        if not isinstance(rendition, str):
            return None
        with self.lock:
            hold = self._hold
            if hold and hold["version"] == rendition and rev == hold["rev"]:
                return hold["page"]
        self._open()
        return self._page(rendition)

    def _page(self, version):
        page = self.library.chart(version)
        if page is None:
            return None
        entry = self._entry(version)
        made = entry.get("made") or {}
        with self.lock:
            self._ends[version] = page["end"]
        last, timing = getattr(self, "_last_timing", (None, None))
        return dict(page, recording=entry.get("recording", ""), mute=list(made.get("mute", [])), factor=made.get("factor", 1.0),
                    **({"timing": timing} if last == version else {}))

    def envelope(self, rendition):
        # Runs on the HTTP request thread, never under rig.lock or on a tap.
        path = self.file(rendition, "wav")
        if path:
            with suppress(OSError, EOFError, wave.Error, ValueError, TypeError):
                return waveform(path, path.stat().st_mtime_ns)
        return []

    def file(self, rendition, kind):
        self._open()
        if kind == "wav":
            version = self.library.version(rendition)
            path = version and self.library.output / version["file"]
            return path if path and path.is_file() else None
        page = self.library.chart(rendition) if kind in ("text", "chordpro") else None
        return lib.sheet(page, kind) if page else None

    def places(self):
        self._open()
        return self.carrier.places(self.library.current())

    # --- What the library knows, from memory ---

    def _entry(self, version):
        """The library's own record of a version, for what about() leaves out."""
        with self.library.lock:
            return dict(self.library.data["versions"].get(version) or {})

    def _source_of(self, recording):
        with self.library.lock:
            return self.library.data["recordings"].get(recording, {}).get("source", "")

    def _saved(self, source, wish):
        """The version of a recording that was made for this wish, or an empty string."""
        return self.library.match("https://youtu.be/" + source[3:], wish)["version"] if source[:3] == "yt:" else ""

    # --- Opening the library ---

    def _open(self):
        """Never with a lock held. The first call reads the disk."""
        if self.closed:
            raise ValueError("Third Hand is closing.")
        if self.library.opened:
            return
        self.library.open()
        self.library.new = False
        with self.rig.lock:
            if self.rig.connected:
                self.live.sync()  # Live's song may be known now.
        self._tell("now", "library")

    def _look_at_studio(self):
        """Never with a lock held."""
        if self._setup:
            return
        before = self.studio.state()
        if self.studio.look() != before:
            self._tell()

    def _look(self, local):
        """The Songs tab was opened: look at the files of the setlist and at the drives, but don't let the page wait."""
        with self.lock:
            if self._looked is not None and self.clock() - self._looked < 10:
                return
            self._looked = self.clock()
            self._phone = self._phone or not local
        self._errand(self._look_now)

    def _look_now(self):
        self._look_at_studio()
        if self._phone is True and self._studio_state() == "off" and self.library.setting("online"):
            self._phone = "done"  # Once. By the first typed title the download tools may be there already.
            self._install(GETTING)
        before = self.library.changes
        for version in {i["version"] for i in self.library.items(self.library.current())} - {""}:
            self.library.fresh(version)
        found = self.carrier.found()
        if self.library.changes != before or found != self._found:
            self._found = found
            self._tell("library", "now")
        if self._old is None and not self.library.read_only:
            self._old = self.library.old_folders(self.cache)

    def _begin(self):
        """Once after the start: songs that were on their way go on, and Live's song gets its chart."""
        if not self.library.opened and not (self.library.root / "library.json").is_file():
            return
        self._open()
        self._look_at_studio()
        self._go()

    # --- Taps ---

    def do(self, body, local=False):
        """One tap. ValueError(sentence) means refused."""
        kind = body.get("do") if isinstance(body, dict) else None
        if kind not in TAPS:
            raise ValueError("Unknown action.")
        tap = body.get("tap")
        if tap is None:
            return self._perform(kind, body)
        if not isinstance(tap, str) or not 1 <= len(tap) <= 40:
            raise ValueError("Tap again.")
        with self.lock:
            now = self.clock()
            while self._taps and (len(self._taps) > 63 or now - next(iter(self._taps.values()))[0] > 600):
                self._taps.popitem(last=False)
            known = self._taps.get(tap)
            entry = known or self._taps.setdefault(tap, [now, threading.Event(), None, None])
        if known:  # The same tap once more, because its answer was lost.
            entry[1].wait(10)
        else:
            try:
                entry[2] = self._perform(kind, body)
            except ValueError as error:
                entry[3] = str(error)
            finally:
                entry[1].set()
        if entry[2] is None:
            raise ValueError(entry[3] or "Tap again.")
        return entry[2]

    def _perform(self, kind, body):
        self._open()
        return dict({"ok": True}, **getattr(self, "_do_" + kind)(body))

    def _song(self, **more):
        return dict(more, song=self.now())

    # A song that is wanted: it comes by itself, whatever else happens

    def _do_grab(self, body):
        """Typed words, a suggestion, a link or a saved song goes to the top of the list. A row that isn't there yet,
        or another recording for it, stays where it is. The rest happens by itself."""
        ask, store = self._read(body), self.library
        # Always later than the songs that wait already, even in the same moment.
        wanted = max([int(time.time() * 1000)] + [row["get"] + 1 for _, row in store.wanted()])
        saved = ask.version and store.fresh(ask.version) == "offline"
        if ask.explicit and ask.item and not saved:
            ask.version = self._saved(ask.source, ask.wish)
            saved = ask.version and store.fresh(ask.version) == "offline"
        about = store.about(ask.version) if ask.version else None
        found = {"title": about["title"], "artist": about["artist"], "recording": about["recording"],
                 "version": ask.version} if about else {"title": ask.title, "artist": ask.artist, "recording": "", "version": ""}
        fields = dict(found, source=ask.source, get=0 if saved else wanted)
        if ask.item:
            store.set_rows({ask.item}, **(fields if ask.explicit else {"get": fields["get"]}))
        else:
            link = "://" in ask.text
            if link:
                ask.text = "https://youtu.be/%s?t=%d" % (ask.source[3:], ask.wish["offset"])
                fields["title"] = about["title"] if about else "Song from a link"
            ask.item = store.list_top(store.current(), dict(fields, text=ask.text if ask.typed or link else ""))
        live = self._mark()
        with self.lock:
            self._marks[ask.item] = live
            self._why.pop(ask.item, None)
            if (ask.explicit or saved) and self.run and self.run.item == ask.item and self.job and self.job.kind == "row":
                self.job.stop.set()  # The one in work is the wrong recording. The same title once more changes nothing.
        if ask.explicit:
            self._picked[ask.item] = ask.source
            self._learn(ask)
        if saved:
            self._bring(ask.item, ask.version)
        self._go()
        return self._home(item=ask.item, song=self.now())

    def _learn(self, ask):
        """The player chose this recording for the typed words."""
        about = self.library.about(ask.version) if ask.version else None
        if about:
            self.library.learn(ask.text, about["recording"], ask.version, True, self._others.get(ask.item, []))

    def _do_others(self, body):
        """"Wrong song?": what else was found for a row."""
        ask = self._read_row(body.get("item"))
        found = self._others.get(ask.item) or ([] if "://" in ask.text else self.library.match(ask.text)["choices"])
        found = [c for c in found if c["source"] != ask.source]
        if not found and "://" not in ask.text and self.online(ask.text):  # Nobody has searched for this one yet.
            with self.lock:
                found = [c for c in self._ideas[lib.fold(ask.text)][2].values() if c["source"] != ask.source]
        self._offer(ask, found)
        return {"item": ask.item, "choices": ask.choices}

    def _do_play(self, body):
        """Live switches to a saved song and plays it from the top, also while another one plays. For a take it only
        switches ("go": "stop")."""
        with self.rig.lock:
            if not self.rig.connected:
                raise ValueError("Live isn't connected.")
            if self._taking():
                raise ValueError(TAKE)
        ask = self._read({"item": body.get("item")})
        if not ask.version:
            raise ValueError("This song isn't ready yet.")
        ask.go = "stop" if body.get("go") == "stop" else "play"
        return self._load(ask)

    def _go(self):
        """Something in the list is wanted. The songs thread sees to it."""
        with self.lock:
            if self.run:
                self.run.again = 0.0  # The internet may be back. A tap doesn't wait for the next try.
            elif self.library.wanted():
                self.run = Run()
        self._wake()

    def _mark(self):
        """Live at the moment of a tap: how often it was started, and its song."""
        with self.rig.lock:
            return self._starts, self._current(self.live.state())

    def _bring(self, item, version):
        """A song is ready. If it was typed, and Live stands still as it did then or has no song yet, it becomes the
        active one. Otherwise it joins the set as a muted track, and nothing that the player hears changes."""
        with self.rig.lock:
            then = self._marks.pop(item, None)
            if not self.rig.connected:
                return
            live, now = self.live.state(), self._mark()
            fits = then is not None and (now[1] is None or then == now)
            if fits and not self._playing and not self._taking() and not live["next"] and not self.live.coming():
                self._count += 1
                self._played = item
                self.live.perform("chooseSong", {"request": "q_%d" % self._count, "id": version, "title": "",
                                                 "quiet": True})
            else:
                self.live.add(version)

    # Which song

    def _do_load(self, body):
        return self._load(self._read(body))

    def _read(self, body):
        """The request behind a Load: a version that was picked, a row, a saved song, or typed text."""
        wish = lib.want(body["want"]) if body.get("want") is not None else None
        item, text = body.get("item"), body.get("text")
        if body.get("choice") is not None:
            with self.lock:
                old, picked = self._picks.get(str(body["choice"]), (None, None))
            if old is None:
                raise ValueError("Choose the version again.")
            title, artist = lib.tidy(picked["title"], picked["artist"])
            return Ask(old.text, wish or old.wish, source=picked["source"], title=title, explicit=True, artist=artist,
                       seconds=picked["seconds"], choices=old.choices, item=old.item, setlist=old.setlist, name=None,
                       typed=old.typed)
        if isinstance(item, str) and item.startswith("r_"):
            about = self.library.about(item)
            if about is None:
                raise ValueError("This song is no longer saved.")
            ask = Ask(about["title"], wish, artist=about["artist"], source=about["source"], version=item)
        elif isinstance(item, str) and item:
            ask = self._read_row(item, wish)
        else:
            if not isinstance(text, str) or not text.strip() or len(text) > 200 and "://" not in text:
                raise ValueError("Type a title or a link.")
            ask = Ask(" ".join(text.split()), wish, typed=True)
            self._match(ask, wish)
            return ask
        if wish and ask.version:
            ask.version = self._saved(ask.source, wish)
        return ask

    def _read_row(self, item, wish=None, setlist=None):
        lists = [setlist] if setlist else [self.library.current()] + [i["id"] for i in self.library.lists()]
        for lid in lists:
            for row in self.library.items(lid):
                if row["id"] == item:
                    typed = row["text"]  # Then the names in the row are what was found, not what the player wrote.
                    ask = Ask(typed or (row["title"] + " " + row["artist"]).strip(), wish, title=row["title"],
                              artist=row["artist"], item=item, setlist=lid, version=row["version"], typed=bool(typed),
                              name=None if typed else (row["title"], row["artist"]), source=row["source"])
                    if "://" in typed:
                        self._match(ask, wish)
                    elif ask.source:
                        ask.version = ask.version or self._saved(ask.source, ask.wish)
                    elif ask.version:
                        ask.source = (self.library.about(ask.version) or {}).get("source", "")
                    elif row["recording"]:
                        ask.source = self._source_of(row["recording"])
                    if not ask.source and not ask.version:
                        self._match(ask, wish)
                    return ask
        raise ValueError("That song is not in this list.")

    def _match(self, ask, wish):
        found = self.library.match(ask.text, wish)
        ask.version, ask.source = found["version"], found["source"]
        if found["offset"]:
            ask.wish = dict(ask.wish, offset=found["offset"])
        if not ask.source or found["near"] and "://" not in ask.text:
            with self.lock:
                idea = next((titles[ask.text] for _, _, titles in self._ideas.values() if ask.text in titles), None)
            if idea and idea["source"] not in self._refused:
                ask.source, ask.seconds, ask.version = idea["source"], idea["seconds"], self._saved(idea["source"], ask.wish)
                ask.title, ask.artist = lib.tidy(idea["title"], idea["artist"])
        self._offer(ask, found["choices"])

    def _offer(self, ask, choices):
        """"Wrong version?": the other recordings, each with a name of its own for the page."""
        with self.lock:
            ask.choices = []
            for choice in choices[:4]:
                self._count += 1
                name = "c_%d" % self._count
                self._picks[name] = (ask, choice)
                ask.choices.append({"id": name, "title": choice["title"], "artist": choice["artist"],
                                    "seconds": choice["seconds"]})
            while len(self._picks) > 100:
                self._picks.popitem(last=False)

    def _resolve(self, ask):
        """Look at the disk for what is left to do. Returns why it can't be done, or an empty string."""
        if ask.source and not ask.version:
            ask.version = self._saved(ask.source, ask.wish)
        if ask.version:
            state = self.library.fresh(ask.version)
            page = self._page(ask.version)
            ask.rev = page["rev"] if page else ""
            if state == "offline" and page:
                ask.work = ""
                return ""
            if state == "offline" and not self.library.read_only:
                self._drop_broken_charts(ask.version)
            if state == "changed" and page and not self._entry(ask.version)["damaged"]:
                ask.work, ask.phase = "check", "checking"
                return ""
            if ask.version in self.carrier.coming():
                self.carrier.first(ask.item or ask.version)
                ask.work, ask.phase = "copy", "copying"
                return ""
            if self.library.about(ask.version) is None:  # A row whose song never arrived from the drive.
                ask.version = ""
                self._match(ask, None)
                if ask.version:
                    return self._resolve(ask)
        if ask.version:
            # The same mix again. It keeps its first beat and its tempo, so the player's own chords still fit.
            made = self._entry(ask.version).get("made")
            if made:
                ask.wish = {k: made[k] for k in ask.wish}
            ask.source = ask.source or (self.library.about(ask.version) or {}).get("source", "")
        ask.work = "make"
        return self._blocked(ask)

    def _drop_broken_charts(self, version):
        """A chart file is named after its content. One with other content would never be written again."""
        for name in filter(None, self._entry(version)["charts"].values()):
            path = self.library.root / "charts" / name
            with suppress(OSError):
                if lib.file_hash(path)[:12] != name[:12]:
                    path.unlink()

    def _blocked(self, ask):
        """What a new recording needs. Download tools that are missing, old or damaged come by themselves."""
        self._look_at_studio()
        state = self._studio_state()
        if ask.version and (state == "none" or ask.source[:3] != "yt:"):
            return "gone" if self.library.state(ask.version) == "missing" else "changed"
        if state == "none":
            return "none"
        if not ask.source and not self.library.setting("online"):
            return "online"
        if state in ("off", "broken"):
            self._install(GETTING)
            state = "installing"
        if state == "installing":
            ask.phase = "tools"
        return ""

    def _load(self, ask, resume=False):
        """A new request, which replaces Next. A saved song is on its way to Live when this returns."""
        code = self._resolve(ask)
        if ask.work == "make" and self.library.read_only:
            code = "failed"
        page = self._page(ask.version) if ask.rev and ask.work == "" else None
        with self.rig.lock:
            self._request(ask, code, resume)
            reply = self._song(id=ask.id)
        if page:
            reply["chart"] = page
            self._used(ask.version)
            if ask.item and all(i["version"] != ask.version for i in self.library.items(ask.setlist) if i["id"] == ask.item):
                self._errand(lambda: self._keep_row(ask, ask.version))
        return reply

    def _keep_row(self, ask, version):
        """The setlist row that the player started from now means exactly this mix."""
        with suppress(ValueError):  # The row may be gone by now.
            self.library.set_row(ask.setlist, ask.item, self.library.about(version)["recording"], version)
            self._tell("library", "now")

    def _request(self, ask, code="", resume=False):
        """rig.lock is held. The moment of the tap counts: LiveSongs decides now whether the song may load by itself."""
        with self.lock:
            if self.closed:
                raise ValueError("Third Hand is closing.")
            self._count += 1
            ask.id = "q_%d" % self._count
            if not resume:
                ask.mark = None if self._playing else self._starts
            job, working = self.job, ask.work in ("make", "check") and not code
            if job and working and ask.key in job.keys and not job.stop.is_set():
                ask.phase, ask.percent = job.phase or ask.phase, job.percent  # It is being made already.
            elif job and (working and job.kind != "install" or job.kind == "ask"):
                job.stop.set()
            before, self.ask = self.ask, ask
        try:
            self.live.perform("chooseSong", {"request": ask.id, "id": None if ask.work else ask.version or None,
                                             "title": ask.title, "go": ask.go})
        except ValueError:
            with self.lock:
                self.ask = before
            raise
        if resume and ask.mark != self._starts:
            self.live.expire()  # Live was used since the tap, so the player says when.
        if code:
            self._fail(ask, code)
        self._tell(*["now", "library"][:1 + (working and bool(ask.item))])
        if working:
            self._wake()

    def _used(self, version):
        """Note the time of use. The songs thread may be saving a song at this moment, and a tap never waits for that."""
        if self.library.files.acquire(blocking=False):
            try:
                self.library.used(version)
            finally:
                self.library.files.release()
        else:
            self._errand(lambda: self.library.used(version))

    def _fail(self, ask, code, amount=0, text=""):
        """rig.lock is held."""
        said, offer = WHY.get(code, WHY["failed"])
        said = said % amount if code == "space" else said
        if self.library.read_only:
            said, offer = self.library.trouble, ""
        if code in ("gone", "changed") and not (self._can() and ask.source[:3] == "yt:"):
            offer = ""
        with self.lock:
            ask.phase, ask.percent, ask.said, ask.offer = "failed", None, text or said, offer
        self.live.failed(ask.id, ask.said)

    # The buttons of Next

    def _mine(self, body):
        """The request that the player saw."""
        with self.lock:
            ask = self.ask
            if not ask or body.get("id") != ask.id:
                raise ValueError(REPLACED)
            return ask

    def _do_cancel(self, body):
        with self.rig.lock:
            song = self.live.state()["next"]
            if song and song["request"] == body.get("id") and song["state"] != "loading":
                with self.lock:
                    job, ask = self.job, self.ask
                    if job and ask and job.kind == "ask" and ask.key in job.keys:
                        job.stop.set()
                    self.ask = None
                self.live.perform("cancelSong", {"request": song["request"]})
                self._tell("now", "library")
            return self._song()

    def _do_retry(self, body):
        return self._load(self._mine(body).again())

    def _do_full_mix(self, body):
        ask = self._mine(body)
        return self._load(ask.again(version="", wish=dict(ask.wish, mute=[])))

    def _do_activate(self, body):
        with self.rig.lock:
            song = self.live.state()["next"]
            if not song or song["request"] != body.get("id"):
                raise ValueError(REPLACED)
            if self._taking():
                raise ValueError(TAKE)
            self.live.perform("loadSong", {"request": body["id"], "agree": body.get("agree") or ""})
            return self._song()

    # The active song

    def _do_jump(self, body):
        beat = body.get("beat")
        with self.rig.lock:
            version = self._current(self.live.state())
            if not version or version != body.get("rendition"):
                raise ValueError("This song is no longer playing.")
            if not self.rig.connected:
                raise ValueError("Live isn't connected.")
            if self._taking():
                raise ValueError("Finish recording before jumping.")
            end = self._end(version)
            if type(beat) not in (int, float) or not 0 <= beat <= end:
                raise ValueError("Choose a bar of this song.")
            self.rig.performance._locate(float(beat))
            return self._song()

    def _do_follow(self, body):
        return self._ask_live("followTempo", on=body.get("on"))

    def _do_close(self, body):
        return self._ask_live("closeSong")

    def _do_stop_stage(self, body):
        return self._ask_live("stopPrepare")

    def _do_check(self, body):
        with self.rig.lock:
            self.live.sync()
            return self._song()

    def _ask_live(self, kind, **body):
        with self.rig.lock:
            self.live.perform(kind, body)
            return self._song()

    # Another sound, and the player's own chords

    def _do_change(self, body):
        version, changes = body.get("rendition"), body.get("want") or {}
        entry, about = self._entry(version), self.library.about(version)
        if not entry or not isinstance(changes, dict):
            raise ValueError("Choose the song again.")
        made = entry["made"]
        wish = json.loads(entry["wants"][-1]) if entry["wants"] else dict({k: made[k] for k in lib.want({})}, bpm=None)
        move = changes.get("move", body.get("move"))
        changes = {k: v for k, v in changes.items() if k in wish}
        if "factor" in changes and "bpm" not in changes:
            changes["bpm"] = None
        if move is not None:
            chart = self._raw(version)
            if type(move) is not int or not -8 <= move <= 8 or chart is None:
                raise ValueError("Move the first beat by up to 8 beats.")
            changes["downbeat"] = round(lib.to_seconds(chart, chart["start"] + move), 3)
            if changes["downbeat"] < 0:
                raise ValueError("The recording starts later than that.")
        wish = lib.want(dict(wish, **changes))
        ask = Ask(about["title"], wish, artist=about["artist"], source=about["source"], seconds=about["seconds"],
                  version=self._saved(about["source"], wish))
        setlist = self.library.current()
        rows = [i["id"] for i in self.library.items(setlist) if i["version"] == version]
        if rows:
            ask.item, ask.setlist = self._played if self._played in rows else rows[0], setlist
        return self._load(ask)

    def _raw(self, version):
        """The analysis itself, at the pitch of the recording. Reads the disk."""
        bundle = self.library.bundle(version)
        if not bundle:
            return None
        name = bundle["song"]["charts"][-1]["file"]
        with suppress(OSError, ValueError):
            return lib.check_chart(lib.read_json(bundle["sources"][name], lib.MAX_CHART))
        return None

    def _correct(self, body, change):
        """A correction by hand. It shows at once, also when a better chart was waiting for its moment."""
        version, rev = body.get("rendition"), body.get("rev")
        if not isinstance(version, str) or self.library.version(version) is None:
            raise ValueError(CHANGED)
        with self.lock:
            hold = self._hold
            if hold and hold["version"] == version and rev == hold["rev"]:
                rev = hold["new"]
        change(version, rev)
        with self.lock:
            if self._hold and self._hold["version"] == version:
                self._hold = None
        self._tell("now", "library")
        page = self._page(version)
        return self._song(rev=page and page["rev"], chart=page)

    def _do_edit(self, body):
        return self._correct(body, lambda version, rev: self.library.edit(
            version, str(rev), body.get("beat"), body.get("root"), body.get("bass"), str(body.get("quality"))))

    def _do_undo(self, body):
        if type(body.get("beat")) not in (int, float):
            raise ValueError("Choose a chord.")
        return self._correct(body, lambda version, rev: self.library.undo(version, str(rev), body["beat"]))

    def _do_settle(self, body):
        return self._correct(body, lambda version, rev: self.library.settle(version, body.get("edit"), body.get("keep") is True))

    def _do_key(self, body):
        return self._correct(body, lambda version, rev: self.library.set_key(
            version, str(rev), body.get("tonic"), body.get("mode")))

    def _do_refine(self, body):
        version = body.get("rendition")
        if self.library.version(version) is None:
            raise ValueError("Choose the song again.")
        self._look_at_studio()
        if self._studio_state() != "ready" or not self.studio.stems():
            raise ValueError("The download tools aren't ready yet.")
        with self.lock:
            if not self._entry(version)["charts"]["pro"] and version not in self._refines:
                self._refines.append(version)
            self._no_pro.discard(version)
        self._wake()
        return self._song()

    # Setlists

    def _home(self, **more):
        self._tell("library", "now")
        return dict(more, home=self.home())

    def _clear(self):
        """A tap on a set button takes the last result away."""
        self.carrier.clear()

    def _do_set(self, body):
        op, store = body.get("op"), self.library
        before = store.current()
        setlist = body.get("set") or before
        self._clear()
        if op == "advance":
            store.setting("advance", body.get("on") is True)
        else:
            store.list_do(op, setlist, body)
        with self.lock:
            if store.current() != before:
                self._looked = None  # Nobody has looked at the files of this setlist yet.
        self._still_wanted()
        self._go()  # Undo may have brought back a song that was on its way.
        return self._home()

    def _still_wanted(self):
        """The one in work stops when its row is gone or nobody wants it any more."""
        wanted = {row["id"] for _, row in self.library.wanted()}
        with self.lock:
            if self.run and self.run.item and self.run.item not in wanted and self.job and self.job.kind == "row":
                self.job.stop.set()

    def _do_prepare(self, body):
        """Download every song of the list that isn't there yet."""
        rows = self.library.items(body.get("set") or self.library.current())
        behind = {r["id"] for r in rows if not r["version"] or self.library.fresh(r["version"]) in ("missing", "damaged")}
        self._clear()
        with self.lock:
            for item in behind:
                self._why.pop(item, None)
        self.library.set_rows(behind, get=int(time.time() * 1000))
        self._go()
        return self._home()

    def _do_stage(self, body):
        """All saved songs of the list as muted tracks in the open set, so that each one switches at once."""
        rows = self.library.items(body.get("set") or self.library.current())
        ids = [v for v in dict.fromkeys(r["version"] for r in rows if r["version"]) if self.library.fresh(v) == "offline"]
        if not ids:
            raise ValueError("No song of this list is ready yet.")
        with self.rig.lock:
            self.live.perform("prepareInLive", {"ids": ids[:100]})
        return self._home()

    def _do_take(self, body):
        self._clear()
        return self._carry(self.carrier.take(body.get("set") or self.library.current(), str(body.get("place") or ""),
                                             bool(body.get("charts"))))

    def _do_open(self, body):
        self._clear()
        with self.lock:
            self._looked = None
        return self._carry(self.carrier.open(str(body.get("found") or ""), str(body.get("item") or "")))

    def _carry(self, answer):
        return {"places": answer["places"]} if "places" in answer else self._home()

    def _do_stop_work(self, body):
        self.carrier.stop()
        self.library.set_rows({row["id"] for _, row in self.library.wanted()}, get=0)
        self._still_wanted()
        return self._home()

    def _arrived(self, version):
        """The copy thread has brought a song from a drive."""
        with self.rig.lock:
            with self.lock:
                ask = self.ask if self.ask and self.ask.work == "copy" and self.ask.version == version else None
                if ask:
                    ask.work, ask.phase = "", "prepared"
            if ask:
                self.live.ready(ask.id, version)

    def _carried(self):
        """The copy thread has news."""
        self._look_after_copy()
        self._tell("library", "now")

    def _look_after_copy(self):
        coming, work = self.carrier.coming(), self.carrier.work or {}
        with self.rig.lock:
            with self.lock:
                ask = self.ask if self.ask and self.ask.work == "copy" and self.ask.phase != "failed" else None
                if ask and ask.version in coming and work.get("title") == ask.title:
                    ask.percent = work.get("percent")
            if ask and ask.version not in coming:
                self._fail(ask, "gone")

    # --- This PC ---

    def pc(self):
        self._open()
        self._look_at_studio()
        with self.library.lock:
            versions = sorted(self.library.data["versions"], key=lambda v: -self.library.data["versions"][v]["used"])
        rows = [dict(row, rendition=row["id"]) for row in self._rows(versions)]
        left, base = free(self.library.output), self.studio.base
        with self.rig.lock, self.lock:
            job, work = self.job, None
            if self._setup:
                work = {"what": self._setup, "percent": job.percent if job and job.kind == "install" else None}
            elif job and job.kind in ("model", "chore"):
                work = {"what": self._studio()["busy"] or job.what, "percent": job.percent}
            out = {"studio": self._studio(), "message": self._message, "work": work, "forced": self._cap["forced"],
                   "songs": rows, "reveal": self._reveal}
        out["space"] = {
            "songs": sum(self._entry(v).get("wav", {}).get("size", 0) for v in versions
                         if self.library.state(v) != "missing") // MB,
            "cache": lib.folder_size(self.cache) // MB, "studio": lib.folder_size(base) // MB, "free": (left or 0) // MB}
        return out

    def pc_do(self, body):
        kind = body.get("do") if isinstance(body, dict) else None
        if kind not in PC_TAPS:
            raise ValueError("Unknown action.")
        self._open()
        with self.lock:
            self._message = self._reveal = ""
        getattr(self, "_pc_" + kind)(body)
        self._tell("now", "library")
        return {"ok": True}

    def _pc_repair(self, body):
        self._install("Repairing the download tools")

    def _install(self, what):
        if self.studio.state() == "none":
            raise ValueError(WHY["none"][0])
        with self.lock:
            if self._setup:
                return
            self._setup = what
            if self.job:
                self.job.stop.set()  # The process has to end. Its song starts again afterwards.
        self._wake()

    def _pc_online(self, body):
        """What failed only because of this goes on. A song loads by itself only if Live wasn't used since."""
        self.library.setting("online", body.get("on") is True)
        if body.get("on") is not True:
            return
        with self.lock:
            ask = self.ask if self.ask and self.ask.phase == "failed" and self.ask.offer == "online" else None
            rows = {item for item, (_, offer) in self._why.items() if offer == "online"}
            for item in rows:
                del self._why[item]
        if ask:
            self._load(ask.again(), resume=True)
        self.library.set_rows(rows, get=int(time.time() * 1000))
        self._go()

    def _pc_stop(self, body):
        if self._setup:
            self._do_stop_work(body)  # A song that is still wanted would get the tools again.
        with self.lock:
            self._setup, self._chores = "", []
            if self.job and self.job.kind in ("install", "model", "chore"):
                self.job.stop.set()

    def _pc_recheck_gpu(self, body):
        with self.rig.lock:
            if self._playing or self._taking():
                raise ValueError("Stop Live first.")
        if self._studio_state() != "ready":
            raise ValueError("The download tools aren't ready yet.")
        self._chore("gpu")

    def _pc_free_space(self, body):
        self._chore("space")

    def _chore(self, name):
        with self.lock:
            if name not in self._chores:
                self._chores.append(name)
        self._wake()

    def _pc_reveal(self, body):
        version = self.library.version(body.get("rendition"))
        if not version:
            raise ValueError(WHY["gone"][0])
        path = self.library.output / version["file"]
        if os.name == "nt":
            subprocess.Popen('explorer.exe /select,"%s"' % path, creationflags=FLAGS)
        else:
            self._reveal = str(path)

    def _pc_remove(self, body):
        version = body.get("rendition")
        with self.rig.lock:
            live = self.live.state()
            with self.lock:
                kept = {*live["inLive"], self._current(live), live["next"] and live["next"]["id"],
                        self.ask and self.ask.version}
        if version in kept:
            raise ValueError("This song is in the open Live Set.")
        self.library.remove(version, body.get("wav") is True)

    # --- What comes from Live. rig.lock is held ---

    def receive(self, address, args):
        """Every packet from Live. True if it was only for songs."""
        now = self.clock()
        self._heard = now
        if address == "/live/song/get/is_playing" and args:
            self._set_playing(bool(args[-1]))
        elif address == "/stagerig/position" and len(args) >= 3:
            self._set_playing(bool(args[2]))
            self._move(float(args[0]), float(args[1]), now)
        elif address == "/live/song/get/current_song_time" and args and (not self._pos or now - self._pos[2] > 0.5):
            self._move(float(args[-1]), float(getattr(self.rig, "tempo", 120.0) or 120.0), now)
        ours = self.live.receive(address, args)
        if ours and self._born is not None and not self.library.opened and isinstance(args[-1], str) \
                and '"active":{' in args[-1].replace(" ", ""):
            self._born = None
            self._errand(self._begin)  # Live has a Third Hand song, so its chart is wanted.
        self._watch()
        return ours

    def _set_playing(self, playing):
        if playing != self._playing:
            self._playing = playing
            self._pos = self._past = None
            if playing:
                self._starts += 1

    def _taking(self):
        performance = self.rig.performance
        return bool(performance.recording or performance.take in ("countIn", "recording"))

    def _end(self, version):
        """The last beat of the song. The length of the recording, which is never shorter, until the chart was read."""
        with self.lock:
            end = self._ends.get(version)
        return end or (self.library.version(version) or {}).get("beats", 0)

    def _move(self, beat, tempo, now):
        """The position in Live. A song is over when playback runs past its end, or was sent there by a jump."""
        before, self._pos = self._pos, (beat, tempo, now)
        version = self._current(self.live.state()) if self._playing else None
        end = version and self._end(version)
        if not end or beat <= end:
            self._past = None
        elif self._past is None:
            walked = before and before[0] <= end and abs(before[0] + (now - before[2]) * tempo / 60 - beat) < 2
            self._past = (now, not walked)
        hold = self._hold
        if hold and hold["beat"] is not None and beat >= hold["beat"]:
            self._release()

    def _over(self):
        return self._playing and self._past is not None

    def _watch(self):
        """Tell the pages when Live starts, stops, or has played a song to its end."""
        if self._hold and (not self._playing or self._current(self.live.state()) != self._hold["version"]):
            self._release()
        seen = (self._playing, self._over(), self._taking(), self.rig.connected)
        if seen != self._seen:
            self._seen = seen
            self._tell()

    def _release(self):
        with self.lock:
            self._hold = None
        self._tell()

    def _live_changed(self):
        """LiveSongs has a new state. It calls this with rig.lock held."""
        live = self.live.state()
        song = live["next"]
        with self.lock:
            moved, self._in_live = live["inLive"] != self._in_live, live["inLive"]
            if self.ask and self.ask.id and (not song or song["request"] != self.ask.id) and not self.ask.work:
                if not song:
                    self._played = self.ask.item
                self.ask = None  # It is on in Live now.
            said = song["message"] if song else ""
            if said and said != self._said:
                self._said_no += 1  # The page shows the same sentence again when it was said again.
            self._said = said
        self._tell(*["now", "library"][:1 + moved])

    def poll(self):
        """Once a second, rig.lock held."""
        now = self.clock()
        self.live.poll()
        if self.rig.connected:
            self._lost = None
        elif self._lost is None:
            self._lost = now
        self._set_playing(bool(self.rig.is_playing))
        self._watch()
        self._advance(now)
        self._set_pace(now)
        worker = self.studio.worker
        with self.lock:
            due = self._waits(now)
            if self.job is None and worker.alive() and now - worker.quiet_since > (60 if self._playing else 900):
                self._errands.append(worker.kill)  # Nobody needs it for now.
                due = True
            copying = self.ask and self.ask.work == "copy"
        if self._born is not None and now - self._born > 20:
            self._born = None
            self._errand(self._begin)
        elif copying:
            self._errand(self._look_after_copy)
        elif due:
            self._wake()

    def _waits(self, now):
        """Whether something can go on that had to wait. A few comparisons when songs aren't used."""
        if self.thread and self.thread.is_alive():
            return False
        if self._later and self._pace == "full":
            self._later = False
            return True
        return bool(self.ask and self.ask.work or self.run or self._refines or self._chores
                    or self._setup) and self._pick() is not None

    def _advance(self, now):
        """If the player wants it: when a song is over, Live stops and the next one of the setlist loads.

        Never while recording, after a jump, or when the player has chosen another song. Playing takes a tap, always.
        """
        if not self._over() or self._past[1] or now - self._past[0] < 1 or self._taking() or not self.rig.connected \
                or not self.library.setting("advance"):
            return
        live = self.live.state()
        row = None if live["next"] else self._following(live)
        if row and self.library.version(row["version"]):
            about = self.library.about(row["version"])
            self._request(Ask(row["title"], title=about["title"], artist=about["artist"], source=about["source"],
                              version=row["version"], item=row["id"], go="stop"))
            self._errand(lambda: self.library.used(row["version"]))

    def _set_pace(self, now):
        """How much of the PC the songs thread may use. Live comes first."""
        if self._playing or self._taking():
            self._stood = None
        elif self._stood is None:
            self._stood = now
        if (self.job or self._tight) and int(now) % 5 == 0:
            self._tight = memory_tight(self._tight)
            if self._tight:
                self.studio.worker.unload()
        if self._taking() or self._tight or self._playing and self._heard is not None and now - self._heard > 3:
            pace = "hold"
        elif self._playing or self.live.busy():
            pace = "gentle"
        elif self.rig.connected:
            pace = "full" if now - self._stood >= 5 else "gentle"
        else:  # A lost connection does not mean that Live has stopped.
            pace = "full" if self._heard is None or now - self._lost >= 60 else "gentle"
        if pace != self._pace:
            self._pace = pace
            self.studio.worker.pace(pace)

    def sync(self):
        self.live.sync()

    def reset(self):
        """The connection to Live is lost."""
        self._starts += 1
        self._playing, self._pos, self._past = False, None, None
        self.live.reset()
        self._watch()

    def forget(self):
        """A phone was unpaired: nothing that was tapped before loads by itself any more."""
        with self.rig.lock:
            self._starts += 1
            self.live.expire()

    def close(self):
        """Third Hand ends. Nothing half-finished stays behind. A second call does no harm."""
        with self.lock:
            self.closed = True
            if self.job:
                self.job.stop.set()
            if self._idea:
                self._idea.done.set()
            self.work.notify_all()
            thread = self.thread
        self.carrier.close()
        self.studio.close()
        if thread and thread is not threading.current_thread():
            thread.join(5)
        self.library.close()

    # --- The songs thread ---

    def _wake(self):
        with self.lock:
            if self.closed:
                return
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._work, name="songs", daemon=True)
                self.thread.start()
            self.work.notify_all()

    def _errand(self, step):
        """A small step on the disk that nobody waits for."""
        with self.lock:
            if step not in self._errands:
                self._errands.append(step)
        self._wake()

    def _work(self):
        while True:
            self._know()
            with self.lock:
                job = self.job = None if self.closed else self._pick()
                if job is None:
                    if not self.closed and self.work.wait(IDLE):
                        continue
                    if self.closed or self._pick() is None:
                        self._later = self._background() is not None
                        self.thread = None
                        return
                    continue
            try:
                self._do_job(job)
            finally:
                with self.lock:
                    self.job = None

    def _know(self):
        """What the pages and _pick need to know about the add-on, read once per job."""
        if self.studio.state() == "ready":
            self._cap, self._model = device(self.studio.tools), self.studio.has_model()

    def _pick(self):
        """The most important work that may run now. songs.lock is held."""
        if self._errands:
            return Job("errand", step=self._errands[0])
        if self._setup:
            return Job("install")
        ready, ask, run = self._studio_state() == "ready", self.ask, self.run
        if ask and ask.phase != "failed" and self._may(ask.wait):
            if ask.work == "check" or ask.work == "make" and ready:
                return Job("ask", ask)
        if self._chores:
            return Job("chore", name=self._chores[0], what={"gpu": "Testing the graphics card", "space": "Freeing space"}[
                self._chores[0]])
        if self._idea and not self._idea.stop.is_set() and self._pace != "hold":
            return self._idea
        if run and self._may(run.wait) and self.clock() >= run.again:
            # What can't be saved isn't made either. It would never end.
            wanted = [] if self.library.read_only else self.library.wanted()
            return Job("row", Ask(item=wanted[0][1]["id"], setlist=wanted[0][0])) if wanted else Job("end")
        if self._refines and ready and self._pace == "full":
            return Job("refine", version=self._refines[0], asked=True)
        return self._background() if self._pace == "full" else None

    def _may(self, wait):
        return self._pace == "full" if wait == "full" else self._pace != "hold"

    def _background(self):
        """What makes later songs faster or better. Only while Live stands still."""
        if self._studio_state() == "ready" and self.studio.stems():
            if not self._model and self._made:
                return Job("model", what="")
            if self._model and not self._short and (self._cap["provider"] == "dml" or not self._cap["tested"]):
                version = self._pro_wanted()
                if version:
                    return Job("refine", version=version, asked=False)
        return Job("old", folder=self._old[0]) if self._old else None

    def _pro_wanted(self):
        """The first song with a quick chart: the one that is on, the next one, then the setlist."""
        first = [self._played_version(), self.ask and self.ask.version]
        for version in first + [i["version"] for i in self.library.items(self.library.current())]:
            entry = self._entry(version) if version and version not in self._no_pro else None
            if entry and not entry["charts"]["pro"] and self.library.state(version) == "offline" \
                    and self._source_of(entry["recording"])[:3] == "yt:":
                return version
        return None

    def _played_version(self):
        """Without rig.lock, so this can be one song late."""
        song = self.live._active or self.live._manual
        return song and song["id"]

    def _do_job(self, job):
        """Nothing may end this thread, not even a full disk at the moment when a failure is written down."""
        try:
            self._try_job(job)
        except Exception as error:
            self.log(error, action=job.kind)
            self._tell("now", "library")

    def _try_job(self, job):
        try:
            getattr(self, "_job_" + job.kind)(job)
        except (Stopped, lib.Halt):
            pass
        except Held:
            self._put_back(job)
        except Trouble as trouble:
            self._failed(job, trouble.code, trouble.amount)
        except lib.Bad as error:
            self.log(error, action=job.kind)
            self._failed(job, "failed")
        except ValueError as error:
            self._failed(job, "failed", text=str(error))
        except Exception as error:  # The request says that it failed.
            self.log(error, action=job.kind)
            self._failed(job, "failed")

    def _serves(self, job):
        """The player's request that waits for this job, if there still is one. songs.lock is held."""
        ask = self.ask
        return ask if ask and ask.work and ask.phase != "failed" and ask.key in job.keys and not job.stop.is_set() else None

    def _progress(self, job, phase, percent=None):
        """From the process, many times a second. The phones hear of a new phase at once, of percent 4 times a second."""
        with self.lock:
            now, fresh = self.clock(), phase != job.phase
            if fresh:
                if job.phase_start is not None:
                    job.elapsed[job.phase] = job.elapsed.get(job.phase, 0) + now - job.phase_start
                job.phase_start = now
            job.phase, job.percent = phase, percent
            ask = self._serves(job)
            if ask:
                ask.phase, ask.percent = phase, percent
                ask.offer = "full_mix" if ask.wish["mute"] and phase in ("separating", "paused") else ""
            run = self.run
            if run and job.kind == "row":
                run.phase, (begin, end) = phase, BAR.get(phase, (0, 0))
                self._bar(run, run.floor + (begin + (end - begin) * (percent or 0) / 100) * (100 - run.floor) / 100)
            elif run and job.kind == "install":
                if not run.item:
                    run.item, run.title = next(((row["id"], row["title"]) for _, row in self.library.wanted()), ("", ""))
                run.phase, run.floor = "tools", 50
                self._bar(run, (percent or 0) / 2)
            if not fresh and now - job.told < 0.25:
                return
            job.told = now
        self._tell("now")

    @staticmethod
    def _bar(run, percent):
        """The bar of a song never goes back."""
        run.percent = max(run.percent, round(percent))

    def _put_back(self, job):
        """Live needed the PC. The job starts again when it may, and what it had finished is still in the cache."""
        wait = "full" if self.studio.worker.phase == "separating" else ""
        with self.lock:
            if job.kind == "row" and self.run:
                self.run.wait, self.run.phase = wait, "paused"
            ask = self._serves(job)
            if ask:
                ask.wait, ask.phase = wait, "paused"
        self._tell()

    def _failed(self, job, code, amount=0, text=""):
        if job.stop.is_set():
            return
        if code == "memory":
            self._short, self._message = True, STUDIO_WHY[code]  # Nothing else tells of a Pro chart that failed.
        if job.kind == "install":
            said = STUDIO_WHY.get(code, STUDIO_WHY["start"])
            self._message = said % amount if code == "space" else said
        elif job.kind in ("chore", "model") and code in STUDIO_WHY:
            self._message = STUDIO_WHY[code] % amount if code == "space" else STUDIO_WHY[code]
        if code == "old":  # The tools are from another version of Third Hand. The next try gets new ones.
            self.studio.outdated = True
        if job.kind == "row":
            return self._row_failed(job, code, amount, text)
        if job.kind == "install" and self.run:
            self.run.trouble = (code, amount)
        if job.kind == "model":
            self._made = 0  # Not again until the next new song.
        with self.rig.lock:
            with self.lock:
                if job.kind == "refine":
                    self._no_pro.add(job.version)
                    self._refines = [v for v in self._refines if v != job.version]
                ask = self._serves(job)
            if ask:
                self._fail(ask, code, amount, text)
        self._tell("now", "library")

    def _row_failed(self, job, code, amount, text):
        """The row says why, and the other songs go on. Without internet they wait until it is back."""
        said, offer = WHY.get(code, WHY["failed"])
        said = text or (said % amount if code == "space" else said)
        another = code == "refused" and self._another(job.ask)
        wanted = {row["id"] for _, row in self.library.wanted()}
        with self.rig.lock, self.lock:
            run, now, ask = self.run, self.clock(), self._serves(job)
            if ask:
                self._fail(ask, code, amount, text)
            run.crashes = run.crashes + 1 if code == "twice" else 0
            if another:
                rows = set()
            elif code == "old" and not run.renewed:
                run.renewed = True
                rows = set()
            elif code == "offline":
                run.offline = run.offline or now
                run.phase, run.text = "waiting", "No internet on the PC. This goes on when it is back."
                run.again = now + (30 if now - run.offline < 600 else 300)
                rows = set()
            else:
                # The next one would fail too.
                rows = wanted if code in ("space", "none", "online", "tools", "start") or run.crashes >= 3 else {job.ask.item}
                self._why.update(dict.fromkeys(rows, (said, offer)))
                run.item = ""
        if rows:
            self.library.set_rows(rows, get=0)
        self._tell("now", "library")

    def _another(self, ask):
        """The site refuses the recording that Third Hand picked. Then the next one that was found takes its place, or the
        title is searched if that never happened. What the player picked stays, and the row says what is wrong."""
        if ask.explicit or ask.version or "://" in ask.text:
            return False
        with self.lock:
            self._refused.add(ask.source)
            found = self._others.get(ask.item)
            left = [c for c in found or () if c["source"] not in self._refused]
        if found and not left:
            return False
        fields = {"source": ""}
        if left:
            title, artist = lib.tidy(left[0]["title"], left[0]["artist"])
            fields = {"source": left[0]["source"], "title": title, "artist": artist}
        self.library.set_rows({ask.item}, **fields)
        return True

    # The jobs

    def _job_errand(self, job):
        with self.lock:
            self._errands.popleft()
        job.step()

    def _job_install(self, job):
        try:
            self.studio.install(job.stop, lambda percent: self._progress(job, "tools", percent))
            self._no_pro.clear()
        finally:
            with self.lock:
                self._setup = ""
                ask, ready = self.ask, self.studio.state() == "ready"
            self._know()
            if ask and ask.work == "make" and ask.phase == "tools" and not ready:
                with self.rig.lock:
                    self._fail(ask, "tools")
            self._tell("now", "library")

    def _job_chore(self, job):
        try:
            if job.name == "gpu":
                self.studio.worker.kill()
                self._cap = probe(self.studio.tools, again=True)
                self._message = "The graphics card works" if self._cap["provider"] == "dml" else self._cap["reason"]
            else:
                pinned, kept = self._cache_in_use()
                freed = lib.tidy_cache(self.cache, self.studio.base / "scratch", self.library.output, pinned, kept)
                self._message = "%d MB are free again" % (freed // MB)
        finally:
            with self.lock:
                self._chores = [c for c in self._chores if c != job.name]
            self._tell("now", "library")

    def _job_ask(self, job):
        if job.ask.work == "check":
            self._progress(job, "checking")
            if not self.library.verify(job.ask.version, go=lambda: not job.stop.is_set()):
                raise Trouble("changed")
            self._done(job, job.ask.version)
        else:
            self._make(job)

    def _job_row(self, job):
        """One song of the list, from its words to its track in Live."""
        run, item = self.run, job.ask.item
        ask = self._read_row(item, setlist=job.ask.setlist)
        ask.explicit = bool(ask.source) and self._picked.get(item) == ask.source
        with self.lock:
            fresh = run.item != item
            if fresh:
                run.item, run.percent, run.floor = item, 0, 0
            run.title, run.text, run.wait = ask.title, "", ""
            run.phase = "finding" if fresh or run.phase in ("waiting", "paused") else run.phase
            trouble, run.trouble = run.trouble, None
            job.ask = ask
            job.keys.add(ask.key)
        self._tell("library", "now")
        code = "" if trouble else self._resolve(ask)
        with self.lock:
            job.keys.add(ask.key)
        if trouble or code:
            raise Trouble(*trouble or (code,))
        if ask.phase == "tools":
            return  # They come first, then this row has its turn again.
        if ask.work == "":
            self._done(job, ask.version)
        elif ask.work == "check":
            self._job_ask(job)
        elif ask.work == "make":
            self._make(job)
        else:
            self.library.set_rows({item}, get=0)  # It comes from a drive.
        with self.lock:
            run.item, run.offline, run.crashes = "", None, 0

    def _job_end(self, job):
        """Nothing is wanted any more."""
        with self.lock:
            self.run = None
        self._tell("library", "now")

    def _job_idea(self, job):
        try:
            found = lib.rank(job.text, self.studio.worker.ask("search", stop=job.stop, text=job.text, quick=True))
            titles = {}
            for choice in found:
                title, artist = lib.tidy(choice["title"], choice["artist"])
                titles.setdefault((title + " " + artist).strip(), choice)
            with self.lock:
                self._ideas[lib.fold(job.text)] = (self.clock(), list(titles), titles)
                while len(self._ideas) > 50:
                    self._ideas.popitem(last=False)
            job.found = list(titles)
        except (Gone, Trouble):
            pass  # A suggestion is no promise.
        finally:
            with self.lock:
                if self._idea is job:
                    self._idea = None
            job.done.set()

    def _job_old(self, job):
        """One folder of the old cache. Nothing in it is deleted."""
        with low_priority():
            job.stop.wait(0.2)
            with suppress(ValueError, OSError):
                self.library.bring_old(job.folder)
        self._old = [f for f in self._old if f != job.folder]
        self._tell("library")

    def _job_model(self, job):
        self.studio.model(job.stop, lambda percent: self._progress(job, "tools", percent))

    # A new recording

    def _make(self, job):
        ask = job.ask
        self._progress(job, "finding")
        if not ask.source:
            self._search(job)
        version = ask.version or self._saved(ask.source, ask.wish)
        if version and self.library.fresh(version) == "offline":
            return self._done(job, version)  # Found under another name, or finished just before.
        frames = int((ask.seconds or 0) * lib.RATE) or None
        self._room("separate" if ask.wish["mute"] else "song", frames, job.kind == "ask")
        if ask.wish["mute"]:
            self._separator(job)
        record = self.library.recording_of(ask.source)
        known = {"frames": record["frames"], "print": record["print"]} if record and record["print"] else None
        folder = self.cache / (record["id"] if record else lib.mark("s_", ask.source))
        folder.mkdir(parents=True, exist_ok=True)
        part = self.library.temp()
        try:
            answer = self._call(job, "prepare", source=ask.source, want=ask.wish, known=known, folder=str(folder), out=str(part))
            self._progress(job, "saving")
            answer["recording"]["source"] = ask.source
            version = self.library.add(answer, part, ask.wish, ask.text if ask.typed and "://" not in ask.text else "",
                                       name=ask.name or (None if "://" in ask.text else (ask.title, ask.artist)))
        except (KeyError, TypeError):
            raise Trouble("failed") from None
        finally:
            with suppress(OSError):
                part.unlink()
        recording = self.library.about(version)["recording"]
        if folder.name != recording and not (self.cache / recording).exists():
            with suppress(OSError):  # Windows may refuse while a file is open. Then it is made again one day.
                folder.rename(self.cache / recording)
        if ask.wish["lock"] and not self._entry(version)["made"]["lock"]:
            for one in (ask, self.ask):
                if one and one.key in job.keys:
                    one.note = "This song has no steady tempo. The chart follows the recording."
        self._last_timing = (version, {k: round(v, 1) for k, v in job.elapsed.items()})
        self._made += 1
        self._done(job, version)
        if self.studio.unsettled:
            self.studio.settle()

    def _search(self, job):
        ask = job.ask
        entries = self._call(job, "search", text=ask.text)
        found = lib.rank(ask.text, entries) if isinstance(entries, list) else []
        found = [c for c in found if c["source"] not in self._refused] or found
        if not found:
            longer = [e for e in entries or () if isinstance(e, dict) and type(e.get("duration")) in (int, float)]
            raise Trouble("too_long" if longer and all(e["duration"] > 720 for e in longer) else "not_found")
        best = found[0]
        title, artist = lib.tidy(best["title"], best["artist"])
        with self.lock:
            asks = [ask] + [a for a in [self._serves(job)] if a and a is not ask]
        for one in asks:
            self._offer(one, found)
            with self.lock:
                one.source, one.seconds = best["source"], best["seconds"]
                if not one.name:
                    one.title, one.artist = title, artist
                job.keys.add(one.key)
        if job.kind == "row" and ask.item:
            self.library.set_rows({ask.item}, source=ask.source, title=ask.title, artist=ask.artist)
            with self.lock:
                self._others[ask.item] = found
                if self.run:
                    self.run.title = ask.title
        self._tell("now", "library")

    def _separator(self, job):
        """What a separation needs: the model, and once for each add-on the test of the graphics card."""
        if not self.studio.stems():
            raise Trouble("failed")
        if not self.studio.has_model():
            self._progress(job, "tools")
            self.studio.model(job.stop, lambda percent: self._progress(job, "tools", percent))
        if self._pace == "full" and not device(self.studio.tools)["tested"]:
            self._progress(job, "tools")
            probe(self.studio.tools)
        self._know()

    def _call(self, job, op, **fields):
        """One question to the process. A crash is tried once more, a crash in the graphics card goes to the processor."""
        worker = self.studio.worker

        def held(still):
            self._progress(job, "paused" if still else worker.phase, job.percent)

        while True:
            try:
                return worker.ask(op, stop=job.stop, held=held,
                                  progress=lambda phase, percent: self._progress(job, phase, percent), **fields)
            except Gone:
                on_card, reason = worker.phase == "separating" and worker.provider == "dml", "It stopped during a separation"
                if not on_card:
                    job.falls += 1
                    if job.falls > 1:
                        raise Trouble("twice") from None
            except Trouble as trouble:
                on_card, reason = trouble.code == "gpu" and worker.provider == "dml", "It reported an error"
                if not on_card:
                    raise
            if on_card:
                save_device(self.studio.tools, "cpu", "The graphics card can't separate instruments. " + reason)
                self._know()
                if job.kind == "refine" and not job.asked:
                    raise Stopped

    def _done(self, job, version):
        """The song is saved. It goes on to Live only if the player still waits for it."""
        about = self.library.about(version)
        with self.lock:
            asks = [job.ask] + [a for a in [self._serves(job)] if a and a is not job.ask]
        for ask in asks:
            if ask.item and ask.setlist:
                self._keep_row(ask, version)
            if "://" not in ask.text and (ask.explicit or ask.typed):
                self.library.learn(ask.text, about["recording"], version, ask.explicit, self._recordings(ask))
        page = self._page(version)
        with self.rig.lock:
            with self.lock:
                ask = self._serves(job)
                if ask:
                    ask.version, ask.work, ask.phase, ask.offer, ask.rev = version, "", "prepared", "", page and page["rev"]
            if ask:
                self.live.ready(ask.id, version)
            elif job.kind == "row":
                self._bring(job.ask.item, version)
        self._tell("now", "library")

    def _recordings(self, ask):
        """The choices of a request as the library stores them."""
        with self.lock:
            return [self._picks[c["id"]][1] for c in ask.choices if c["id"] in self._picks]

    def _cache_in_use(self):
        """(recordings of the open setlist, recordings that work or play now)."""
        with self.rig.lock:
            live = self.live.state()
            with self.lock:
                now = {*live["inLive"], self._current(live), live["next"] and live["next"]["id"],
                       self.ask and self.ask.version, getattr(self.job, "version", None)}
                source = self.job and self.job.ask and self.job.ask.source
        pinned = {i["recording"] for i in self.library.items(self.library.current())} - {""}
        kept = {self._entry(v).get("recording") for v in now if v} - {None}
        if source:
            kept |= {lib.mark("s_", source), (self.library.recording_of(source) or {}).get("id", "")}
        return pinned, kept

    def _room(self, kind, frames, asked):
        """Enough space before the work starts. What can be made again goes first, the open setlist last."""
        wanted, output = lib.space_needed(kind, frames), self.library.output
        pinned, kept = self._cache_in_use()
        scratch = self.studio.base / "none"  # The running process uses its scratch folder.

        def fits():
            left = free(self.cache)
            return left is None or left >= wanted

        if not fits() or lib.folder_size(self.cache) > CACHE_LIMIT:
            lib.tidy_cache(self.cache, scratch, output, protected=pinned | kept,
                           enough=lambda: fits() and lib.folder_size(self.cache) <= CACHE_LIMIT)
        if not fits() and asked:
            lib.tidy_cache(self.cache, scratch, output, pinned, kept, enough=fits)
        need(self.cache, wanted)
        need(output, lib.space_needed("output", frames))

    # Pro chords

    def _job_refine(self, job):
        version, entry = job.version, self._entry(job.version)
        chart = self._raw(version)
        about = self.library.about(version)
        if chart is None or chart["tier"] == "pro":
            raise Stopped if chart else Trouble("failed")
        self._room("separate", int(about["seconds"] * lib.RATE), job.asked)
        self._separator(job)
        if not job.asked and self._cap["provider"] != "dml":
            return  # On the processor it would take minutes, so the player decides.
        folder = self.cache / entry["recording"]
        folder.mkdir(parents=True, exist_ok=True)
        answer = self._call(job, "refine", source=about["source"], made=entry["made"], chart=chart, folder=str(folder))
        if not isinstance(answer, dict) or not self._improve(version, answer.get("chart")):
            raise Trouble("failed")
        with self.lock:
            self._refines = [v for v in self._refines if v != version]

    def _improve(self, version, chart):
        """A better chart. While the song plays, the pages change to it at a bar line, another key waits for a stop."""
        old = self._page(version)
        with self.rig.lock, self.lock:
            if self._playing and self._current(self.live.state()) == version and old:
                self._hold = {"version": version, "page": old, "rev": old["rev"], "new": old["rev"], "beat": None,
                              "key": (self.library.version(version) or {}).get("key", "")}
        better = self.library.better(version, chart)
        page = self._page(version) if better else None
        with self.rig.lock, self.lock:
            hold = self._hold if self._hold and self._hold["version"] == version else None
            if hold and page:
                hold["new"] = page["rev"]
                if (page["tonic"], page["mode"]) == (old["tonic"], old["mode"]):
                    hold["beat"] = self._switch_at(old)
            elif hold:
                self._hold = None
        self._tell("now", "library")
        return better

    def _switch_at(self, page):
        """The first bar line after the chord that is announced now, at least a bar away. None: at the next stop."""
        if not self._pos:
            return None
        beat, tempo, when = self._pos
        beat += (self.clock() - when) * tempo / 60
        ends = [c[1] for c in page["chords"] if c[1] > beat]
        after = max(ends[1] if len(ends) > 1 else page["end"], beat + page["bar"])
        if page["lock"]:
            bars = (page["start"] + n * page["bar"] for n in range(int((page["end"] - page["start"]) / page["bar"]) + 1))
        else:
            bars = (row[0] for row in page["map"])
        return next((bar for bar in bars if bar >= after), None)
