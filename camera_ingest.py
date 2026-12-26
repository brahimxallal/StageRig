"""How the pictures of the camera phone come to this PC, and what is in the file that they become.

There are two ways. Pieces: the phone films by itself and sends its file. Whip: the phone sends its picture live, and MediaMTX writes it down
here. camera.py doesn't have to know which one a film took: each has a name, begin(film), end(film, why) and close().
"""

import base64
import errno
import hashlib
import http.client
import json
import math
import os
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
import zipfile
from contextlib import suppress
from pathlib import Path

from library import file_hash, publish
from studio import WINDOWS, Stopped, _again, _close, _group
from studio_device import MB, Trouble, need

FPS = 30
PIECE = 2 * 1024 * 1024
FILM_LIMIT = 16 * 1000 ** 3  # More than fifty minutes at 40 Mbit/s. A camera that somebody forgot must not fill the disk.
# The official release of MediaMTX, https://github.com/bluenviron/mediamtx
MEDIAMTX = ("https://github.com/bluenviron/mediamtx/releases/download/v1.22.1/mediamtx_v1.22.1_windows_amd64.zip",
            "6e089bab90e6bc95ac1493665935c27c6f0c317df085785f14ed704c366b80a2", 29051060)
PROGRAM = "ea4990b3082ac4fef9c1aca21f4da1933de9ef1816412c71f9c79812ebed2c7e"  # mediamtx.exe in it
PARTS = "parts/cam"          # Where it writes, in the folder of the videos.
FIRST = 3.0                  # Seconds that the first picture of a film may take. It is a key frame, and one comes every two seconds.
LOST = 8.0                   # Seconds without a picture until a film is over. A phone that is back before goes on in the same one.
TAIL = .5                    # Seconds that a film goes on after its take, because the last pictures are still on their way then.
LATE = 3.0                   # So long at most, in a network that is slow at that moment.
MINUTE = 60.0                # A program that ends three times in this time is left alone until it is over.


def number(value, low, high, fallback=0.0):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return fallback
    return min(high, max(low, value))


def looks(value):
    """The looks at the clock that a phone sent, without what is none."""
    return [s for s in value or () if isinstance(s, list) and len(s) == 3
            and all(number(n, -1e15, 1e15, None) is not None for n in s)] if isinstance(value, list) else []


def fit_clock(samples):
    """Where the phone's clock stands on the PC's: (seconds at phone 0, seconds per phone second, how unsure).

    Each sample is (phone ms, PC seconds, ms for there and back). A trip over Wi-Fi can only be late, so the quickest
    one of every five seconds counts. A line through those takes out that two clocks never run equally fast.
    """
    best = {}
    for phone, pc, trip in samples:
        slot = int(phone // 5000)
        if trip >= 0 and (slot not in best or trip / 1000 < best[slot][2]):
            best[slot] = (phone / 1000, pc, trip / 1000)
    if not best:
        return None
    quickest = min(trip for _, _, trip in best.values())
    good = [s for s in best.values() if s[2] <= quickest * 3 + .004]
    middle = sum(s[0] for s in good) / len(good)
    rate, offset = 1.0, min(good, key=lambda s: s[2])
    offset = offset[1] - offset[0]
    if max(s[0] for s in good) - min(s[0] for s in good) >= 20:  # Quick ones before and after a film are enough.
        ahead = [s[1] - s[0] for s in good]
        mean = sum(ahead) / len(ahead)
        spread = sum((s[0] - middle) ** 2 for s in good)
        slope = sum((s[0] - middle) * (a - mean) for s, a in zip(good, ahead)) / spread
        if abs(slope) < .0005:
            rate, offset = 1 + slope, mean - slope * middle
    off = max(abs(offset + rate * s[0] - s[1]) for s in good)
    return offset, rate, max(quickest / 2, off)


NESTED = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"moof", b"traf", b"udta"}


def _boxes(file, end):
    """(kind, what is in it) for each of the outer boxes of an MP4 file that tell something. The pictures themselves are not read."""
    at = 0
    while at + 8 <= end:
        file.seek(at)
        size, kind, long = struct.unpack(">I4sQ", file.read(16).ljust(16, b"\0"))
        start = 8
        if size == 1:
            size, start = long, 16
        if size < start:
            return
        if kind in NESTED:
            file.seek(at + start)
            yield kind, file.read(min(size - start, 1 << 26))
        at += size


def _inner(data, at, end, deep=0):
    """(kind, where its content starts, where it ends) for each box in this one, and for those in them."""
    while at + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, at)
        if size < 8:
            return
        yield kind, at + 8, min(at + size, end)
        if kind in NESTED and deep < 5:
            yield from _inner(data, at + 8, min(at + size, end), deep + 1)
        at += size


def look_inside(path, fps=FPS):
    """What a film really holds. The phone only says what it meant to send. Only its pictures count, for it may have sound as well.

    first: where its first picture stands in the file. seconds: how long it lasts from there. pause: the longest time between two pictures.
    missing: how many it should have more at this rate. ntp: the wall clock of the phone at second 0, if the file tells it. whole: nobody
    writes on it any more.
    """
    found = {"width": 0, "height": 0, "frames": 0, "first": 0.0, "seconds": 0.0, "pause": 0.0, "missing": 0, "ntp": None, "whole": False}
    scale, shows, times = {}, set(), []
    track = at = each = 0
    with open(path, "rb") as file:
        for _, data in _boxes(file, os.fstat(file.fileno()).st_size):
            with suppress(struct.error):  # The end of a film that is still written may be half a box.
                for kind, start, _ in _inner(data, 0, len(data)):
                    if kind == b"mvhd":
                        found["whole"] = struct.unpack_from(">Q" if data[start] else ">I", data, start + (24 if data[start] else 16))[0] > 0
                    elif kind == b"mtxi":
                        found["ntp"] = struct.unpack_from(">q", data, start + 36)[0] / 1e9
                    elif kind == b"tkhd":
                        track = struct.unpack_from(">I", data, start + (20 if data[start] else 12))[0]
                    elif kind == b"mdhd":
                        scale[track] = struct.unpack_from(">I", data, start + (20 if data[start] else 12))[0]
                    elif kind == b"hdlr" and data[start + 8:start + 12] == b"vide":
                        shows.add(track)
                    elif kind == b"stsd" and track in shows:
                        found["width"], found["height"] = struct.unpack_from(">HH", data, start + 40)
                    elif kind == b"tfhd":
                        flags, track = struct.unpack_from(">II", data, start)
                        each = struct.unpack_from(">I", data, start + 8 + 8 * (flags & 1) + 2 * (flags & 2))[0] if flags & 8 else 0
                    elif kind == b"tfdt":
                        at = struct.unpack_from(">Q" if data[start] else ">I", data, start + 4)[0]
                    elif kind == b"trun" and track in shows and scale.get(track):
                        flags, count = struct.unpack_from(">II", data, start)
                        wide = bin(flags >> 8 & 15).count("1")  # For each picture how long it stands, how big, of what kind and how late it is.
                        numbers = struct.unpack_from(f">{count * wide}I", data, start + 8 + 4 * (flags & 1) + (flags & 4))
                        lasts = numbers[::wide] if flags & 0x100 else [each] * min(count, len(data))
                        late = numbers[wide - 1::wide] if flags & 0x800 else [0] * len(lasts)
                        for one, after in zip(lasts, late):
                            times.append((at + (after - (1 << 32) if after >> 31 else after)) / scale[track])
                            at += one
    if times:
        times.sort()
        gaps = [later - one for one, later in zip(times, times[1:])]
        holes = sum(max(0, round(gap * fps) - 1) for gap in gaps)
        seconds = times[-1] - times[0] + 1 / fps
        # A camera that runs a hair slower than it says leaves no holes, and one that gives a picture late has them all in the end.
        found.update(frames=len(times), first=times[0], seconds=seconds, pause=max(gaps, default=0.0),
                     missing=max(0, min(holes, round(seconds * fps) - len(times))))
    return found


class Pieces:
    """The phone films by itself and sends its file piece by piece, also long after the take. It keeps every piece until that is safe here,
    so a break in the network costs nothing."""

    name = "pieces"

    def __init__(self, camera):
        self.camera = camera

    def begin(self, film):
        """The phone hears of the film in its next answer, and says when the first picture is in it."""

    def end(self, film, why=""):
        """The phone hears of that as well, and what is left comes by itself. With a reason nothing more will come."""
        if why:
            self.camera.finish(film, why)

    def close(self):
        """Nothing runs here."""

    def piece(self, film, at, data, seconds, total):
        """Returns (size so far, reason it was not saved). None if this PC doesn't want the film any more."""
        camera = self.camera
        if film.size + len(data) > FILM_LIMIT:
            camera.end_early(film, "long")
            return None
        film.heard = time.monotonic()
        film.total = max(film.total, total)  # The phone knows it once it has stopped.
        try:
            size = film.write(at, data, number(seconds, 0, 86400))
        except OSError as e:
            camera.stuck = "full" if e.errno == errno.ENOSPC else "blocked"
            camera.log("camera-write", error=type(e).__name__)
            return film.size, camera.stuck
        camera.stuck = ""
        return size, ""

    def done(self, film, body):
        """The phone says that it has sent the whole film, and what it knows about it. False if something is missing here."""
        film.total, film.heard = int(number(body.get("size"), 0, FILM_LIMIT)), time.monotonic()
        if film.size != film.total:
            return False
        numbers = {k: number(body.get(k), 0, 1e9) for k in ("seconds", "width", "height", "frames", "pause")}
        film.seconds = numbers["seconds"]
        film.facts = {k: int(v) if k != "seconds" and k != "pause" else v for k, v in numbers.items()}
        film.facts.update(title=film.title, codec=str(body.get("codec", ""))[:10],
                          fps=number(body.get("fps"), 1, 1000, FPS), sharp=round(number(body.get("sharp"), 0, 1, 1.0), 2))
        film.start = number(body.get("began"), -1e15, 1e15)
        self.camera.line_up(film, looks(body.get("clock"))[:4000])
        return True


def _free():
    with socket.socket() as one:
        one.bind(("127.0.0.1", 0))
        return one.getsockname()[1]


def _basic(user, word):
    return "Basic " + base64.b64encode(f"{user}:{word}".encode()).decode()


def _mark(word):
    return "sha256:" + base64.b64encode(hashlib.sha256(word.encode()).digest()).decode()


class MediaMTX:
    """The program that takes a live picture and writes it down as it comes. Only this PC can talk to it: its two doors are on 127.0.0.1, with
    words that are new at every start. The picture itself comes over UDP, encrypted."""

    def __init__(self, command, home, port):
        self.command, self.home, self.port = command, Path(home), port
        self.process = self.group = None
        self.doors, self.words = (0, 0), ("", "")  # Of its API, and of what the phone asks.

    def start(self, folder, addresses):
        """True once it answers. addresses: those of this PC that a phone can reach."""
        conf = self.home / "mediamtx.yml"
        for buffer in (2 * MB, 2 * MB, 0):  # Again with other doors, and then without the buffer that a system may refuse.
            self.doors, self.words = (_free(), _free()), (secrets.token_urlsafe(24), secrets.token_urlsafe(24))
            try:
                self.home.mkdir(parents=True, exist_ok=True)
                conf.write_text(json.dumps(self._rules(buffer, addresses), indent=1), encoding="utf-8")  # JSON is YAML as well.
                with open(self.home / "mediamtx.log", "wb") as log:
                    self.process = subprocess.Popen([*self.command, str(conf)], cwd=folder, stdin=subprocess.DEVNULL, stdout=log,
                                                    stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError:
                return False
            self.group, end = _group(self.process, gentle=False), time.monotonic() + 5
            while self.alive() and time.monotonic() < end:
                try:
                    self.api("GET", "/v3/info")
                    return True
                except (OSError, http.client.HTTPException):
                    time.sleep(.02)
            self.stop()
        return False

    def _rules(self, buffer, addresses):
        api, whip = self.doors
        return {
            "logLevel": "info", "rtsp": False, "rtmp": False, "hls": False, "srt": False, "moq": False,
            "api": True, "apiAddress": f"127.0.0.1:{api}",
            "webrtc": True, "webrtcAddress": f"127.0.0.1:{whip}", "webrtcAllowOrigins": [], "webrtcLocalUDPAddress": f":{self.port}",
            "webrtcIPsFromInterfaces": False, "webrtcAdditionalHosts": list(addresses), "udpReadBufferSize": buffer,
            "authInternalUsers": [
                {"user": "app", "pass": _mark(self.words[0]), "ips": ["127.0.0.1"], "permissions": [{"action": "api"}]},
                {"user": "cam", "pass": _mark(self.words[1]), "ips": ["127.0.0.1"], "permissions": [{"action": "publish", "path": "cam"}]}],
            # A page that was loaded again gets in while its old connection still hangs. Who may film is decided in server.py. The folder is
            # named from where the program runs, because a % in the name of a user would count as a word of its own.
            "paths": {"cam": {"overridePublisher": True, "record": False, "recordFormat": "fmp4", "recordPath": "parts/%path/none-%s-%f",
                              "recordPartDuration": "200ms", "recordSegmentDuration": "24h", "recordDeleteAfter": "0s",
                              "useAbsoluteTimestamp": True}}}

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def stop(self):
        if self.alive():
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.group:
            _close(self.group)
            self.group = None

    def api(self, method, path, body=None):
        line = http.client.HTTPConnection("127.0.0.1", self.doors[0], timeout=3)
        try:
            line.request(method, path, None if body is None else json.dumps(body),
                         {"Authorization": _basic("app", self.words[0]), "Content-Type": "application/json"})
            answer = line.getresponse()
            data = answer.read()
        finally:
            line.close()
        if answer.status >= 300:
            raise OSError(f"MediaMTX says {answer.status}")
        return json.loads(data) if data else {}

    def live(self):
        """What really arrives, {} if nothing does. It knows the size from the first key frame on, about 2 s after the connection."""
        now = self.api("GET", "/v3/paths/get/cam")
        seen = next((track["codecProps"] for track in now.get("tracks2") or () if track["codec"] == "H264"), None)
        if not now.get("available") or not seen or not seen["width"]:
            return {}
        return {"width": seen["width"], "height": seen["height"], "session": now["source"]["id"], "bytes": now["inboundBytes"]}

    def record(self, name):
        """Write down what comes, from the next key frame on, in a file that begins with this name. Without a name that ends."""
        self.api("PATCH", "/v3/config/paths/patch/cam", {"record": True, "recordPath": f"parts/%path/{name}-%s-%f"} if name else {"record": False})

    def whip(self, method, word="", offer=None):
        """The phone's question and the answer: (status, what it says, the word that ends the connection). Nothing else of the phone goes on: the
        program would turn away the address of its page, and the cookie is ours."""
        line = http.client.HTTPConnection("127.0.0.1", self.doors[1], timeout=12)
        try:
            line.request(method, "/cam/whip" + (word and "/" + word), offer,
                         {"Content-Type": "application/sdp", "Authorization": _basic("cam", self.words[1])})
            answer = line.getresponse()
            return answer.status, answer.read(), answer.getheader("Location", "").rpartition("/")[2]
        finally:
            line.close()


class Whip:
    """The phone sends its picture live, and nothing is left to send after a take. MediaMTX has to be here for that, Windows has to let the
    picture in, and the network has to carry it. As long as one of these is missing films come in pieces, and nobody is bothered with it."""

    name = "whip"

    def __init__(self, camera, folder, tools, addresses, door, port, command=()):
        """tools: the Studio that fetches. addresses: those of this PC. door(program): whether phones get in to it. port: for the picture.
        command: what to run instead of the official program."""
        self.camera, self.folder, self.tools, self.addresses, self.door = camera, Path(folder), tools, addresses, door
        self.port, self.command, self.pause = port, list(command), 1.0
        self.program, self.given, self.starts, self.up = None, [], [], False
        self.over, self.caring = threading.Event(), None
        self.now = {}        # What arrives, and since when that has not changed.
        self.rolling = None  # The film that is written down.

    def rescue(self):
        """Films that were written when Third Hand stopped. The program ended with it, so their files are as far as they came."""
        for name in {file.name.partition("-")[0] for file in self._files("*")}:
            if name == "test":  # Only the window that is open now can show the film of a camera test.
                for file in self._files(name):
                    file.unlink(missing_ok=True)
            else:
                film = self.camera.films.get(name) or self.camera.adopt(name)
                film.way = self
                try:
                    self.keep(film, "restart")
                except OSError as error:  # Something holds the file, so it waits there for the next start.
                    self.camera.films.pop(name, None)
                    self.camera.log("camera-live-film", level="warn", error=type(error).__name__, flowId=name)

    def open(self):
        if WINDOWS or self.command:
            self.caring = threading.Thread(target=self._care, name="camera-live", daemon=True)
            self.caring.start()

    def close(self):
        """The player turned the camera off. A film that runs is kept."""
        film = self.rolling
        if film:
            self.end(film, "closed")
            film.thread.join(10)
        self.over.set()
        if self.caring:
            self.caring.join(10)

    # --- The program ---

    def _care(self):
        """Gets the program, starts it and looks after it. Whatever goes wrong here only means that films come in pieces."""
        wait = 0
        while not self.over.wait(wait):
            try:
                wait = self._step()
            except Stopped:
                break
            except Exception as error:
                self.camera.log("camera-live", level="warn", error=type(error).__name__, reason=getattr(error, "code", ""))
                wait = 60 * self.pause
        if self.program:
            self.program.stop()

    def _step(self):
        """Returns the seconds until the next one."""
        if not self.program:
            command = self._get()
            if not command:
                return 10 * self.pause
            self.program = MediaMTX(command, self.folder, self.port)
        addresses = list(self.addresses())
        if self.program.alive() and (addresses == self.given or self.rolling):
            self._look()
            return self.pause
        self.up, self.now = False, {}
        if self.program.alive():
            self.program.stop()  # It only learns new addresses when it starts.
        elif self.given:  # It has ended by itself.
            self.given = []
            self.camera.log("camera-live-program", level="warn", reason="It ended")
            self.camera.news()
        if self.tired():
            return self.pause
        if not self.door(self.program.command[0]):  # Before it runs, because Windows would ask by itself then.
            return 10 * self.pause
        self.starts.append(time.monotonic())
        self.up = self.program.start(self.camera.videos, addresses)
        self.given = addresses
        self.camera.log("camera-live-program", reason="started" if self.up else "It did not start")
        self.camera.news()
        return self.pause

    def _get(self):
        """How to start the program, once it is here and is the right one."""
        if self.command:
            return self.command
        exe = self.folder / "mediamtx.exe"
        if exe.is_file() and file_hash(exe) != PROGRAM:
            exe.unlink()
        if not exe.is_file():
            tools = self.tools()
            if not tools or self.camera.covers.guard():
                return None  # A download can disturb Live.
            need(self.folder.parent, 150 * MB)
            for folder in (self.folder, tools.downloads):
                folder.mkdir(parents=True, exist_ok=True)
            archive = tools._fetch(MEDIAMTX, self.over)
            part = exe.with_suffix(".part")
            with zipfile.ZipFile(archive) as inside:
                (self.folder / "LICENSE").write_bytes(inside.read("LICENSE"))
                part.write_bytes(inside.read("mediamtx.exe"))
            archive.unlink()
            if file_hash(part) != PROGRAM:
                part.unlink()
                raise Trouble("damaged")
            publish(part, exe)
            self.camera.log("camera-live-program", reason="fetched")
        return [str(exe)]

    def tired(self):
        """It ended three times in a minute, so one more start would not help."""
        self.starts = [at for at in self.starts if time.monotonic() - at < MINUTE]
        return len(self.starts) >= 3

    def ready(self):
        return self.up and self.program.alive() and not self.over.is_set()

    def _look(self):
        before, now = self.now, self.program.live() if self.program.alive() else {}
        same = now.get("session") == before.get("session")
        if now:
            now["at"] = before["at"] if same and now["bytes"] == before["bytes"] else time.monotonic()
        self.now = now
        if not same or (now.get("width"), now.get("height")) != (before.get("width"), before.get("height")):
            self.camera.news()

    def gets(self):
        """The size of the picture that arrives now, or nothing."""
        now = self.now
        return [now["width"], now["height"]] if now and self.ready() and time.monotonic() - now["at"] < 3 else None

    def sends(self, width, height):
        """Whether this picture arrives, upright or not."""
        return sorted(self.gets() or ()) == sorted((width, height))

    def post(self, offer):
        """The phone wants to send its picture. Returns like MediaMTX.whip()."""
        return self._ask("POST", "", offer)

    def leave(self, word):
        return self._ask("DELETE", word)

    def _ask(self, method, word, offer=None):
        if not self.ready():
            return 503, b"", ""
        try:
            return self.program.whip(method, word, offer)
        except (OSError, http.client.HTTPException) as error:
            self.camera.log("camera-live-ask", level="warn", error=type(error).__name__)
            return 503, b"", ""

    # --- A film ---

    def begin(self, film):
        film.over, film.ends = threading.Event(), ""
        film.thread = threading.Thread(target=self._film, args=(film, self.rolling), name="camera-live-film", daemon=True)
        self.rolling = film
        film.thread.start()

    def end(self, film, why=""):
        film.ends = film.ends or why
        film.over.set()

    def _film(self, film, before):
        """From the switch to the name of the file. Everything that waits for the program or the disk is done here."""
        camera, name, why, begun = self.camera, "test" if film.test else film.key, "", False
        if before:
            before.thread.join(10)  # The program writes one film at a time.
        try:
            begun = self._begin(film, name)
            if begun:
                camera.begun(film, camera.page)
                why = self._watch(film)
                if not why and not film.ends and film.state != "gone":
                    why = self._last(film, name)
        except (OSError, http.client.HTTPException) as error:
            camera.log("camera-live-film", level="warn", error=type(error).__name__, flowId=film.key)
            why = "broke"
        film.closed = time.time()
        with suppress(OSError, http.client.HTTPException):  # Then it has ended, and the file is as far as it came.
            self.program.record("")
        try:
            if begun and film.state != "gone":
                self.keep(film, film.ends or why)
            else:
                for _, file in self._whole(name):
                    _again(file.unlink)
                if not film.over.is_set():
                    camera.log("camera-live-film", level="warn", reason="No picture came, so the phone films in pieces", flowId=film.key)
                    camera.by_pieces(film)
        except (OSError, IndexError) as error:
            camera.log("camera-live-film", level="error", error=type(error).__name__, flowId=film.key)
            camera.finish(film, "error")
        if self.rolling is film:
            self.rolling = None

    def _files(self, name):
        return list(self.camera.videos.glob(f"{PARTS}/{name}-*.mp4"))

    def _whole(self, name):
        """What is in the files of a film, the longest first, once the program has let go of them. If it ended, they stay as they are."""
        end = time.monotonic() + 5
        while True:
            files = [(look_inside(file), file) for file in self._files(name)]
            if all(found["whole"] for found, _ in files) or time.monotonic() > end or not self.ready():
                return sorted(files, key=lambda one: one[0]["seconds"], reverse=True)
            time.sleep(.02)

    def _begin(self, film, name):
        """True once the first picture is in the file."""
        film.session, film.switched = self.program.live().get("session"), time.time()
        if not film.session:
            return False  # The connection has ended since the last look, and the phone can film by itself at once.
        self.program.record(name)
        end = time.monotonic() + FIRST
        while not film.over.wait(.05) and time.monotonic() < end:
            if any(look_inside(file)["frames"] for file in self._files(name)):
                film.seen = time.time()
                return True
        return False

    def _watch(self, film):
        """Until the take is over. Returns why the film ends before."""
        got, heard = -1, time.monotonic()
        while not film.over.wait(.25):
            now = self.program.live()
            if now.get("session") != film.session:
                return "broke"
            if now["bytes"] != got:
                got, heard = now["bytes"], time.monotonic()
            elif time.monotonic() - heard > LOST:
                return "broke"
            film.heard = time.monotonic()
            film.size = sum(file.stat().st_size for file in self._files("test" if film.test else film.key))
            if film.size > FILM_LIMIT:
                return "long"
        return ""

    def _last(self, film, name):
        """Waits for the last pictures of the take. Returns why the film ends before."""
        length, end = time.time() + TAIL - film.seen, time.monotonic() + LATE
        while True:
            late = length - max((look_inside(file)["seconds"] for file in self._files(name)), default=0)
            if late <= 0 or time.monotonic() > end or self.over.wait(min(TAIL, max(.1, late))):
                return "broke" if late > 1 else ""

    def keep(self, film, why):
        """The film gets out of the folder of the program, with what is known about it."""
        camera, files = self.camera, self._whole("test" if film.test else film.key)
        found, file = files[0]
        if found["frames"] and film.start is None and film.origin is not None and found["ntp"] is not None:
            film.start = (found["ntp"] + found["first"]) * 1000 - film.origin
        film.seconds, film.size = found["seconds"], file.stat().st_size
        film.facts = {"title": film.title, "codec": "avc", "fps": film.fps, "sharp": film.sharp, "width": found["width"], "height": found["height"]}
        camera.line_up(film, list(film.clock.values()))
        if film.seen and file.name > min(other.name for _, other in files):  # Nobody saw this one begin, but it went on until the end.
            film.facts.update(began=film.closed - film.seconds, unsure=.3, rate=1.0, steady=True)
        elif film.seen and not film.switched - .3 < film.facts.get("began", 0) <= film.seen:  # Between these two the first picture was taken.
            film.facts.update(began=film.seen - .3, unsure=.3, rate=1.0, steady=True)
        try:
            publish(file, film.part)
        except OSError:  # The film of a camera test can go to another disk.
            shutil.move(file, film.part)
        for _, rest in files[1:]:  # The program begins another file when the clock of the phone jumps.
            _again(rest.unlink)
        camera.finish(film, why or ("broke" if sum(one["seconds"] for one, _ in files[1:]) > 1 else ""))
