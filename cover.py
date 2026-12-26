"""The finished video of a take: Live's own sound, and which place in it belongs to which picture.

Live, this server and the camera phone each have a clock. The server's clock joins them. camera.py knows when each
picture was taken, and here we work out when each place in Live's sound file was played.
"""

from collections import Counter
from contextlib import suppress
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import traceback

from hardware import ENCODERS, thread_cap
from library import atomic_write_json  # Whole or not at all, so a full disk leaves the old note.
from studio import SCRIPTS, _close, _group, _replace
from studio_device import FLAGS, child_env

SOUNDS = (".wav", ".aif", ".aiff")  # What Live records to, by its settings.
SPAN = 5.0                          # Seconds of a take from which one reading counts.
JITTER = .004                       # Seconds that a good reading may be late.
FRAME = 1 / 30                      # A picture of the finished video. Sound and picture may be this far apart.
SILENT = 120                        # Seconds without a word from the process that makes a video.
FARTHEST = 500                      # Milliseconds that the player can move the sound.
SPARE = 2 * 1000 ** 3               # Bytes that stay free on the disk when the single sounds of a take are copied.
MISSING = .25                       # Seconds that another capture of a take may lack at one of its ends.
DAY = 86400
STYLES = "normal", "downbeats", "studied"  # How the picture moves, see scripts/cover_plan.py.
VOICES = "master", "raw"            # The sound that mastering.py makes, and Live's own as it was recorded.
CHOICE = "cover.json"               # Which of the two the player likes.
PREVIEWS = {"raw": ".preview.mp4", "master": ".master.preview.mp4"}
AWAY = "Deleted takes"              # As in camera.py.
# What each piece of work begins with, and what the player reads meanwhile.
STEP_OF = {"look": "audio", "levels": "levels", "film": "frame", "sound": "export"}
STEPS = {"audio": "Capturing the sound", "levels": "Setting the levels", "frame": "Framing", "export": "Writing the video"}
# Files of ours that work leaves behind if it is cut off. Each is called like its film, with 16 digits.
OWN = re.compile(r"([0-9a-f]{16})\.(?:preview\.mp4|master\.preview\.mp4|times|filter|mix|voice)")
PARTS = re.compile(r"([0-9a-f]{16})\.[0-9a-f]{6}\.stem\d+\.(?:wav|aiff?)")
BESIDE = re.compile(r"([0-9a-f]{16})\.(?:cover|levels|again-[0-9a-f]{6}\.(?:wav|aiff?))")
LEFT = re.compile(r"([0-9a-f]{16})\.(?:wav|aiff?)|\.([0-9a-f]{12})\.part")  # The sound of a film that never came, or half a note.
NEEDS = ("Finished videos with zooms need the download tools. They come by themselves. The Songs tab shows how far they are."
         if os.name == "nt" else
         "Only Third Hand for Windows makes finished videos with zooms.")
WHY = {
    "studio": "Video saved. The finished video comes when the download tools are ready.",
    "none": "Video saved. Only Third Hand for Windows makes the finished video.",
    "clock": "Video saved. It could not be lined up with the sound, so both files lie next to each other.",
    "silent": "Live recorded only silence.",
    "short": "The take is too short for a finished video.",
    "space": "The disk of the PC is full. Free some space, then tap Try again.",
    "failed": "The finished video did not work. The video and the sound of Live are safe.",
}
HELD = {
    "tools": WHY["studio" if os.name == "nt" else "none"],
    "recording": "The video goes on after this take",
    "playing": "The video goes on when Live stops",
    "line": "The video of an earlier take comes first",
}
KEPT = "The video keeps the sound it had. "  # And why nothing came of playing the take once more.
AGAIN = {"silent": WHY["silent"], "short": "The new one does not have this take.", "space": "The disk of the PC is full.",
         "failed": "The new one did not work."}


def places(report):
    """A function that turns a beat of the song into seconds in the sound file.

    Live lays markers over what it records: this beat of the clip is that second of the file.
    """
    start, marker = float(report["start"]), float(report["marker"])
    if not report["warped"]:
        tempo = float(report["tempo"])
        if not tempo > 0:
            raise ValueError("The tempo changed, and Live did not note where.")
        return lambda beat: marker + (beat - start) * 60 / tempo
    points = [(float(beat), float(second)) for beat, second in report["warps"]]
    if len(points) < 2 or report.get("cut") or not all(map(math.isfinite, sum(points, ()))) or any(
            b[0] <= a[0] or b[1] <= a[1] for a, b in zip(points, points[1:])):
        raise ValueError("Live did not say where the song is in its sound.")

    def second(beat):
        beat += marker - start
        a, b = next((pair for pair in zip(points, points[1:]) if beat <= pair[1][0]), points[-2:])
        return a[1] + (beat - a[0]) * (b[1] - a[1]) / (b[0] - a[0])
    return second


def fit_line(points):
    """The clock at second 0 of the file, clock seconds per second of sound, and how unsure that is.

    Each point is (second in the file, clock). Live tells a script its place late, never early. So the least late
    point of every few seconds counts, and a line through them takes out that a sound card has a clock of its own.
    """
    best = {}
    for second, clock in points:
        slot = int(second // SPAN)
        if slot not in best or clock - second < best[slot][1] - best[slot][0]:
            best[slot] = (second, clock)
    good = [(s, c - s) for s, c in best.values()]
    if not good:
        raise ValueError("Live did not say when it played.")
    offset, slope = min(a for _, a in good), 0.0
    for _ in range(3):  # Points that turn out to be late are left out, and the rest is looked at again.
        if len(good) < 4 or max(good)[0] - min(good)[0] < 20:
            break
        middle, mean = sum(s for s, _ in good) / len(good), sum(a for _, a in good) / len(good)
        slope = sum((s - middle) * (a - mean) for s, a in good) / sum((s - middle) ** 2 for s, _ in good)
        offset = mean - slope * middle
        left = [(s, a) for s, a in good if a - offset - slope * s <= JITTER]
        if len(left) == len(good):
            break
        good = left
    if abs(slope) > .0005:
        raise ValueError("The clocks of Live and the PC do not fit together.")
    return offset, 1 + slope, max(abs(a - offset - slope * s) for s, a in good)


def line_up(report, ahead=0.0):
    """What the video has to know about its sound. ahead is how far this server's clock is before that of Live."""
    second = places(report)
    offset, rate, unsure = fit_line([(second(float(beat)), float(clock)) for beat, clock in report["times"]])
    return {"began": offset + ahead, "rate": rate, "unsure": round(unsure, 4),
            "seconds": round(int(report["length"]) / float(report["rate"]), 3), "sample_rate": int(report["rate"]),
            **_played(report, second)}


def _played(report, second):
    """The notes of the take and the bar lines, in seconds of the sound file. The video moves with them."""
    notes, bars = [], []
    with suppress(OSError, ValueError, TypeError, KeyError, ZeroDivisionError):
        bar, start, end = (float(report[k]) for k in ("bar", "start", "end"))
        lines = report.get("lines") or [n * bar for n in range(math.ceil(start / bar), min(int(end / bar) + 1, 100000))]
        bars = [round(second(beat), 3) for beat in lines if start <= beat <= end]
        path = Path(str(report["notes"]))
        if path.name.startswith("stagerig-notes-") and path.stat().st_size < 4_000_000:
            for beat, pitch, velocity, length in json.loads(path.read_text("ascii")):
                at = second(float(beat))
                notes.append([round(at, 3), int(pitch), int(velocity), round(second(beat + length) - at, 3)])
    return {"notes": notes, "bars": bars}


def copy_parts(report, folder, key):
    """Copy the single sounds of a take. All of them or none, because a mix that lacks one is worse than none."""
    folder, mark, parts = Path(folder), secrets.token_hex(3), []
    try:
        if sum(os.path.getsize(str(one["file"])) for one in report["stems"]) > shutil.disk_usage(folder).free - SPARE:
            raise OSError("There is no room for them.")
        whole = places(report)
        for n, one in enumerate(report["stems"]):
            beat, gain = float(one["start"]), float(one.get("gain", 1))
            if one["kind"] not in ("backing", "played", "return") or not 0 <= gain < 100:  # 0: its fader is all the way down.
                raise ValueError("This is no part of a take.")
            # Where its file begins in the whole mix. mastering.py finds the exact place.
            at = whole(beat) - places(dict(report, **one))(beat)
            parts.append({"kind": one["kind"], "file": copy_sound(one, folder / f"{key}.{mark}.stem{n}.sound").name,
                          "at": round(at, 6), "gain": gain})
    except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError):
        for one in parts:
            with suppress(OSError):
                (folder / one["file"]).unlink()
        raise
    return parts


def move(source, target):
    """Give a file another name. A virus scanner that reads it at that moment only costs a little time."""
    _replace(source, target)
    return Path(target)


def copy_sound(report, target):
    """Copy Live's file. An unsaved set keeps its recordings in a temporary folder, so ours must not depend on it."""
    source = Path(str(report["file"]))
    if source.suffix.lower() not in SOUNDS or not source.is_file():
        raise FileNotFoundError(source.name)
    target = Path(target).with_suffix(source.suffix.lower())
    before = source.stat()
    try:
        shutil.copyfile(source, target)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) \
                or os.path.getsize(target) != after.st_size:
            raise OSError("Live is still writing.")
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return target


# --- The finished video ---

class Cover:
    """The video of one take: what the player wants it to be, what its file is by now, and what a phone can already watch."""

    def __init__(self, key, video, facts, chosen=None):
        self.key, self.video, self.facts = key, Path(video), facts
        self.state = "wait"       # wait, ready or failed
        self.why = ""
        self.told = ""            # What became of a wish that could not be met, although the video is fine.
        self.step, self.percent = "", 0
        self.shown = None         # What a phone needs to show the take before the video is ready, in every style.
        self.times, self.peak = None, 0  # When the pictures were taken, and how high Live's sound goes.
        self.sounds = set()       # The sounds with which a phone can watch the take now.
        self.round = 0            # Goes up with every new preview.
        self.first = True         # The player waits for it.
        self.stuck = False        # No more previews, because they don't work.
        self.new = None           # The sound of the take when Live played it once more: its file and its facts.
        self.tries = Counter()    # How often each piece of work was begun.
        self.job = ""             # Its number in the list of jobs.
        self.taken = facts.get("rolled") or 0.0  # When it was filmed. A video can arrive long after a newer one.
        with suppress(OSError):
            self.taken = self.taken or self.video.stat().st_mtime
        # What the player wants. A choice counts for all videos that come, and each keeps what it got.
        self.style, self.mix = STYLES[-1], random.randrange(100)  # mix: which downbeats chance picks.
        self.shift, self.sound = 0, VOICES[0]
        made, master = facts.get("cover"), facts.get("master")
        if not isinstance(made, dict) or made.get("file") != self.out.name or not self.out.is_file():
            made = None
        for wish in (chosen, made and {"sound": "raw", **made}, facts.get("wanted")):
            if isinstance(wish, dict):
                self.style = wish["style"] if wish.get("style") in STYLES else self.style
                self.mix = wish["mix"] if type(wish.get("mix")) is int else self.mix
                self.shift = within(wish["sound_ms"]) if type(wish.get("sound_ms")) is int else self.shift
                self.sound = wish["sound"] if wish.get("sound") in VOICES else self.sound
        # What the finished file is. Older versions noted less, and their videos have Live's own sound.
        self.made = made and {**self.wish(), "sound": "raw", "capture": self.capture, "plan": None, **made}
        # What is known about the better sound. None: not made yet, False: it could not be made.
        self.master = master if isinstance(master, dict) and master.get("capture") == self.capture and self.best.is_file() else None
        self.seen = bool(facts.get("seen", self.made))  # The player has saved or closed the finished video.

    @property
    def out(self):
        return self.video.with_name(self.video.stem + " cover.mp4")

    @property
    def best(self):
        """The sound that was made from the capture, next to it."""
        return self.video.with_name(self.video.stem + " master.wav")

    @property
    def raw(self):
        return self.video.with_name(self.facts["sound"]["file"])

    @property
    def capture(self):
        """Which of Live's recordings of this take it is. There is another one if Live has played it once more."""
        return (self.facts.get("sound") or {}).get("capture", 1)

    @property
    def voice(self):
        """The sound that the video gets. If the better one can't be made, Live's own has to do."""
        return "raw" if self.master is False else self.sound

    def check(self):
        """What the player should look at before anybody else sees the video."""
        sound, facts = self.facts["sound"], self.facts
        unsure = sound["unsure"] + facts["unsure"]
        if unsure > FRAME:
            return f"Check sync. Sound and picture may be {unsure * 1000:.0f} ms apart."
        if not facts.get("steady", True):
            return "Check sync. The clock of the PC was changed during the take."
        if facts.get("pause", 0) > .5:
            return f"Check the picture. It stands still for {facts['pause']:.1f} seconds."
        if facts.get("missing", 0) > .03 * facts.get("frames", 0):
            share = facts["missing"] / (facts["missing"] + facts["frames"])
            return f"Check the picture. {100 * share:.0f} % of its pictures are missing."
        if facts.get("sharp", 1) < .4:
            return "Check the picture. The connection was slow, so it may be less sharp."
        return ""

    def plan(self, style=""):
        """The moves that the phone shows in this style, so that the video gets the same."""
        some = self.shown and self.shown["plans"][style or self.style]
        return some and some[self.mix % len(some)]

    def wish(self):
        return {"style": self.style, "mix": self.mix, "sound_ms": self.shift, "sound": self.sound}

    def aim(self):
        """What a file is that is made now."""
        return dict(self.wish(), sound=self.voice, capture=self.capture, plan=self.plan(), file=self.out.name)

    def lacks(self):
        """The piece of work that makes the file what the player wants, or an empty text if it already is."""
        made = self.made
        if not made or made["sound_ms"] != self.shift:
            return "film"
        if (made["plan"] != self.plan() if self.shown and made["plan"] else
                made["style"] != self.style or self.style == "downbeats" and made["mix"] != self.mix):
            return "film"
        return "" if (made["sound"], made["capture"]) == (self.voice, self.capture) else "sound"

    def previews(self):
        """The sounds with which the phone could watch the take, but can't yet."""
        return [voice for voice in reversed(VOICES) if voice not in self.sounds and (voice == "raw" or self.master)]

    def order(self, folder, do):
        """What the maker needs for a piece of work."""
        facts, (raw, sound), plan = self.facts, self.new or (self.raw, self.facts["sound"]), self.plan()
        if do == "look":  # What was made stays, whatever a new look at the take would say.
            plan = self.made["plan"] if self.lacks() in ("", "sound") else None
            if plan and self.new:
                plan = moved(plan, facts["sound"], sound)
        return {
            "do": do, "video": str(self.video), "raw": str(raw), "master": str(self.best),
            "stems": [dict(part, file=str(folder / Path(part["file"]).name)) for part in sound.get("stems") or ()],
            "ahead": facts["began"] - sound["began"] - self.shift / 1000,  # The player can want the sound later.
            "video_rate": facts["rate"], "sound_rate": sound["rate"], "video_seconds": facts["seconds"],
            "notes": sound.get("notes", []), "bars": sound.get("bars", []), "style": self.style, "mix": self.mix,
            "plan": plan, "plans": bool(self.new or not self.shown), "taken": self.times, "peak": self.peak,
            "voice": self.voice, "loud": self.master["lufs"] if self.master else None,
            "previews": {voice: str(folder / (self.key + PREVIEWS[voice])) for voice in
                         (["raw"] if self.new else self.previews())} if do == "look" and self.first else {},
            "own": str(folder / self.key), "out": str(self.out),
            "part": str(self.video.with_name(self.key + (".levels" if do == "levels" else ".cover")))}


class Work:
    """One piece of work for a video, and the process that does it."""

    def __init__(self, cover, do, quick=False):
        self.cover, self.do, self.quick, self.proc, self.job = cover, do, quick, None, {}
        self.vain = ""            # Why nobody wants it any more: "old", as the player chose something else, or "later".
        self.why = ""             # What went wrong.
        self.found = {}           # What the maker says about it.
        self.side = do == "look" and bool(cover.shown and not cover.new)  # Only previews. The finished video doesn't wait for them.

    @property
    def tells(self):
        """Whether the player hears how far it is."""
        return self.cover.state == "wait" and not self.side


def within(ms):
    return max(-FARTHEST, min(FARTHEST, ms))


def moved(plan, old, new):
    """The same pictures in another capture, in which the take begins at another second. None if that doesn't have all of it."""
    start = (plan["start"] * old["rate"] + old["began"] - new["began"]) / new["rate"]
    end = start + plan["end"] - plan["start"]
    return {**plan, "start": round(start, 6), "end": round(end, 6)} if start > -MISSING and end < new["seconds"] + MISSING else None


def in_time(facts):
    """Whether it is known when the film and its sound began, on one clock."""
    return all(isinstance((one or {}).get(name), (int, float)) for one in (facts, facts.get("sound")) for name in ("began", "rate", "unsure"))


def key_of(video, facts):
    """The key of a film that is only files by now. Older versions didn't note it, so there the name decides."""
    key = str(facts.get("key"))
    return key if re.fullmatch("[0-9a-f]{16}", key) else hashlib.sha256(video.stem.encode("utf-8")).hexdigest()[:16]


def _stamp(path):
    with suppress(OSError):
        about = path.stat()
        return about.st_mtime_ns, about.st_size


class Covers:
    """Makes one finished video after the other, each piece of work in a process of its own.

    Live's sound comes first: nothing long begins while Live plays, and nothing long goes on while it records. Only the
    take that the player waits for can be watched at once, because no picture is encoded for that. So it has its own thread.
    """

    def __init__(self, folder, studio, recording, changed=lambda: None, log=lambda *a, **more: None, playing=lambda: False,
                 hardware=None):
        self.folder, self.studio, self.recording, self.playing = Path(folder), studio, recording, playing
        self.changed, self.log, self.hardware = changed, log, hardware
        self.jobs = None          # The list of jobs that phones can ask for, see jobs.py.
        self.tools = None         # The add-on, which can fetch the package for the sound.
        self.cond = threading.Condition()
        self.writing = threading.Lock()  # For the notes next to the videos.
        self.known, self.done = {}, {}   # done: what was finished in this run, by its key.
        self.line = []            # The videos of which something is missing.
        self.now = self.looking = None   # The video that each of the two threads works on.
        self.works, self.waste = [], []  # What goes on now, and files that nobody needs any more.
        self.coming = set()       # Films whose single sounds are still being copied.
        self.later = {}           # Second sounds of films that are still on their way: their files and facts, by the key.
        self.style, self.shift, self.sound = STYLES[-1], 0, VOICES[0]  # What the next video gets.
        with suppress(OSError, ValueError, AttributeError):
            sound = json.loads((self.folder / CHOICE).read_text("ascii")).get("sound")
            self.sound = sound if sound in VOICES else self.sound
        self.thread = self.looks = None
        self.fetching = False
        self.over = threading.Event()

    @property
    def closed(self):
        return self.over.is_set()

    def add(self, key, video, facts, first=True):
        """Returns why there will be no finished video, or an empty text."""
        sound = facts.get("sound") or {}
        if not sound.get("file") or not facts.get("seconds"):
            return "none"
        if self.watch(key, first):
            return ""
        cover = Cover(key, video, facts, self._chosen())
        if not in_time(facts):
            cover.state, cover.why = "failed", "clock"
        with self.cond:
            if self.known.setdefault(key, cover) is cover:
                cover.first = first
                if first:
                    self._bring_forward(cover)
                if cover.state != "failed":
                    self._go_on(cover)
            later = self.later.pop(key, None)
        if later:
            self.hear_again(key, *later)
        self.changed()
        return ""

    def watch(self, key, first=True):
        """The player has this take open again. False if its video isn't known here."""
        with self.cond:
            cover = self.known.get(key)
            if cover and first and not cover.first:
                cover.first = True
                self._bring_forward(cover)
                self._go_on(cover)
        if cover:
            self.changed()
        return bool(cover)

    def _chosen(self):
        return {"style": self.style, "sound_ms": self.shift, "sound": self.sound}

    def _bring_forward(self, cover):
        """The player waits for this one now. Only that has previews, because each is as big as the camera's video."""
        for old in list(self.known.values()):
            if old is not cover:
                if old.first:
                    self._stop(old, "look")
                    self._clean(old)
                old.first = False
                if old.state != "wait":
                    self._let_go(old)
        cover.stuck = False
        if cover in self.line:
            self.line.remove(cover)
            self.line.insert(0, cover)

    def _let_go(self, cover):
        self._stop(cover, *STEP_OF)
        if cover in self.line:
            self.line.remove(cover)
        if cover.new:
            self.waste.append(cover.new[0])
        self.known.pop(cover.key, None)

    def _start(self):
        if not self.thread and not self.closed:
            self.thread = threading.Thread(target=self._work, name="covers", daemon=True)
            self.looks = threading.Thread(target=self._look, name="cover-looks", daemon=True)
            self.thread.start()
            self.looks.start()

    def forget(self, key):
        """The video goes away with its take. False while it is in use. That ends soon, and then it can be asked again."""
        with self.cond:
            cover = self.known.get(key)
            if cover is None:
                return True
            busy = cover in (self.now, self.looking)
            self._clean(cover)
            self._let_go(cover)
            self.done.pop(key, None)
            self._end_job(cover, "cancelled")
        return not busy

    def busy(self):
        return bool(self.now or self.looking) or self.studio() is not None and bool(self.line or self._unwatched())

    def close(self):
        with self.cond:
            self.over.set()
            for work in self.works:
                self._kill(work)
            self.cond.notify_all()

    # --- What the player wants ---

    def move_sound(self, key, by):
        """The player hears the sound too early or too late. That is the same for every take of this rig."""
        with self.cond:
            cover = self.known.get(key)
            self.shift = within((cover.shift if cover else self.shift) + by)
            if cover:
                cover.shift, cover.shown, cover.made = self.shift, None, None
                cover.sounds.clear()
                self._want(cover, "look", "film", "sound")
        self._note(cover)
        self.changed()

    def choose(self, key, style, mix):
        """The player wants another edit. Phones show it at once, because they know the moves of all styles."""
        with self.cond:
            cover, self.style = self.known.get(key), style
            if cover and (style, mix) != (cover.style, cover.mix):
                cover.style, cover.mix = style, mix
                self._want(cover, "film", "sound")
        self._note(cover)
        self.changed()

    def choose_sound(self, key, sound):
        """The better sound or Live's own, for this video and for those that come."""
        with self.cond:
            cover, self.sound = self.known.get(key), sound
            if cover and sound != cover.sound:
                cover.sound = sound
                self._want(cover, "sound")
        with suppress(OSError):
            atomic_write_json(self.folder / CHOICE, {"sound": sound})
        self._note(cover)
        self.changed()

    def was_seen(self, key):
        """The player has saved the finished video, or closed it."""
        cover = self.known.get(key)
        if cover and cover.state != "wait" and not cover.seen:
            cover.seen = True
            self._note(cover)
            self.changed()

    def hear_again(self, key, file, sound):
        """Live has played this take once more, and that is how it sounds now. The pictures stay if they can."""
        with self.cond:
            cover = self.known.get(key)
            if not cover:
                self.later[key] = file, sound
                return
            if cover.new:
                self.waste.append(cover.new[0])
            cover.new, cover.state = (Path(file), sound), "wait"
            self._want(cover, *STEP_OF)
        self.changed()

    def add_parts(self, key, sound, parts):
        """The single sounds of a capture are here too, or there are none. sound: the facts of that capture."""
        with self.cond:
            sound["stems"] = parts
            self.coming.discard(key)
            self.cond.notify_all()
        self._note(self.known.get(key))

    def keep_sound(self, key, why):
        """Live has played a take once more, but nothing came of it."""
        cover = self.known.get(key)
        if cover:
            cover.told = KEPT + why
            self.changed()

    def _want(self, cover, *vain):
        """Something else is wanted of a video. vain: the pieces of work that nobody needs any more."""
        if cover.why == "clock" and not cover.new:
            return
        self._stop(cover, *vain)
        cover.state, cover.why, cover.told, cover.stuck, cover.seen = "wait", "", "", False, False
        cover.master = cover.master or None  # What could not be made is tried once more.
        cover.tries.clear()
        self._go_on(cover)

    # --- One after the other ---

    def _next(self, cover):
        """The next piece of work for a video, or an empty text."""
        if cover.state == "failed" or cover.stuck and cover.state == "ready":
            return ""
        lacks = cover.new or cover.lacks()
        if not lacks and not cover.first:  # Nobody watches it now.
            return ""
        if cover.new or not cover.shown:
            return "look"
        if cover.master is None and (cover.first or cover.sound == "master"):
            return "levels"
        return lacks

    def _go_on(self, cover):
        """Put a video into the line as long as anything of it is missing, and say how far it is."""
        lacks = cover.state != "failed" and bool(cover.new or cover.lacks())
        if lacks and cover.state == "ready":
            cover.state, cover.stuck = "wait", False
        todo = self._next(cover)
        if cover.state != "failed":
            if lacks:  # Then todo says what comes first.
                self.done.pop(cover.key, None)
                if self.jobs:
                    cover.job = self.jobs.want("render", cover.key, cover.facts.get("title") or cover.video.stem, STEP_OF[todo])["id"]
                if not cover.step or not any(work.cover is cover and work.tells and not work.vain for work in self.works):
                    cover.step, cover.percent = STEP_OF[todo], 0
                    self._report(cover)
            else:
                cover.state, cover.step, cover.percent = "ready", "", 0
                self.done[cover.key] = cover
                self._end_job(cover, "done")
        if todo and cover not in self.line:
            self.line.insert(0 if cover.first else len(self.line), cover)
        elif not todo and cover in self.line:
            self.line.remove(cover)
        self._start()
        self.cond.notify_all()

    def guard(self):
        """What Live does that a new video has to wait for, or an empty text."""
        return "recording" if self.recording() else "playing" if self.playing() else ""

    def _held(self, cover):
        """Why nothing happens with an unfinished video, or an empty text."""
        if self.studio() is None:
            return "tools"
        if any(work.cover is cover and work.tells for work in list(self.works)) or cover.first and self._next(cover) == "look":
            return ""
        return self.guard() or ("line" if self.now not in (None, cover) or self.line[:1] != [cover] else "")

    def _work(self):
        """The thread for everything that takes long."""
        told = ""
        while True:
            with self.cond:
                while not self.closed:
                    cover = self.line[0] if self.line else None
                    todo = cover and self._next(cover)
                    if cover and not todo:
                        self._go_on(cover)
                        continue
                    # The other thread does its first look, or its single sounds aren't here yet.
                    soon = todo == "look" and cover.first or todo == "levels" and cover.key in self.coming
                    why = todo and not soon and self.guard()
                    if todo and not soon and not why and self.studio() is not None:
                        break
                    if why and why != told:
                        told = why
                        self.log("audio-guard-deferred", job="video", reason=why, waiting=len(self.line), flowId=cover.job)
                        self._report(cover, "waiting")
                    self.cond.wait(1)
                if self.closed:
                    return
                told, self.now, work = "", cover, Work(cover, todo)
                self.works.append(work)
            self.changed()
            self._do(work)

    def _unwatched(self):
        """The take that the player waits for, if a preview of it is missing and nobody makes it already."""
        busy = [work.cover for work in list(self.works) if work.do == "look"]
        return next((c for c in list(self.known.values()) if c.first and c.state != "failed" and not c.stuck and c not in busy
                     and (c.new or not c.shown or c.previews())), None)

    def _look(self):
        """The thread for the take that the player waits for. It goes on while Live plays or records."""
        while True:
            with self.cond:
                while not self.closed and not self.waste and (self.studio() is None or not self._unwatched()):
                    self.cond.wait(1)
                if self.closed:
                    return
                waste, self.waste = self.waste, []
                self.looking = self._unwatched() if self.studio() is not None else None
                work = self.looking and Work(self.looking, "look", quick=True)
                if work:
                    self.works.append(work)
            for file in waste:
                with suppress(OSError):  # A phone may still load it. The next clean-up gets it.
                    file.unlink()
            if work:
                self.changed()
                self._do(work)

    def _do(self, work):
        """Do a piece of work, and see what that means for the video. Nothing that goes wrong here ends the thread."""
        cover, done = work.cover, False
        try:
            before = _stamp(cover.out)
            done = self._run(work)
            if done:
                self._have(work)
            elif _stamp(cover.out) != before:
                cover.made = None  # It ended right after it gave the file its name.
        except Exception as error:
            at = traceback.extract_tb(error.__traceback__)[-1]  # The words of an error can name a folder of the player.
            self.log("cover-work", level="warn", piece=work.do, error=type(error).__name__, reason=f"{at.name}, line {at.lineno}", flowId=cover.job)
            done, work.why = False, work.why or "failed"
        with self.cond:
            self.works.remove(work)
            if work.quick:
                self.looking = None
            else:
                self.now = None
            if done:
                del cover.tries[work.do]
            elif work.vain:  # That was us, so it doesn't count.
                cover.tries[work.do] = max(0, cover.tries[work.do] - 1)
            elif not self.closed and (work.why not in ("", "failed") or cover.tries[work.do] > 1):
                self._give_up(work)
            if self.known.get(cover.key) is cover and not self.closed:
                self._go_on(cover)
        self.changed()

    def _run(self, work):
        """Let the maker do it. Returns whether it has."""
        cover, command = work.cover, self.studio()
        if not command:
            work.vain = "later"
            return False
        # Somebody may have deleted what is needed by hand. Then that comes first.
        if work.do == "sound" and not cover.out.is_file():
            work.vain, cover.made = "old", None
        if cover.master and not cover.best.is_file():
            work.vain, cover.master = "old", None
        if work.vain:
            return False
        with self.cond:
            cover.tries[work.do] += 1
            careful, job = cover.tries[work.do] > 1, cover.order(self.folder, work.do)
            work.job, work.aim = job, cover.aim()
        if any(not Path(part["file"]).is_file() for part in job["stems"]):
            job["stems"] = []
        encoders = ENCODERS[-1:]
        if self.hardware and work.do == "film":
            ffmpeg = Path(command[0]).with_name("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            encoders = self.hardware.encoders(ffmpeg if ffmpeg.is_file() else "ffmpeg")
        # A second try goes without what may have broken the first one: the graphics card, its encoder, the package for the sound.
        job.update(encoders=encoders[-1:] if careful else encoders, threads=thread_cap(), careful=careful,
                   gentle=bool(self.guard()), pedals=self._pedals() if work.do == "levels" and not careful else "")
        proc = subprocess.Popen(
            [*command, SCRIPTS / "cover_maker.py"], env=child_env(self.folder / "scratch"), creationflags=FLAGS,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
        group, heard, over, done = _group(proc), [time.monotonic()], threading.Event(), False
        with self.cond:
            work.proc = proc
            if work.vain or self.closed:
                self._kill(work)
        threading.Thread(target=self._watch, args=(work, heard, over), name="cover-watch", daemon=True).start()
        try:
            with suppress(OSError):
                proc.stdin.write(json.dumps(job) + "\n")
                proc.stdin.flush()
            for line in proc.stdout:
                heard[0] = time.monotonic()
                with suppress(ValueError, KeyError, TypeError):
                    done = self._hear(work, json.loads(line)) or done
        finally:
            over.set()
            proc.kill()
            proc.wait()
            for pipe in (proc.stdin, proc.stdout):
                with suppress(OSError):
                    pipe.close()
            if group:
                _close(group)
        if done and careful and self.hardware and work.do == "film":
            self.hardware.distrust(encoders[0][0])  # The first try crashed or hung, and that must not cost every video the same time.
        if not done:
            with suppress(OSError):
                Path(job["part"]).unlink()
            if work.vain == "later":
                self.log("job-preempted", job="video", reason=self.guard() or "tools", percent=cover.percent, flowId=cover.job)
        return done

    def _hear(self, work, message):
        """Returns True if the work is done. What was made is there then, even if nobody wants it any more."""
        cover = work.cover
        if "broken" in message:
            self.hardware.distrust(message["broken"])
        with self.cond:
            work.found.update(message)
            if work.vain:
                return "done" in message
            if "step" in message:
                if not work.tells:
                    return False
                cover.step, cover.percent = str(message["step"]), int(message["percent"])
                self._report(cover)
            elif "plans" in message:
                cover.sounds.difference_update(work.job["previews"])  # They are written from now on.
            elif message.get("preview") in VOICES and not cover.new:
                self._show(work, message["preview"])
            elif "error" in message:
                work.why = message["error"] if message["error"] in WHY else "failed"
        self.changed()
        return "done" in message

    def _watch(self, work, heard, over):
        """End a process that hangs, that would take power from Live while it records, or that an update of the tools needs."""
        while not over.wait(.2):
            if self.studio() is None or self.recording() and not work.quick:
                work.vain = work.vain or "later"
            elif time.monotonic() - heard[0] <= SILENT:
                continue
            self._kill(work)
            return

    def _stop(self, cover, *pieces):
        for work in self.works:
            if work.cover is cover and work.do in pieces:
                work.vain = "old"
                self._kill(work)

    @staticmethod
    def _kill(work):
        if work.proc:
            with suppress(OSError):
                work.proc.kill()

    # --- What came of it ---

    def _show(self, work, sound=""):
        """A phone can watch the take now, with this sound."""
        found, cover = work.found, work.cover
        if "plans" in found:
            cover.shown = {"plans": found["plans"], "late": found["late"]}
            cover.times, cover.peak = found["taken"], found["peak"]
        if sound:
            cover.round += sound == "raw"
            cover.sounds.add(sound)

    def _have(self, work):
        cover = work.cover
        if work.do == "look":
            with self.cond:
                if work.vain:
                    return
                new = cover.new  # So this look was at that one.
            if new:
                self._swap(work)
            with self.cond:
                if work.vain == "old":  # In this very moment the player has done something else, so it has to look once more.
                    cover.shown = None
                else:
                    self._show(work, "raw" if new and work.job["previews"] else "")
        elif work.do == "levels":
            with self.cond:
                if work.aim["capture"] == cover.capture:
                    cover.master = dict(work.found["levels"], capture=cover.capture)
                    self._drop_parts(cover)
            self._note(cover)
        else:
            self._keep(cover, work.aim, work.found.get("heard"))
            self.log("cover", state="made", piece=work.do, sound=work.aim["sound"], flowId=cover.job)

    def _swap(self, work):
        """The new capture takes the place of the old one. That goes to the deleted takes, which only the player empties."""
        cover, (file, sound) = work.cover, work.cover.new
        old, target, away = cover.raw, cover.video.with_suffix(file.suffix), cover.video.parent / AWAY
        spot = next(spot for spot in (away / f"{old.stem} before{n}{old.suffix}" for n in ("", *(f" {n}" for n in range(2, 1000))))
                    if not spot.exists())
        if old.is_file():
            away.mkdir(exist_ok=True)
            move(old, spot)
        try:
            move(file, target)
        except OSError:
            with suppress(OSError):
                move(spot, old)
            raise
        with self.cond:
            self._drop_parts(cover)
            sound.update(file=target.name, capture=cover.capture + 1)
            cover.facts["sound"], cover.new, cover.master = sound, None, None
            cover.sounds.discard("master")
            # A plan counts in the seconds of one capture. Without a new one the pictures of the finished video don't fit any more.
            cover.made = work.job["plan"] and cover.made and dict(cover.made, plan=work.job["plan"])
        self._note(cover)

    def _give_up(self, work):
        cover, why = work.cover, work.why or "failed"
        self.log("cover", level="warn", state="failed", piece=work.do, why=why, flowId=cover.job)
        cover.tries.clear()
        if work.do == "look" and cover.new:
            self.waste.append(cover.new[0])
            cover.new, cover.told = None, KEPT + AGAIN.get(why, AGAIN["failed"])
            if not in_time(cover.facts):
                cover.state, cover.why = "failed", "clock"
                self._end_job(cover, "failed", "clock", WHY["clock"])
        elif cover.state == "ready" or work.do == "look" and cover.shown:
            cover.stuck = True
        elif work.do == "levels" and why != "space":
            cover.master = False
        else:
            cover.state, cover.why, cover.step, cover.percent = "failed", why, "", 0
            self._end_job(cover, "failed", why, WHY[why])

    def _keep(self, cover, aim=None, heard=None):
        """Note what the finished file is. Without an aim it is what the player wants now."""
        cover.made = dict(aim or cover.aim(), check=cover.check(), heard=heard)
        self._note(cover)

    def _note(self, cover):
        """Write next to the video what was made of it and what is wanted, so that the next start of Third Hand goes on there."""
        if not cover:
            return
        about = cover.video.with_suffix(".json")
        with self.writing, suppress(OSError, ValueError):
            facts = json.loads(about.read_text("utf-8"))
            facts.update(key=cover.key, wanted=cover.wish(), seen=cover.seen, sound=cover.facts.get("sound"),
                         cover=cover.made, master=cover.master)
            atomic_write_json(about, {name: value for name, value in facts.items() if value or name not in ("cover", "master")})

    def _report(self, cover, state="running"):
        if self.jobs and cover.job:
            self.jobs.step(cover.job, percent=cover.percent)  # By itself, because that doesn't go to the disk.
            self.jobs.step(cover.job, state=state, stage=cover.step)

    def _end_job(self, cover, state, code="", text=""):
        if self.jobs and cover.job:
            self.jobs.end(cover.job, state, code, text)

    def _drop_parts(self, cover):
        self.waste += [self.folder / Path(part["file"]).name for part in cover.facts["sound"].get("stems") or ()]
        cover.facts["sound"]["stems"] = []

    def _clean(self, cover):
        cover.sounds.clear()
        self.waste += [self.folder / (cover.key + end) for end in PREVIEWS.values()]

    # --- The package for the sound ---

    def _pedals(self):
        """The folder of the package that mastering.py likes best, or nothing. It comes by itself, and no video waits for it."""
        if not self.tools:
            return ""
        if self.tools.has("pedalboard"):
            return str(self.tools.place("pedalboard"))
        if not self.fetching:
            self.fetching = True
            threading.Thread(target=self._fetch, name="cover-pedals", daemon=True).start()
        return ""

    def _fetch(self):
        try:
            self.tools.get("pedalboard", self.over)
        except Exception as error:
            if not self.closed:
                self.log("cover-pedals", level="warn", error=type(error).__name__, reason=getattr(error, "code", ""))
        self.fetching = False  # If it didn't come, the next video asks for it again.

    # --- After a start, and once a day ---

    def tidy(self, videos, alive=(), start=False):
        """Delete what is left of work that was cut off or given up. Returns how many files that were.

        Only files that this program made for itself count. They are known by their names, which are no words that a player
        would read, and none of them belongs to a film that is on its way. alive: the keys of those films.
        """
        with self.cond:
            alive = {*self.known, *alive}
        videos, files = Path(videos), []
        for folder, names, days in ((self.folder, OWN, 0), (self.folder, PARTS, 7), (self.folder, LEFT, 1), (videos, BESIDE, 0), (videos, LEFT, 1)):
            with suppress(OSError):
                files += [(file, days) for file in folder.iterdir()
                          if (key := names.fullmatch(file.name)) and key[1] not in alive]
        with suppress(OSError):
            files += [(file, 1) for file in (self.folder / "scratch").iterdir()]
        with suppress(OSError):  # Live's script puts the notes of a take there, see _played().
            files += [(file, 1) for file in Path(tempfile.gettempdir()).glob("stagerig-notes-*.json")]
        if start:  # Only the window that is open now can show the video of a camera test.
            files += [(self.folder / name, 0) for name in ("test.mp4", "test.part")]
        gone = size = 0
        for file, days in files:
            with suppress(OSError):
                about = file.stat()
                if time.time() - about.st_mtime >= days * DAY:
                    file.unlink()
                    gone, size = gone + 1, size + about.st_size
        if gone:
            self.log("cover-tidy", files=gone, mb=round(size / 1e6, 1))
        return gone

    def keep_tidy(self, videos, alive):
        """alive: tells the keys of the films that are on their way."""
        self.tidy(videos, alive(), start=True)

        def daily():
            while not self.over.wait(DAY):
                try:
                    self.tidy(videos, alive())
                except Exception as error:
                    self.log("cover-tidy", level="warn", error=type(error).__name__)

        threading.Thread(target=daily, name="cover-tidy", daemon=True).start()

    def catch_up(self, videos):
        """Go on with what an earlier run of Third Hand could not finish.

        Returns when the newest take was filmed, and its number if the player has not seen its video yet.
        """
        newest, notes = (0, 0), [note for note in Path(videos).glob("*.json") if not note.name.endswith(".part.json")]
        for about in sorted(notes, reverse=True)[:20]:
            with suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
                facts, video = json.loads(about.read_text("utf-8")), about.with_suffix(".mp4")
                young = time.time() - video.stat().st_mtime < 7 * DAY
                cover = Cover(key_of(video, facts), video, facts, self._chosen())
                # A finished video that is gone was deleted by the player.
                unfinished = young and bool(facts["sound"]["file"]) and bool(cover.made and cover.lacks() or "cover" not in facts)
                if unfinished:
                    self.add(cover.key, video, facts, first=False)
                newest = max(newest, (cover.taken, int(facts.get("take") or 0) if not cover.seen and (unfinished or cover.made) else 0))
        return newest

    # --- What people see ---

    def file(self, key, kind, sound=""):
        """The finished video, or a preview with one of the two sounds. Who doesn't say which gets Live's own, as ever."""
        cover, path = self.known.get(key), None
        if cover and kind == "video" and cover.state == "ready":
            path = cover.out
        elif cover and kind == "preview" and (sound in cover.sounds or sound in ("", "raw") and cover.shown and cover is not self.looking):
            path = self.folder / (key + PREVIEWS[sound or "raw"])
        return path if path and path.is_file() else None

    def progress(self):
        """How far the video is that is made next, or None if there is nothing to do."""
        return next(({"step": cover.step, "percent": cover.percent} for cover in list(self.line) if cover.state == "wait"), None) \
            if self.studio() is not None else None

    def view(self, key):
        cover = self.known.get(key)
        if not cover:
            return None
        held = self._held(cover) if cover.state == "wait" else ""
        if cover.state == "failed":
            text = WHY[cover.why]
        elif cover.state == "ready":
            text = cover.told or cover.check() or "Video ready"
        elif held:
            text = HELD[held]
        else:
            text = STEPS.get(cover.step, "Making the video") + (f", {cover.percent} %" if cover.percent else "")
        return {"key": key, "state": cover.state if cover.state != "wait" else "wait" if held else "making", "text": text,
                "preview": cover.round if "raw" in cover.sounds else 0, "style": cover.style, "mix": cover.mix, "sound_ms": cover.shift,
                "again": cover.why in ("space", "failed"), "step": cover.step, "percent": cover.percent, "sound": cover.voice,
                "sounds": [voice for voice in VOICES if voice in cover.sounds], "job": cover.job, "seen": cover.seen}
