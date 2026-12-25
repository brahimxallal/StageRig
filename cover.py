"""The finished video of a take: Live's own sound, and which place in it belongs to which picture.

Live, this server and the camera phone each have a clock. The server's clock joins them. camera.py knows when each
picture was taken, and here we work out when each place in Live's sound file was played.
"""

from contextlib import suppress
import hashlib
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import threading
import time

from hardware import ENCODERS, thread_cap
from library import atomic_write_json  # Whole or not at all, so a full disk leaves the old note.
from studio import SCRIPTS, _close, _group
from studio_device import FLAGS, child_env

SOUNDS = (".wav", ".aif", ".aiff")  # What Live records to, by its settings.
SPAN = 5.0                          # Seconds of a take from which one reading counts.
JITTER = .004                       # Seconds that a good reading may be late.
FRAME = 1 / 30                      # A picture of the finished video. Sound and picture may be this far apart.
SILENT = 120                        # Seconds without a word from the process that makes a video.
FARTHEST = 500                      # Milliseconds that the player can move the sound.
STYLES = "normal", "downbeats", "studied"  # How the picture moves, see scripts/cover_plan.py.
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
    """The finished video of one take, and what became of it."""

    def __init__(self, key, video, facts):
        self.key, self.video, self.facts = key, Path(video), facts
        self.state = "wait"       # wait, making, ready or failed
        self.why = ""
        self.percent = 0
        self.shown = None         # What a phone needs to show the take before the video is ready, in every style.
        self.mix = random.randrange(100)  # Which downbeats chance picks.
        self.round = 0            # Goes up with every new preview.
        self.first = True         # The player waits for it.
        self.tries = 0
        self.taken = facts.get("rolled") or 0.0  # When it was filmed. A video can arrive long after a newer one.
        with suppress(OSError):
            self.taken = self.taken or self.video.stat().st_mtime
        made = facts.get("cover")
        if isinstance(made, dict) and made.get("file") == self.out.name and self.out.is_file():
            self.state = "ready"  # From an earlier run.

    @property
    def out(self):
        return self.video.with_name(self.video.stem + " cover.mp4")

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

    def plan(self, style):
        """The moves that the phone shows in this style, so that the video gets the same."""
        some = self.shown and self.shown["plans"][style]
        return some and some[self.mix % len(some)]

    def job(self, folder, shift, style):
        """Everything the maker needs. shift: how many milliseconds later the player wants the sound."""
        sound, facts = self.facts["sound"], self.facts
        return {
            "video": str(self.video), "sound": str(self.video.with_name(sound["file"])),
            "ahead": facts["began"] - sound["began"] - shift / 1000,
            "video_rate": facts["rate"], "sound_rate": sound["rate"], "video_seconds": facts["seconds"],
            "width": facts.get("width", 0), "height": facts.get("height", 0),
            "notes": sound.get("notes", []), "bars": sound.get("bars", []),
            "style": style, "mix": self.mix, "plan": self.plan(style),
            "preview": str(folder / f"{self.key}.preview.mp4"), "part": str(self.video.with_name(self.key + ".cover")),
            "careful": self.tries > 1, "out": str(self.out)}


def cover_key(video):
    """The key of a video that is only a file by now, always the same one."""
    return hashlib.sha256(video.stem.encode("utf-8")).hexdigest()[:16]


class Covers:
    """Makes one finished video after the other, in a process of its own. Live's sound comes first: none begins while Live
    plays, and none goes on while it records."""

    def __init__(self, folder, studio, recording, changed=lambda: None, log=lambda *a, **more: None, playing=lambda: False,
                 hardware=None):
        self.folder, self.studio, self.recording, self.playing = Path(folder), studio, recording, playing
        self.changed, self.log, self.hardware = changed, log, hardware
        self.cond = threading.Condition()
        self.line, self.known, self.now = [], {}, None
        self.done = {}            # What was finished in this run, by its key.
        self.shift, self.style = 0, STYLES[-1]
        self.proc = self.thread = None
        self.closed = False

    def add(self, key, video, facts, first=True):
        """Returns why there will be no finished video, or an empty text."""
        sound = facts.get("sound") or {}
        if not sound.get("file") or not facts.get("seconds"):
            return "none"
        cover = Cover(key, video, facts)
        if any(not isinstance(k.get(n), (int, float)) for k in (sound, facts) for n in ("began", "rate", "unsure")):
            cover.state, cover.why = "failed", "clock"
        cover.first = first
        with self.cond:
            if key in self.known:
                return ""
            for old in list(self.known.values()):  # A preview is as big as the camera's video.
                if first and old.state in ("ready", "failed"):
                    self._clean(old)
                    del self.known[old.key]
            self.known[key] = cover
            if cover.state == "ready":
                self.done[key] = cover
            if cover.state == "wait":
                self.line.insert(0 if first else len(self.line), cover)
                self._start()
            self.cond.notify_all()
        self.changed()
        return ""

    def _start(self):
        if not self.thread and not self.closed:
            self.thread = threading.Thread(target=self._work, name="covers", daemon=True)
            self.thread.start()

    def forget(self, key):
        """The video goes away with its take. False while it is being made."""
        with self.cond:
            cover = self.known.get(key)
            if cover is None or cover is self.now:
                return cover is None
            if cover in self.line:
                self.line.remove(cover)
            self._clean(cover)
            del self.known[key]
            self.done.pop(key, None)
        return True

    def move_sound(self, key, by):
        """The player hears the sound too early or too late. That is the same for every take of this rig."""
        with self.cond:
            self.shift = max(-FARTHEST, min(FARTHEST, self.shift + by))
            self._make_again(key, None)
        self.changed()

    def choose(self, key, style, mix):
        """The player wants another edit. Phones show it at once, because they know the moves of all styles."""
        with self.cond:
            cover, before = self.known.get(key), self.style
            self.style = style
            if cover and (style, mix) != (before, cover.mix):
                cover.mix = mix
                self._make_again(key, cover.shown)
        self.changed()

    def _make_again(self, key, shown):
        cover = self.known.get(key)
        if cover and cover.why != "clock":
            self.done.pop(key, None)
            if cover is self.now:
                self._kill()
            if cover not in self.line:
                self.line.insert(0, cover)
            cover.state, cover.why, cover.tries, cover.percent, cover.shown = "wait", "", 0, 0, shown
            self._start()
        self.cond.notify_all()

    def busy(self):
        return bool(self.now) or bool(self.line) and self.studio() is not None

    def close(self):
        with self.cond:
            self.closed = True
            self._kill()
            self.cond.notify_all()

    def file(self, key, kind):
        cover = self.known.get(key)
        path = cover and (cover.out if kind == "video" else self.folder / f"{key}.preview.mp4")
        ready = cover and (cover.state == "ready" if kind == "video" else cover.shown)
        return path if ready and path.is_file() else None

    # --- One after the other ---

    def _guard(self):
        """What Live does that a new video has to wait for, or an empty text."""
        return "recording" if self.recording() else "playing" if self.playing() else ""

    def _work(self):
        while True:
            told = ""
            with self.cond:
                while not self.closed and (not self.line or self._guard() or self.studio() is None):
                    why = self.line and self._guard()
                    if why and why != told:
                        told = why
                        self.log("audio-guard-deferred", job="video", reason=why, waiting=len(self.line))
                    self.cond.wait(1)
                if self.closed:
                    return
                cover = self.now = self.line.pop(0)
                cover.state, cover.percent = "making", 0
            self.changed()
            again = False
            try:
                again = self._make(cover)
            except Exception as error:
                self.log("cover", error=type(error).__name__)
                cover.why = "failed"
            with self.cond:
                self.now = None
                if cover in self.line:
                    pass  # The player wants it in another way meanwhile.
                elif again:
                    cover.state, cover.percent = "wait", 0
                    self.line.insert(0, cover)
                else:
                    cover.state = "failed" if cover.why else "ready"
                    if not cover.why:
                        self.done[cover.key] = cover
                    self.log("cover", state=cover.state, why=cover.why)
            self.changed()

    def _make(self, cover):
        """Returns True if it has to be made once more from the start."""
        command, scratch = self.studio(), self.folder / "scratch"
        cover.tries += 1
        cover.why = ""
        careful, encoders = cover.tries > 1, ENCODERS[-1:]
        if self.hardware:
            ffmpeg = Path(command[0]).with_name("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            encoders = self.hardware.encoders(ffmpeg if ffmpeg.is_file() else "ffmpeg")
        job = dict(cover.job(self.folder, self.shift, self.style), encoders=encoders[-1:] if careful else encoders,
                   threads=thread_cap())
        proc = subprocess.Popen(
            [*command, SCRIPTS / "cover_maker.py"], env=child_env(scratch), creationflags=FLAGS, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
        group, heard = _group(proc), [time.monotonic(), ""]
        with self.cond:
            self.proc = proc
            if cover in self.line or self.closed:
                self._kill()
        over = threading.Event()
        threading.Thread(target=self._watch, args=(proc, heard, over), name="cover-watch", daemon=True).start()
        done = False
        try:
            with suppress(OSError):
                proc.stdin.write(json.dumps(job) + "\n")
                proc.stdin.flush()
            for line in proc.stdout:
                heard[0] = time.monotonic()
                with suppress(ValueError, KeyError, TypeError):
                    done = self._hear(cover, json.loads(line)) or done
        finally:
            over.set()
            with self.cond:
                self.proc = None
            proc.kill()
            proc.wait()
            for pipe in (proc.stdin, proc.stdout):
                with suppress(OSError):
                    pipe.close()
            if group:
                _close(group)
        if done:
            if careful and self.hardware:  # The first try crashed or hung, and that must not cost every video the same time.
                self.hardware.distrust(encoders[0][0])
            self._keep(cover)
            if not cover.first:
                self._clean(cover)
            return False
        with suppress(OSError):
            Path(job["part"]).unlink()
        if heard[1]:  # That was us, so it doesn't count as a try.
            self.log("job-preempted", job="video", reason=self._guard() or "tools", percent=cover.percent)
            cover.tries -= 1
            return True
        if cover.why in ("", "failed") and cover.tries < 2 and not self.closed:
            return True
        cover.why = cover.why or "failed"
        return False

    def _hear(self, cover, message):
        if "preview" in message:
            shown = message["preview"]
            with self.cond:
                if cover in self.line:
                    return False  # The sound has moved since then.
                cover.shown = {"plans": shown["plans"], "late": shown["late"]}
                cover.round += 1
        elif "percent" in message:
            if message["percent"] == cover.percent:
                return False
            cover.percent = int(message["percent"])
        elif "broken" in message:
            self.hardware.distrust(message["broken"])
        elif "error" in message:
            cover.why = message["error"] if message["error"] in WHY else "failed"
        self.changed()
        return "done" in message

    def _watch(self, proc, heard, over):
        """End a process that hangs, that would take power from Live while it records, or that Studio's update needs."""
        while not over.wait(.2):
            if self.recording() or self.studio() is None:
                heard[1] = "later"
            elif time.monotonic() - heard[0] <= SILENT:
                continue
            with suppress(OSError):
                proc.kill()
            return

    def _kill(self):
        if self.proc:
            with suppress(OSError):
                self.proc.kill()

    def _keep(self, cover):
        """Note next to the video what was made and why, so that nobody makes it twice."""
        about = cover.video.with_suffix(".json")
        with suppress(OSError, ValueError):
            facts = json.loads(about.read_text("utf-8"))
            facts["cover"] = {"file": cover.out.name, "sound_ms": self.shift, "check": cover.check(),
                              "plan": cover.plan(self.style)}
            atomic_write_json(about, facts)

    def _clean(self, cover):
        cover.shown = None
        with suppress(OSError):
            (self.folder / f"{cover.key}.preview.mp4").unlink()

    def tidy(self):
        """Previews from before a restart."""
        for old in [*self.folder.glob("*.preview.mp4"), *self.folder.glob("*.filter")]:
            with suppress(OSError):
                old.unlink()

    def catch_up(self, videos):
        """Finish what an earlier run of Third Hand could not."""
        for about in sorted(Path(videos).glob("*.json"), reverse=True)[:20]:
            with suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
                facts, video = json.loads(about.read_text("utf-8")), about.with_suffix(".mp4")
                if "cover" not in facts and facts["sound"]["file"] and video.exists() \
                        and time.time() - video.stat().st_mtime < 7 * 86400:
                    self.add(cover_key(video), video, facts, first=False)

    # --- What people see ---

    def view(self, key):
        cover = self.known.get(key)
        if not cover:
            return None
        text, check = "", ""
        if cover.state == "failed":
            text = WHY[cover.why]
        elif cover.state == "ready":
            check = cover.check()
            text = check or "Video ready"
        elif cover.state == "wait" and self.studio() is None:
            text = WHY["studio" if os.name == "nt" else "none"]
        elif cover.state == "wait" and self._guard():
            text = "The video goes on after this take" if self.recording() else "The video goes on when Live stops"
        else:
            text = f"Making the video, {cover.percent} %" if cover.percent else "Making the video"
        return {"key": key, "state": cover.state, "text": text, "preview": cover.round if cover.shown else 0,
                "style": self.style, "mix": cover.mix, "sound_ms": self.shift, "again": cover.why in ("space", "failed")}
