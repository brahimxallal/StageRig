"""The camera phone: a second phone that films every take and sends the video to this PC.

Browsers hand out a camera only to a secure page, so the camera page has an HTTPS port of its own. The pages for
playing stay as they are. Until somebody turns the camera on in the Third Hand window, nothing here opens a port,
starts a thread or writes a file.
"""

import json
import math
import os
import re
import secrets
import shutil
import threading
import time
from contextlib import suppress
from pathlib import Path

import cover
from camera_ingest import FPS, Pieces, fit_clock, look_inside, looks, number
from library import atomic_write_json, publish

POLL = 5.0          # Seconds a question of the phone waits for news.
SILENT = 8.0        # A phone that has said nothing for longer is out of reach.
PATIENCE = 600.0    # How long the PC waits for the rest of a video.
TEST_SECONDS = 300
# Bytes that must be free on the disk before filming. Five minutes at 40 Mbit/s are 1.5 GB, and so is each of the two copies to watch at
# once, one with Live's sound and one with the better one. The finished video and the sounds come on top.
ROOM = 5 * 1000 ** 3
AWAY = "Deleted takes"  # A folder next to the videos. Undo gets them back from there, and only the player empties it.

# What the player reads on the phone they play with, while the camera phone can't film. One sentence each.
TROUBLE = {
    "trying": "The camera phone tries out its camera.",
    "asking": "Tap Allow on the camera phone.",
    "denied": "Allow the camera on the camera phone, as its page shows.",
    "taken": "Close the app on the camera phone that uses the camera.",
    "old": "The camera phone needs iOS 16.4 or newer.",
    "hidden": "The camera phone is locked or shows another page, so open Third Hand on it again.",
    "broken": "The camera stopped working, so reload the page on the camera phone.",
    "away": "The camera phone does not answer, so open Third Hand on it, in the same network as the PC.",
    "full": f"The disk of the PC is almost full, so free {ROOM / 1e9:.0f} GB to film.",
    "blocked": "The PC may not save videos in the folder that the Third Hand window shows.",
}
CODECS = {"hevc": "HEVC", "avc": "H.264", "vp9": "VP9", "av1": "AV1"}
# Why a video is shorter than its take.
WHY = {
    "hidden": "The camera phone left the page.",
    "ended": "The phone took its camera away.",
    "memory": "The connection was too slow, and the phone ran out of room.",
    "error": "The phone could not go on filming.",
    "closed": "The page on the camera phone was closed.",
    "lost": "The camera phone did not come back.",
    "restart": "Third Hand was started again.",
    "long": "It was longer than the PC saves in one video.",
    "broke": "The connection to the camera phone broke off.",
}
GONE = {"hidden": "hidden", "taken": "ended", "broken": "ended", "denied": "ended"}  # What the phone says when its picture has ended.
# Why a phone does not film in 4K at 30 pictures a second.
LESS = {
    "camera": "This camera can't do 4K.",
    "phone": "The phone can't keep up in 4K.",
}


def _write_private(path, data):
    """Only the user of this PC can read it. Either the old or the new content is there, never half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".tmp")
    with open(part, "wb", opener=lambda p, f: os.open(p, f, 0o600)) as out:
        out.write(data)
    publish(part, path)


def _clock_text(seconds):
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def _size_text(size):
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{max(1, round(size / 1e6))} MB"


def _size_name(width, height):
    long, short = max(width, height), min(width, height)
    return "4K" if long >= 3840 and short >= 2160 else "Full HD" if long >= 1920 and short >= 1080 else ""


class Film:
    """One video on its way from the phone to this PC."""

    def __init__(self, key, part, title="", test=False, instead=None):
        self.key, self.part, self.title, self.test = key, Path(part), title or "", test
        self.instead = instead        # The film of the take that this one replaces.
        self.way = None               # How it comes here, see camera_ingest.py.
        self.before = None            # What was the last film until this one was made.
        self.take = 0                 # The number of its take in Live.
        self.rolled = time.time()
        self.lock = threading.Lock()  # For the file, so that writing never holds up the rest.
        self.state = "asked"          # asked, filming, sending, then done, short or gone
        self.adopted = False          # From before a restart of Third Hand.
        self.size = 0
        self.total = 0
        self.seconds = 0.0            # How much of the video is here.
        self.began = time.monotonic()
        self.cut = 0.0
        self.heard = time.monotonic()
        self.wall = time.time() - time.perf_counter()
        self.page = ""                # The page that makes it.
        self.path = None
        self.why = ""                 # Set if it is shorter than its take.
        self.sound = ""               # Live's sound of the take: "" (none wanted), wait, here or missing
        self.sound_file = None
        self.sound_facts = {}
        self.took = 0.0               # Seconds from the end of the take to the whole video.
        self.facts = {}
        self.start = None             # Its first picture on the phone's clock.
        self.origin = None            # What the wall clock of the phone said when that clock began, if the film comes live.
        self.clock = {}               # How the clocks of phone and PC compared while it was made.
        self.fps, self.sharp = FPS, 1.0
        self.switched = self.seen = 0.0  # Between these two its first picture was taken, if it comes live.
        self.closed = 0.0             # When the last one can have been.

    def write(self, at, data, seconds):
        """Add a piece if it is the next one. Returns the size so far, which tells the phone where to go on."""
        with self.lock:
            if self.state in ("done", "short", "gone") or at != self.size:
                return self.size
            self.part.parent.mkdir(parents=True, exist_ok=True)
            with open(self.part, "r+b" if self.part.exists() else "wb") as out:
                out.seek(at)
                try:
                    out.write(data)
                    out.flush()
                except OSError:
                    out.truncate(at)
                    raise
            self.size += len(data)
            self.seconds = max(self.seconds, seconds)
            return self.size


class Camera:
    """What the camera phone should do, what it says, and the videos it sends. server.py speaks HTTPS for it."""

    def __init__(self, folder, places, changed=lambda: None, started=lambda key: None,
                 log=lambda *a, **more: None, studio=lambda: None, recording=lambda: False, playing=lambda: False,
                 hardware=None):
        self.folder = Path(folder)
        self.places = [Path(p) for p in places]  # Where videos may go, best first.
        self.videos = self.places[0]
        self.changed, self.started, self.log = changed, started, log
        self.covers = cover.Covers(self.folder, studio, recording, self._made, log, playing, hardware)
        self.replaced = set()  # Films of takes that were recorded again.
        self._offered = None
        self.pieces, self.whip = Pieces(self), None  # server.py sets the second way.
        self.wary = False      # The last live film had a hole, so the next one comes in pieces.
        self.holes = 0         # How many of them had one since the page was opened.
        self.cond = threading.Condition()
        self.on = False
        self.code = ""
        self.error = ""        # Why it could not be turned on.
        # Goes up with every change the phone has to hear about, and never back when Third Hand starts again.
        self.number = int(time.time())
        self.page = self.phone = ""
        self.heard = -math.inf
        self.at = ""           # The address of this PC that it came to.
        self.told = {}         # What the phone said last.
        self.roll_key = None   # The film the phone should be making now.
        self.films = {}        # Films that are not complete yet, oldest first.
        self.shelf = {}        # The note next to the video of each take, by the number of the take.
        self.ended = {}        # The last films that are complete, by their keys.
        self.last = None       # The last film of a take, for its result.
        self.test = None
        self.stage = lambda: ""  # Where the take is: count_in, recording or nothing. server.py knows it.
        self.phase, self.since = "idle", time.monotonic()  # What the camera phone shows in big letters, and since when.
        self.stuck = ""        # "full" or "blocked" while videos can't be saved.
        self._room_checked = -math.inf
        self._disk = (-math.inf, "")
        self._shown = None

    # --- Turning on and off ---

    @staticmethod
    def was_on(folder):
        try:
            return json.loads(Path(folder, "camera.json").read_text("ascii")).get("on") is True
        except (OSError, ValueError, AttributeError):
            return False

    def open(self):
        """Get the code and the folder for the videos ready, and look at what was left."""
        try:
            saved = json.loads((self.folder / "camera.json").read_text("ascii"))
            self.covers.shift = int(number(saved.get("sound_ms"), -cover.FARTHEST, cover.FARTHEST))
            if saved.get("style") in cover.STYLES:
                self.covers.style = saved["style"]
            if re.fullmatch(r"[\w-]{24}", saved["code"]):
                self.code = saved["code"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        self.code = self.code or secrets.token_urlsafe(18)
        self._find_place()
        self._adopt()
        self._read_shelf()
        if self.whip:
            self.whip.rescue()
        self._go_on()
        self._check_room()
        self.on = True
        self._save()
        if self.whip:
            self.whip.open()

    def close(self):
        """The player turned the camera off."""
        with self.cond:
            self.on = False
            self._forget_phone()
        if self.whip:
            self.whip.close()
        self.covers.close()
        self._save()
        self.changed()

    def forget(self):
        """Every phone has to scan again."""
        with self.cond:
            self.code = secrets.token_urlsafe(18)
            self._forget_phone()
        self._save()
        self.changed()

    def _forget_phone(self):
        self.page = self.phone = ""
        self.heard = -math.inf
        self.told = {}
        self._news()

    def _save(self):
        _write_private(self.folder / "camera.json", json.dumps(
            {"on": self.on, "code": self.code, "sound_ms": self.covers.shift, "style": self.covers.style}).encode("ascii"))

    def _find_place(self):
        """Windows can keep unknown apps out of the Videos folder. Then the next place has to do."""
        for place in self.places:
            try:
                place.mkdir(parents=True, exist_ok=True)
                probe = place / "Third Hand.tmp"
                probe.write_bytes(b"")
                probe.unlink()
                self.videos = place
                return
            except OSError as e:
                self.log("camera-folder", error=type(e).__name__)
        self.stuck = "blocked"

    def _adopt(self):
        """Videos that were on their way when Third Hand stopped. The phone may still have the rest."""
        for note in sorted(self.videos.glob("*.part.json")):
            part = note.with_suffix("")
            try:
                about = json.loads(note.read_text("utf-8"))
                film = Film(str(about["key"]), part, str(about["title"]))
                film.size = part.stat().st_size if part.exists() else 0
                film.take, film.page = int(number(about.get("take"), 0, 1 << 31)), str(about.get("page", ""))
                film.rolled = number(about.get("rolled"), 0, 1e11, film.rolled)
                film.state, film.adopted, film.way = "sending", True, self.pieces
                film.seconds = number(about.get("seconds"), 0, 86400)
                sound = part.with_name(Path(str(about.get("sound") or "none")).name)
                if sound.suffix in cover.SOUNDS and sound.exists():
                    film.sound, film.sound_file, film.sound_facts = "here", sound, dict(about["sound_facts"])
                self.films[film.key] = film
            except (OSError, ValueError, KeyError, TypeError):
                note.unlink()

    def adopt(self, key):
        """A film that nothing here knows any more."""
        film = self.films[key] = Film(key, self.videos / f"{key}.part")
        film.state, film.adopted = "sending", True
        return film

    def _note(self, film):
        """A few words next to an unfinished video, for a start of Third Hand that knows nothing about it."""
        if not film.test:
            note = Path(str(film.part) + ".json")
            atomic_write_json(note, {
                "key": film.key, "title": film.title, "seconds": film.seconds, "take": film.take, "rolled": film.rolled,
                "sound": film.sound_file and film.sound_file.name, "sound_facts": film.sound_facts, "page": film.page})

    def _news(self):
        self.number += 1
        self.cond.notify_all()

    def news(self):
        """Something changed that the phone has to hear about."""
        with self.cond:
            self._news()

    # --- For the take ---

    def here(self):
        return self.on and time.monotonic() - self.heard < SILENT

    def expected(self):
        """A phone is set up to film. Someone who closed its page doesn't want a video."""
        return self.on and bool(self.page) and self.told.get("state") != "left"

    def trouble(self):
        """Why the phone can't film now, in the player's words. Empty if it can."""
        state = self.told.get("state", "")
        if not self.here():
            return TROUBLE["hidden" if state == "hidden" else "away"]
        return TROUBLE.get(state) or TROUBLE.get(self.stuck, "")

    def _check_room(self):
        """This asks the disk, which can take its time, so only tick() does it. Whoever asks for the trouble may hold a lock."""
        now = time.monotonic()
        if now - self._room_checked < 5:
            return
        self._room_checked = now
        try:
            free = shutil.disk_usage(self.videos).free
        except OSError:
            return  # It can still be made, and writing says what is wrong.
        if free < ROOM:
            self.stuck = "full"
        elif not self.films:  # Otherwise the next piece of a video shows whether it can be saved again.
            self.stuck = ""

    def _quality(self):
        """What the phone films in, and why it is less than 4K at 30 pictures a second if it is."""
        width, height, fps = (self.told.get(k, 0) for k in ("width", "height", "fps"))
        if not width:
            return "", ""
        name = _size_name(width, height)
        size = f"{width} × {height}"
        why = LESS.get(self.told["limit"]) or ("" if name == "4K" else LESS["camera"])
        if fps < FPS - 2:
            why = why or f"The camera gives only {fps} pictures a second. More light can help."
        return f"{name} ({size})" if name else size, why

    def _disk_text(self):
        """How much the videos take, because Third Hand never deletes one."""
        now = time.monotonic()
        if now - self._disk[0] > 30:
            text = ""
            with suppress(OSError):
                taken = sum(f.stat().st_size for f in self.videos.rglob("*") if f.is_file())
                free = shutil.disk_usage(self.videos).free
                text = f"{_size_text(free)} are free there."
                if taken:
                    text = f"They take {_size_text(taken)}, and {_size_text(free)} are free. Third Hand never deletes one."
            self._disk = now, text
        return self._disk[1]

    def roll(self, title="", test=False, instead=None):
        """Ask the phone to film. It answers through started(key) once its first picture is in the video."""
        with self.cond:
            if self.roll_key:
                self._cut(self.roll_key, True)
            key = secrets.token_hex(8)
            folder = self.folder if test else self.videos
            film = Film(key, folder / ("test.part" if test else f"{key}.part"), title, test, instead)
            if test:
                for old in (film.part, film.part.with_suffix(".mp4")):
                    old.unlink(missing_ok=True)
                self.test = film
            else:
                film.before, self.last = self.last, film
                if film.before:
                    film.before.before = None
            film.way = self.whip if self._live() else self.pieces
            film.fps = min(FPS, self.told.get("fps") or FPS)
            self.films[key] = film
            self.roll_key = key
            self._news()
        film.way.begin(film)
        self.changed()
        return key

    # --- The two ways of a film ---

    def _way(self):
        """The one of the film that runs, or the one that the phone may use for the next."""
        film = self.films.get(self.roll_key)
        return film.way.name if film else "whip" if self.whip and self.whip.ready() and not self.wary else "pieces"

    def _live(self):
        """Whether the next film comes live: phone and PC both see its picture arrive in its size."""
        return (self._way() == "whip" and self.told.get("way") == "whip"
                and self.whip.sends(self.told["width"], self.told["height"]))

    def by_pieces(self, film):
        """Nothing of a live film arrived, so the phone makes it by itself. Whoever waits for its first picture doesn't hear of that."""
        with self.cond:
            if film.state == "asked":
                film.way = self.pieces
                self._judge(film, True)
                self._news()

    def _judge(self, film, hole=False):
        """After a hole in a live film the next one comes in pieces. When that went well live has another chance, but only one."""
        facts = film.facts
        if film.way is self.whip:
            hole = film.why == "broke" or facts.get("pause", 0) > .5 or facts.get("missing", 0) > .03 * facts.get("frames", 0)
        if hole:
            self.wary, self.holes = True, self.holes + 1
            self.log("camera-hole", reason=film.why or "Pictures are missing", flowId=film.key)
        elif film.way is self.pieces and film.state == "done":
            self.wary = self.holes > 1

    def cut(self, key, keep=True):
        """The take is over. Without keep nothing of the video stays."""
        with self.cond:
            self._cut(key, keep)
        self.changed()

    def _cut(self, key, keep):
        if self.roll_key == key:
            self.roll_key = None
        film = self.films.get(key)
        if film:
            film.cut = film.heard = time.monotonic()
            if keep and film.state != "asked":
                film.state = "sending"
            else:
                self._drop(film)
            film.way.end(film)
        film = self.ended.get(key)
        if film and not keep:  # It ended before its Redo was cancelled, so the video of the take before counts again.
            self.replaced.discard(film.instead)
            if self.last is film:
                self.last = film.before
        self._news()

    def _drop(self, film):
        with film.lock:
            film.state = "gone"
            self.films.pop(film.key, None)
            if self.last is film:
                self.last = film.before  # A Redo that was cancelled leaves the video of the take before.
            for path in (film.part, Path(str(film.part) + ".json"), film.sound_file or film.part):
                try:
                    path.unlink()
                except OSError:
                    pass

    def tick(self):
        """Once a second."""
        self._check_room()
        now = time.monotonic()
        test = self.test
        if test and test.key == self.roll_key and now - test.began > TEST_SECONDS:
            self.cut(test.key)
        for film in list(self.films.values()):
            if film.state == "sending" and now - film.heard > PATIENCE:
                film.way.end(film, "lost")
        view = self.view()
        if view != self._shown:
            self._shown = view
            self.changed()

    def busy(self):
        return bool(self.films) or any(f.sound == "wait" for f in list(self.ended.values())) or self.covers.busy()

    def _go_on(self):
        """After a start: finish the videos that are left, and show the last take until the player has seen its video."""
        for film in list(self.films.values()):
            if not film.size and time.time() - film.rolled > cover.DAY:
                self._drop(film)  # Not one piece of it came, and its phone has forgotten it.
        self.covers.keep_tidy(self.videos, lambda: list(self.films))
        rolled, take = self.covers.catch_up(self.videos)
        film = max([*self.films.values(), *self.ended.values()], key=lambda one: one.rolled, default=None)
        if film and film.rolled > rolled:
            self.last = film
        elif take:
            self.show_take(take)

    def move_sound(self, by):
        """Make the last video again with its sound earlier or later. Without a change it is just made again."""
        if self.last:
            self.covers.move_sound(self.last.key, by)
            self._save()

    def choose_edit(self, style, mix):
        """Make the last video again in another style. The next takes get the same one."""
        self.covers.choose(self.last and self.last.key, style, mix)
        self._save()

    def choose_sound(self, sound):
        """The last video gets this one of its two sounds, and so do the next ones."""
        self.covers.choose_sound(self.last and self.last.key, sound)

    # --- Where the take is, for the big letters on the camera phone ---

    def _follow(self):
        """The rig asks for view() after every change in Live, so the phone hears of a new phase at once and doesn't have to guess its time."""
        with self.cond:
            phase = self._phase()
            if phase != self.phase:
                self.phase, self.since = phase, time.monotonic()
                self._news()

    def _phase(self):
        """Only what this phone films counts. A take without the camera is none of its business, and the film of another phone neither."""
        film, last = self.films.get(self.roll_key), self.last
        if film and film.test:
            return "recording" if film.state == "filming" else "ready"
        if film:  # Until Live records it counts in, or it is about to.
            return "recording" if self.stage() == "recording" else "count_in"
        coming = [film for film in self.films.values() if film.page == self.page]
        if any(film.way is self.pieces for film in coming):
            return "uploading"
        if any(not film.test for film in coming) or self.covers.progress() or last and last.sound == "wait":
            return "editing"
        if not self.expected() or self.trouble():
            return "idle"
        made = last and self.covers.known.get(last.key)
        return "saved" if last and last.path and last.page == self.page and not (made and made.state == "failed") else "ready"

    # --- The videos of older takes ---

    def _shelve(self, take, about):
        if take:
            self.shelf[take] = about

    def _read_shelf(self):
        """Which video belongs to which take. The file next to each video says it."""
        self.shelf = {}
        for folder in (self.videos, self.videos / AWAY):
            for about in folder.glob("*.json"):
                with suppress(OSError, ValueError, TypeError, AttributeError):
                    about.with_suffix(".mp4").stat()  # The video itself may have been deleted by hand.
                    self._shelve(int(json.loads(about.read_text("utf-8")).get("take") or 0), about)

    def belongs(self, key, take):
        film = self._film(key)
        if film:
            film.take = take

    def has_video(self, take):
        return take in self.shelf or any(f.take == take and f.state != "asked" for f in list(self.films.values()))

    def show_take(self, take):
        """An older take is open again, so its video is the one to watch and to edit. Returns its film."""
        film = next((f for f in [*self.films.values(), *self.ended.values()] if f.take == take and not f.test), None)
        about = self.shelf.get(take)
        with suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
            if about and (film is None or film.path and not self.covers.watch(film.key)):
                facts, video = json.loads(about.read_text("utf-8")), about.with_suffix(".mp4")
                size, seconds = video.stat().st_size, facts["seconds"]  # Somebody may have deleted the video by hand.
                if film is None:
                    film = Film(cover.key_of(video, facts), video, facts.get("title", ""))
                    film.state, film.path, film.take = "done", video, take
                    film.size, film.seconds, film.facts = size, seconds, facts
                    film.sound = "here" if (facts.get("sound") or {}).get("file") else ""
                    self.ended[film.key] = film
                self.covers.add(film.key, video, facts)
        self.last = film
        if not film:
            self.shelf.pop(take, None)  # Nothing to watch, so the list offers Play again.
        if film:
            self.replaced.discard(film.key)
        self.changed()
        return film and film.key

    def put_away(self, take, away):
        """Move the files of a deleted take into a folder of their own, or back. True once that is done."""
        about = self.shelf.get(take)
        if any(f.take == take for f in [*self.films.values(), *(f for f in list(self.ended.values()) if f.sound == "wait")]):
            return False  # Still on its way.
        if about is None:
            return True
        # A move that was held up has left files on both sides.
        here, target = (self.videos, self.videos / AWAY) if away else (self.videos / AWAY, self.videos)
        note = here / about.name
        files = [file for file in (note.with_suffix(".mp4"), note.with_name(about.stem + " cover.mp4"), note.with_name(about.stem + " master.wav"),
                                   *(note.with_suffix(end) for end in cover.SOUNDS), note) if file.exists()]
        if not files:
            return True
        keys = [key for key, made in list(self.covers.known.items()) if made.video.with_suffix(".json") == note]
        if away and any(not self.covers.forget(key) for key in keys):
            return False
        try:
            target.mkdir(exist_ok=True)
            for file in files:  # The note goes last.
                file.replace(target / file.name)
        except OSError as e:
            self.log("camera-away", error=type(e).__name__)
            return False  # Windows doesn't move a video that a phone is still watching.
        self.shelf[take] = target / about.name
        for key in [f.key for f in list(self.ended.values()) if f.take == take]:
            del self.ended[key]
        if self.last and self.last.take == take:
            self.last = None
        self.changed()
        return True

    # --- The finished videos, for the phone they are posted from ---

    def finished(self):
        """The finished videos of the last takes, newest first, and whether one is on its way."""
        videos = []
        for made in sorted(list(self.covers.done.values()), key=lambda one: one.taken, reverse=True):
            with suppress(OSError):
                if made.key not in self.replaced and len(videos) < 5:
                    file = made.out.stat()
                    videos.append({"key": made.key, "version": str(file.st_mtime_ns), "name": made.out.name,
                                   "size": file.st_size})
        return {"videos": videos, "making": self.covers.progress()}

    def _made(self):
        """A finished video got further. The phone hears of every step, and with its next question of the percent."""
        now = self.finished()
        offered = now["videos"], now["making"] and now["making"]["step"]
        with self.cond:
            if offered != self._offered:
                self._offered = offered
                self._news()
        self.changed()

    # --- Live's sound of the take ---

    def _film(self, key):
        return self.films.get(key) or self.ended.get(key)

    def wants_sound(self, key):
        """The take is over, and Live is asked where its sound is."""
        film = self._film(key)
        if film:
            film.sound = "wait"
            self.changed()

    def no_sound(self, key, why):
        film = self._film(key)
        if film and film.sound != "here":
            film.sound, film.sound_facts = "missing", {"why": why}
            self._save_facts(film)
            self.changed()

    def take_sound(self, key, report, ahead, have, lines=lambda: None):
        """Get the file that Live recorded, without holding anybody up. have() tells Live that it is safe here.

        lines() has the bar lines of a song whose bars are not those of Live.
        """
        film = self._film(key)
        if film:
            threading.Thread(target=self._fetch, args=(film, report, ahead, have, lines), name="take-sound", daemon=True).start()

    def _fetch(self, film, report, ahead, have, lines):
        again = film.sound == "here"  # Live has played the take once more. The times in the report are still those of the film.
        try:
            facts = cover.line_up(dict(report, lines=lines()), ahead)
            facts["began"] += film.wall
        except (ValueError, KeyError, TypeError, OverflowError, ZeroDivisionError) as e:
            self.log("take-sound-place", error=type(e).__name__)
            facts = {}  # The sound is still worth having.
        if again and not facts:
            self.covers.keep_sound(film.key, "Live did not say where the take is in the new one.")
            have()
            return
        name = f"{film.key}.again-{secrets.token_hex(3)}" if again else film.key  # The old one stays until the new one is good.
        for wait in (.3, 1, 2, 4, 0):
            try:
                file = cover.copy_sound(report, film.part.with_name(name + ".sound"))
                break
            except (OSError, KeyError) as e:
                self.log("take-sound-copy", error=type(e).__name__)
                if not wait:
                    self.no_sound(film.key, "It is still in Live, on the track Third Hand sound.")
                    if again:
                        self.covers.keep_sound(film.key, "The new one is still in Live, on the track Third Hand sound.")
                    return
                time.sleep(wait)
        if report.get("stems"):
            self.covers.coming.add(film.key)
        gone = False
        if again:
            if film.path and film.key not in self.covers.known:  # The player has opened another take.
                with suppress(OSError, ValueError):
                    self.covers.add(film.key, film.path, json.loads(film.path.with_suffix(".json").read_text("utf-8")), first=film is self.last)
            self.covers.hear_again(film.key, file, facts)
        else:
            with film.lock:
                gone = film.state == "gone" or film.state == "short" and not film.path  # It ended without a picture.
                if gone:
                    file.unlink(missing_ok=True)
                else:
                    film.sound, film.sound_file, film.sound_facts = "here", file, facts
                    if film.key in self.films:
                        self._note_quietly(film)
            if not gone:
                self._save_facts(film)
        self.changed()
        self._fetch_parts(film, report, facts, gone)
        have()

    def _fetch_parts(self, film, report, facts, gone):
        """The single sounds make the video better, but nobody has to wait for them. So Live comes first."""
        if not report.get("stems"):
            return
        parts = []
        try:
            while not gone and self.covers.guard() and not self.covers.over.wait(.5):
                pass
            if not gone and film.state != "gone" and not self.covers.over.is_set():
                parts = cover.copy_parts(report, self.folder, film.key)
        except Exception as e:
            self.log("take-sound-parts", level="warn", error=type(e).__name__, reason="The video gets the whole mix as it is")
        self.covers.add_parts(film.key, facts, parts)
        with film.lock:
            if film.key in self.films:
                self._note_quietly(film)

    def _save_facts(self, film):
        """Put sound and facts next to the video, whichever of them comes last."""
        with film.lock:
            if film.state not in ("done", "short") or film.test or not film.path or film.path.suffix != ".mp4":
                return
            facts = dict(film.facts, key=film.key, seconds=film.seconds, whole=not film.why, take=film.take, rolled=film.rolled)
            try:
                if film.sound_file and film.sound_file.stem != film.path.stem:
                    film.sound_file = cover.move(film.sound_file, film.path.with_suffix(film.sound_file.suffix))
                if film.sound in ("here", "missing"):
                    if film.sound_file:
                        film.sound_facts["file"] = film.sound_file.name
                    facts["sound"] = film.sound_facts
                with self.covers.writing:
                    atomic_write_json(film.path.with_suffix(".json"), facts)
                self._shelve(film.take, film.path.with_suffix(".json"))
            except OSError as e:
                self.log("camera-facts", error=type(e).__name__)
        if film.sound == "here":
            # One that arrives late must not push aside the video of a newer take.
            self.covers.add(film.key, film.path, facts, first=self.last is None or film is self.last)

    # --- What the phone says ---

    def talk(self, body, at=""):
        """The phone tells how it is, and gets what it should do. With "wait" the answer comes when there is news. at: the
        address of this PC that it came to."""
        page, phone = (str(body.get(k, ""))[:40] for k in ("page", "phone"))
        closed = None
        with self.cond:
            if page and (body.get("hello") is True or not self.page):  # Or Third Hand was started again.
                rolling = self.films.get(self.roll_key)
                if rolling and phone != self.phone and rolling.state == "filming" and self.here():
                    return {"elsewhere": True, "filming": True}
                if phone == self.phone and page != self.page:
                    # The page was loaded again, and what the old one had not sent is gone.
                    closed = [f for f in self.films.values() if f.state != "asked" and not f.adopted]
                if page != self.page:
                    self.wary, self.holes, self.told = False, 0, {}
                self.page, self.phone = page, phone
                self.log("camera-phone")
                self._news()
            elif not page or page != self.page:
                return {"elsewhere": True}
            if body.get("state") == "left":
                closed = [f for f in self.films.values() if f.page == page]
            self.heard, self.at = time.monotonic(), at
            if "state" in body and self.told.get("state") != "left":  # A browser hides a page after it has closed it, and tells that too.
                self.told = {
                    "state": str(body["state"])[:20], "browser": str(body.get("browser", ""))[:200],
                    "width": int(number(body.get("width"), 0, 10000)),
                    "height": int(number(body.get("height"), 0, 10000)),
                    "fps": round(number(body.get("fps"), 0, 1000)), "codec": str(body.get("codec", ""))[:10],
                    "limit": str(body.get("limit", ""))[:10], "way": str(body.get("way", ""))[:10]}
            if "save" in body:
                self.log("camera-save", how=str(body["save"])[:40])
            self._note_clock(body.get("film"))
            film = self.films.get(str(body.get("rolling", "")))
            if self.whip and self.whip.rolling and self.told.get("state") in GONE and self.whip.rolling.page == page:
                self.whip.end(self.whip.rolling, GONE[self.told["state"]])  # A phone that films by itself says so with its film.
        for one in closed or ():
            one.way.end(one, "closed")
        if film and film.way is self.pieces:
            self.begun(film, page)
        self._follow()
        self.changed()
        if body.get("wait") is True:
            until = time.monotonic() + POLL
            with self.cond:
                while self.number == body.get("seen") and page == self.page and time.monotonic() < until:
                    self.cond.wait(max(0.0, until - time.monotonic()))
                if page != self.page:
                    return {"elsewhere": True}
        with self.cond:
            answer = {"seen": self.number, "roll": self.roll_key, "films": list(self.films), "way": self._way(),
                      "gets": self.whip and self.whip.gets(), "phase": self.phase, "since": round(time.monotonic() - self.since, 1),
                      "wrong": TROUBLE.get(self.stuck, ""), **self.finished()}
        if self.phase == "editing":  # Before anything else the video gets the sound of Live.
            now = answer["making"] or {}
            answer["making"] = {"step": now.get("step") or "audio", "percent": now.get("percent", 0)}
        return answer

    def begun(self, film, page):
        """Its first picture is in the video, so the take may start."""
        with self.cond:
            if film.state != "asked":
                return
            film.state, film.page = "filming", page
            self._news()
        self._note_quietly(film)
        if not film.test:
            self.started(film.key)
        self.changed()

    def _note_clock(self, said):
        """While it films, the phone tells its clock now and then. So a video whose phone dies still fits the sound."""
        film = isinstance(said, dict) and self.films.get(str(said.get("key", "")))
        if not film:
            return
        film.start = number(said.get("began"), -1e15, 1e15, film.start)
        film.origin = number(said.get("origin"), 0, 1e15, film.origin)
        film.sharp = round(number(said.get("sharp"), 0, 1, film.sharp), 2)
        film.clock.update((s[0], s) for s in looks(said.get("clock"))[-20:] if len(film.clock) < 5000)

    def line_up(self, film, samples):
        clock = fit_clock(samples) if film.start is not None else None
        if clock:
            offset, rate, unsure = clock
            jumped = abs(time.time() - time.perf_counter() - film.wall)
            film.facts.update(began=offset + rate * film.start / 1000 + film.wall, unsure=round(unsure, 4), rate=rate,
                              steady=jumped < .01)

    def _note_quietly(self, film):
        try:
            film.part.parent.mkdir(parents=True, exist_ok=True)
            self._note(film)
        except OSError as e:
            self.log("camera-note", error=type(e).__name__)

    def piece(self, key, at, data, seconds=0, total=0):
        """Add a piece of a film. Returns (size so far, reason it was not saved). None if this PC doesn't want the film any more."""
        if key == "trial":
            return 0, ""  # The phone only looks how fast its way to this PC is.
        film = self.films.get(key)
        if not film:
            return None
        return self.pieces.piece(film, at, data, seconds, total)

    def end_early(self, film, why):
        """The film ends here, whatever the take does."""
        film.cut = film.cut or time.monotonic()
        film.way.end(film, why)

    def done(self, body):
        """The phone has sent a whole film. Returns like piece()."""
        key = str(body.get("key", ""))
        film = self.films.get(key)
        if not film:
            return (0, "") if key in self.ended else None
        if not self.pieces.done(film, body):
            return film.size, "more"
        why = str(body.get("why", ""))
        self.finish(film, why if why in WHY else "restart" if film.adopted and not film.cut else "")
        return film.size, ""

    # --- The finished file ---

    def finish(self, film, why=""):
        """Give a video its name. With a reason it is shorter than its take."""
        with film.lock:
            if film.key not in self.films or film.state in ("done", "short", "gone"):
                return
            if film.size and film.seconds:
                try:
                    film.path = film.part.with_suffix(".mp4") if film.test else self._free_name(film.title)
                    os.replace(film.part, film.path)
                    if not film.test:
                        Path(str(film.part) + ".json").unlink(missing_ok=True)
                except OSError as e:
                    self.log("camera-name", error=type(e).__name__)
                    film.path = film.path if film.path and film.path.exists() else film.part
                film.state = "short" if why else "done"
                self.replaced.add(film.instead)
            else:
                film.state = "short"
                why = why or "error"
                for path in (film.part, Path(str(film.part) + ".json"), film.sound_file):  # Nobody watches a film without a picture.
                    if path:
                        with suppress(OSError):
                            path.unlink()
                film.sound_file = None
            film.why = why
            self._count(film)
            if "began" not in film.facts:
                self.line_up(film, list(film.clock.values()))
            film.facts["way"] = film.way.name
            film.took = time.monotonic() - (film.cut or time.monotonic())
        self._judge(film)
        self._save_facts(film)
        with self.cond:
            if self.roll_key == film.key:  # It ended before its take.
                self.roll_key = None
            self.films.pop(film.key, None)
            self.ended[film.key] = film
            for old in list(self.ended)[:-20]:
                del self.ended[old]
            self._news()
        self.log("camera-film", state=film.state, why=why, seconds=round(film.seconds, 1), size=film.size)
        self.changed()

    def _count(self, film):
        """The file itself knows best what is in it."""
        facts = film.facts
        try:
            inside = look_inside(film.path, min(FPS, facts.get("fps", FPS)))
        except (OSError, TypeError):
            return
        if inside["frames"] and inside["width"]:
            sides = sorted((inside["width"], inside["height"]))
            if facts.get("width", 1) >= facts.get("height", 0):  # Else the video is upright, and its file says so elsewhere.
                sides.reverse()
            film.seconds = facts["seconds"] = inside["seconds"]
            facts.update(width=sides[0], height=sides[1], frames=inside["frames"], missing=inside["missing"], pause=inside["pause"])

    def _free_name(self, title):
        words = " ".join(re.sub(r'[\x00-\x1f\x7f\\/:*?"<>|]+', " ", title).split()).strip(" .")[:80] or "Take"
        name = time.strftime("%Y-%m-%d %H-%M ") + words
        path, n = self.videos / f"{name}.mp4", 2
        while path.exists() or (self.videos / AWAY / path.name).exists():  # Undo brings that one back.
            path, n = self.videos / f"{name} {n}.mp4", n + 1
        return path

    # --- What people see ---

    def _format(self):
        """What the phone films in, as short as a button needs it: 4K 30. Empty as long as no phone has said it."""
        width, height, fps = (self.told.get(k, 0) for k in ("width", "height", "fps"))
        return f"{_size_name(width, height) or f'{min(width, height)}p'} {fps}" if width else ""

    def view(self):
        """For the phones of the player: whether the camera can film, and what became of the last video. None if it is off."""
        if not self.on:
            return None
        if self.cond.acquire(blocking=False):  # Who asks may hold the lock of the rig, and this one can be held while a file is deleted.
            try:
                self._follow()
            finally:
                self.cond.release()
        trouble = self.trouble() if self.expected() else ""  # Nobody wants to read of a phone that was never there.
        less = self._quality()[1] if self.expected() else ""
        return {"ready": self.expected() and not trouble, "here": self.expected() and self.here(), "text": trouble or less and "Camera ready. " + less,
                "format": self._format(),
                "film": self._film_text(self.last) if self.last else "",
                "state": self.last.state if self.last else "", "take": self.last.take if self.last else 0,
                "cover": self.covers.view(self.last.key) if self.last else None}

    def _film_text(self, film):
        away, live = not self.here(), film.way is self.whip
        if film.state == "asked":
            return "Starting the camera"
        if film.state == "filming":
            return "Filming" if not away else "The camera phone is out of reach, so its picture may be missing." if live else \
                "The camera phone is out of reach. It films on and sends the video later."
        if film.state == "sending":
            if self.stuck:
                return "The PC can't save the video. Free some space on its disk, and the rest comes by itself."
            if away:
                return "The camera phone is out of reach. The rest of the video comes when it is back."
            share = f", {min(99, 100 * film.size // film.total)} %" if film.total else ""
            return "Saving the video" + share
        if film.size:
            made = self.covers.view(film.key)
            if made:
                return " ".join(([f"The video ends at {_clock_text(film.seconds)}. {WHY[film.why]}"] if film.why else [])
                                + [made["text"]])
            text = f"The video ends at {_clock_text(film.seconds)}. {WHY[film.why]}" if film.why else "Video saved"
            if film.sound == "missing":
                text += f"{'' if film.why else ', but without the sound of Live.'} {film.sound_facts['why']}"
            return "Saving the sound" if film.sound == "wait" and not film.why else text
        return f"No video of this take. {WHY[film.why]}"

    def window(self):
        """For the Third Hand window on the PC."""
        out = {"on": self.on, "error": self.error, "here": self.here(), "text": "", "test": None, "ready": False}
        if not self.on:
            return out
        out["ready"] = self.expected() and not self.trouble()
        out["text"] = "Ready to film." if out["ready"] else self.trouble() if self.expected() else \
            "Scan the code with the phone that will film."
        out["folder"] = str(self.videos)
        out["note"] = "" if self.covers.studio() else cover.NEEDS
        out["disk"] = self._disk_text()
        size, why = self._quality()
        if size and out["here"]:
            out["picture"] = f"It films in {size} at {self.told['fps']} pictures a second.{why and ' ' + why}"
        if self.test and self.test.state != "gone":
            out["test"] = self._test_view(self.test)
        return out

    def _test_view(self, film):
        if film.state == "asked":
            return {"state": "running", "lines": ["Starting the camera"]}
        if film.state == "filming":
            return {"state": "running", "lines": [
                f"Filming, {_clock_text(time.monotonic() - film.began)}. {_size_text(film.size)} are here.",
                f"It stops by itself after {TEST_SECONDS // 60} minutes. That is the best test. You can stop earlier."]}
        if film.state == "sending":
            return {"state": "sending", "lines": [self._film_text(film)]}
        facts = film.facts
        lines = ["The whole video arrived." if film.state == "done" else self._film_text(film)]
        lines += ["It came live."] if facts.get("way") == "whip" else ["It came in pieces."]
        if "seconds" in facts:
            frames, seconds, missing = facts["frames"], max(.1, facts["seconds"]), facts.get("missing", 0)
            name = _size_name(facts["width"], facts["height"])
            less = self._quality()[1]
            lines += [
                f"Length {_clock_text(seconds)}, {_size_text(film.size)}, ready {max(0, film.took):.0f} s after the stop.",
                f"Picture {facts['width']} × {facts['height']}{name and f' ({name})'}, {frames / seconds:.1f} pictures a second, "
                f"{CODECS.get(facts['codec'], facts['codec'])}.",
                *([less] if less else []),
                f"{missing} of {frames + missing} pictures are missing. The longest pause was {facts['pause']:.2f} s."
                if missing else "No picture is missing.",
                f"The clocks of phone and PC agree to {facts['unsure'] * 1000:.0f} ms." if "unsure" in facts
                else "The clocks of phone and PC could not be compared."]
            if missing > frames / 50:
                lines.append("Pictures got lost on the way. The next video comes in pieces, which loses none." if facts["way"] == "whip" else
                             "The phone could not keep up. Let it cool down and switch off Low Power Mode, then test again.")
            if facts["sharp"] < .9:
                lines.append(f"The connection was too slow, so the video has {100 * facts['sharp']:.0f} % of the best quality. "
                             "Put the phone nearer to the router, or use its 5 GHz network.")
        browser = self.told.get("browser", "")
        # Safari no longer tells the version of iOS, but its own number is the same.
        phone = re.search(r"(Android) (\d+)|Version/([\d.]+).*(Safari)", browser)
        if phone:
            lines.append(f"Phone: {phone[1] or phone[4]} {phone[2] or phone[3]}.")
        return {"state": film.state, "lines": lines, "video": bool(film.path)}
