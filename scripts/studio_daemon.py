"""The song worker: one JSON question per line on stdin, answers and progress on stdout.

A thread reads stdin, so ping, cancel and pace work while a job runs. A job runs in a thread of its own and asks
`step` often whether it may go on. Signed stream addresses, paths and exception texts never leave this process.
"""

import concurrent.futures
from contextlib import suppress
import errno
import json
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
import urllib.request
import wave

# The embedded Python knows neither folder. They come last, so nothing in them can hide a real package.
sys.path += [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
# ruff: noqa: E402
import numpy as np

import song_audio
import song_chords
from studio_audio import BEATS, CHORDS, RATE, SEPARATOR, STEMS, TOOLS, Mix, Networks, Trouble, ffmpeg, pitched, separate

PROTOCOL = 3
LONGEST = 900  # seconds of a linked recording. The host already drops longer search results.
LARGEST = 120_000_000
FAR = 15.0, 10.0  # ms that a bar and the first bar of the finished file may be off
SILENT = 8  # seconds until the last progress is said again
STUCK = 60  # seconds without a real step. Then silence tells the host that something hangs.
DEAD, LITTLE = 10, 20_000  # A download that brings fewer bytes in so many seconds goes another way.
# In the messages of yt-dlp 2026.12.12 when the site refuses this PC for a while, and not this recording.
LIMITED = "not a bot", "rate-limited", "captcha"


class Cancelled(Exception):
    pass


class Job:
    """One question in work."""

    def __init__(self, worker, message):
        self.worker, self.message, self.id = worker, message, message["id"]
        self.phase = self.percent = None
        self.over = self.held = False
        self.answer = None
        self.done = threading.Event()
        self.stepped = self.said = time.monotonic()

    @property
    def cancelled(self):
        return self.id in self.worker.cancelled or self.over

    def say(self, **message):
        if not self.over:
            self.said = time.monotonic()
            self.worker.send(id=self.id, **message)

    def wait(self):
        """Returns when the job may go on. Raises when it was cancelled."""
        while not self.cancelled and self.worker.paused(self.phase):
            if not self.held:
                self.held = True
                self.say(held=True)
            time.sleep(0.05)
        if self.cancelled:
            raise Cancelled
        self.held = False

    def step(self, phase, percent=None):
        """Progress, and the place where a job can stop or stand still."""
        percent = None if percent is None else int(percent)
        changed = (phase, percent) != (self.phase, self.percent)
        self.phase, self.percent, self.stepped = phase, percent, time.monotonic()
        if changed or self.stepped - self.said > 1:
            self.repeat()  # First, so that the PC knows what waits.
        self.wait()

    def repeat(self):
        self.say(phase=self.phase, **({} if self.percent is None else {"percent": self.percent}))

    def run(self):
        try:
            self.answer = {"ok": getattr(self.worker, "do_" + self.message["op"])(self, self.message)}
        except Exception as error:
            self.answer = {"error": reason(error), "why": place(error)}
        self.done.set()


def chain(error):
    """An error and what is in the wrappers that yt-dlp and urllib put around it, from the outside to the inside."""
    seen = []
    while error is not None:
        seen.append(error)
        inner = getattr(error, "exc_info", None) or (None, None)
        inner = [inner[1], getattr(error, "cause", None), getattr(error, "reason", None), error.__cause__, error.__context__]
        error = next((e for e in inner if isinstance(e, BaseException) and e not in seen), None)
    return seen


def place(error):
    """What kind of failure it was and where it began, for the log. Its words stay here: they can hold an address or a path."""
    seen = chain(error)
    kinds = [" ".join(str(word) for word in (type(e).__name__, getattr(e, "status", None)) if word) for e in seen]
    last = traceback.extract_tb(next(e.__traceback__ for e in seen[::-1] if e.__traceback__), -1)[0]
    return "%s, %s line %d" % (" < ".join(kinds), Path(last.filename).name, last.lineno)


def reason(error):
    """The code of a failure."""
    seen = chain(error)
    kinds = {kind.__name__ for e in seen for kind in type(e).__mro__}
    for e in seen:
        if isinstance(e, Trouble):
            return e.code
    if any(isinstance(e, MemoryError) for e in seen):
        return "memory"
    if any(isinstance(e, OSError) and e.errno == errno.ENOSPC for e in seen):
        return "space"
    if any(getattr(e, "status", 0) == 429 or any(word in str(e) for word in LIMITED) for e in seen):
        return "blocked"
    if "HTTPError" in kinds:
        return "refused"
    if any(isinstance(e, (TimeoutError, socket.timeout)) for e in seen) or "IncompleteRead" in kinds:
        return "slow"
    if any(isinstance(e, (URLError, ConnectionError, socket.gaierror)) for e in seen) or "TransportError" in kinds:
        return "offline"
    return "refused" if "YoutubeDLError" in kinds else "failed"


class Worker:
    def __init__(self, out):
        self.out, self.lock = out, threading.Lock()
        self.jobs, self.cancelled, self.pace, self.job = queue.Queue(), set(), "full", None
        self.networks = Networks()
        self.streams = {}

    def send(self, **message):
        with self.lock:
            print(json.dumps(message, allow_nan=False), file=self.out, flush=True)

    def paused(self, phase):
        return self.pace == "hold" or self.pace == "gentle" and phase == "separating"

    # --- Messages ---

    def read(self, lines):
        for line in lines:
            try:
                message = json.loads(line)
                self.hear(message)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue  # not a message
        self.jobs.put(None)

    def hear(self, message):
        op = message["op"]
        if op == "cancel":
            self.cancelled.add(message["job"])
            self.networks.stop()
        elif op == "pace":
            self.pace = message["pace"]
            self.networks.gentle = self.pace != "full"
            if self.job and self.paused(self.job.phase):
                self.networks.stop()
        elif op == "ping":
            self.send(id=message["id"], ok=True)
        elif op == "hello":
            self.networks = Networks(message.get("provider"), message.get("threads", 2))
            self.send(id=message["id"], ok={
                "protocol": PROTOCOL, "analysis": song_chords.ANALYSIS, "renderer": song_audio.RENDERER})
            threading.Thread(target=self.warm, args=(message.get("role"),), daemon=True).start()
        elif op in ("search", "fetch", "prepare", "refine"):
            self.jobs.put(message)
        else:
            self.send(id=message["id"], error="failed")

    def warm(self, role):
        """Load what the first song needs, while the player still types. One process gets the songs, one listens to them."""
        try:
            if role == "hear":
                for name in (*BEATS, CHORDS):
                    self.networks.load(name)
            else:
                import yt_dlp  # noqa: F401
        except Exception:
            pass  # The job that needs it reports it.

    def work(self):
        """One job after the other, until stdin ends."""
        while True:
            message = self.jobs.get()
            if message is None:
                return
            job = self.job = Job(self, message)
            threading.Thread(target=job.run, daemon=True).start()
            stop = None
            while not job.done.wait(0.1):
                now = time.monotonic()
                if job.cancelled:
                    # A download or a filter may need longer to notice. Its late words are dropped.
                    stop = stop or now + 1.2
                    if now > stop:
                        break
                elif not job.held and job.phase and now - job.said > SILENT and now - job.stepped < STUCK:
                    job.repeat()
            answer = {"error": "cancelled"} if job.cancelled else job.answer
            job.over = True
            self.job = None
            try:
                self.send(id=job.id, **answer)
            except (TypeError, ValueError) as error:  # No JSON, for example NaN. Silence would cost the host a minute.
                self.send(id=job.id, error="failed", why=place(error))
            self.cancelled.discard(job.id)

    # --- Questions ---

    def do_search(self, job, message):
        """Eight recordings. "song" marks the one that YouTube's music search has first: it corrects typing mistakes and
        prefers the recording of the album. That search may fail or be late, and typing ahead ("quick") skips it."""
        songs, until = [], time.monotonic() + 7
        music = threading.Thread(target=self.search_music, args=(message["text"], songs), daemon=True)
        if not message.get("quick"):
            music.start()
        with youtube(extract_flat=True) as client:
            found = [entry for entry in client.extract_info("ytsearch8:" + message["text"], download=False)["entries"] if entry]
        if not message.get("quick"):
            # A useful primary result should not wait seconds for optional metadata.
            budget = max(0.0, until - time.monotonic())
            if any(entry.get("duration") for entry in found):
                budget = min(.45, budget)
            music.join(budget)
        for song in songs[:1]:
            there = [entry for entry in found if entry.get("id") == song["id"]]
            if song.get("duration") or there:  # Without its length only the mark is worth something.
                found = [dict(there[0] if there else {}, **song, song=True)] + [e for e in found if e.get("id") != song["id"]]
        keys = ("id", "title", "channel", "uploader", "description", "duration", "live_status", "view_count",
                "channel_is_verified", "song")
        return [{key: entry.get(key) for key in keys if key != "song" or entry.get(key)} for entry in found][:9]

    def search_music(self, text, songs):
        try:
            with youtube(extract_flat=True, playlist_items="1") as client:
                found = client.extract_info("https://music.youtube.com/search?%s#songs" % urlencode({"q": text}), download=False)
            songs.append({"id": next(iter(found["entries"]))["id"]})
            info = self.find(songs[0]["id"])  # Its download needs the same answer.
            artist = ", ".join(info.get("artists") or ()) or info.get("channel")
            songs[0] = dict(info, title=info.get("track") or info["title"], channel=artist)
        except Exception:
            pass

    def do_fetch(self, job, message):
        """The recording alone, so that the song can be played while nobody has listened to it yet."""
        source, about = self.recording(job, message["source"], Path(message["folder"]), message.get("known"))
        data = source[round(message["offset"] * RATE):]
        if len(data) < 10 * RATE:
            raise Trouble("audio")
        if message.get("out"):  # Without it the recording is only wanted in the cache.
            with wave.open(message["out"], "wb") as file:
                file.setparams((2, 2, RATE, 0, "NONE", "NONE"))
                for a in range(0, len(data), 1 << 18):
                    job.step("decoding")
                    file.writeframes(memoryview(np.ascontiguousarray(data[a : a + (1 << 18)])).cast("B"))
        return {"recording": about, "wav": {"frames": len(data)}}

    def do_prepare(self, job, message):
        want, folder = message["want"], Path(message["folder"])
        source, about = self.recording(job, message["source"], folder, message.get("known"))
        begin = round(want["offset"] * RATE)
        if len(source) - begin < 10 * RATE:
            raise Trouble("audio")
        stems = self.stems(job, source, folder) if want["mute"] else None
        heard = kept(folder / f"beat-{song_audio.HEARD}.npy", lambda: song_audio.hear(
            source, lambda name: self.networks(name, job.wait), lambda percent: job.step("beat", percent)))
        x = np.arange(len(heard[0])) + want["offset"] * song_audio.FPS
        heard = np.stack([np.interp(x[x < len(row)], np.arange(len(row)), row) for row in heard])
        job.step("bars")
        data = source[begin:]
        song = song_audio.decide(data, heard, want, lambda: job.step("bars"))
        sound = Mix(stems[:, begin:], [name for name in STEMS if name not in want["mute"]]) if want["mute"] else data
        song, frames = self.write(job, sound, song, want["pitch"], message["out"])
        made = {"offset": want["offset"], "downbeat": round(song["downbeat"], 3), "meter": song["meter"],
                "factor": song["factor"], "bpm": song["bpm"], "lock": song["lock"], "pitch": want["pitch"],
                "mute": want["mute"], "renderer": song_audio.RENDERER}
        chart = song_audio.chart_of(song)
        chart.update(self.chords(job, source, folder, chart, want["offset"]))
        return {"recording": about, "made": made, "wav": {"frames": frames}, "chart": chart, "unsure": song["unsure"]}

    def do_refine(self, job, message):
        """New chords for a song that was made before these networks. Its bars stay as they are."""
        folder, chart = Path(message["folder"]), message["chart"]
        source, _ = self.recording(job, message["source"], folder, message.get("known"))
        return {"chart": dict(chart, **self.chords(job, source, folder, chart, message["made"]["offset"]))}

    def chords(self, job, source, folder, chart, offset):
        """Sections, key and chords. Always from the whole band, whatever the player muted."""
        job.step("chords", 0)
        heard = kept(folder / f"chords-{song_chords.ANALYSIS}.npy", lambda: song_chords.listen(
            source, self.networks(CHORDS, job.wait), lambda percent: job.step("chords", percent)))
        found = song_chords.harmony(chart, heard, offset)
        job.step("sections")
        return dict(found, sections=song_audio.sections(source[round(offset * RATE):], chart))

    # --- The recording and its parts ---

    def recording(self, job, source, folder, known):
        """The samples of a source and what the library notes about them. Downloaded once per cache folder."""
        folder.mkdir(parents=True, exist_ok=True)
        path, words = folder / "source.npy", folder / "source.json"
        try:
            data = np.load(path, mmap_mode="r", allow_pickle=False)
            about = json.loads(words.read_text(encoding="utf-8"))
            about = {"frames": len(data), "print": fingerprint(data), "title": about["title"], "channel": about["channel"]}
            if not known or not known.get("print") or same(known, about):
                return data, about
        except (OSError, ValueError, KeyError, TypeError):
            pass
        data = None  # Windows can't replace a file that is still mapped.
        for old in [*folder.glob("*.npy"), *folder.glob("stems.npy.*")]:  # Parts of another recording.
            patient(old.unlink)
        if not re.fullmatch(r"yt:[\w-]{11}", source):
            raise Trouble("failed")
        job.step("finding")
        info = self.find(source[3:])
        names = {"title": str(info.get("title") or ""), "channel": str(info.get("channel") or info.get("uploader") or "")}
        with open_new(path) as file:
            compressed = self.download(job, info)
            job.step("decoding")
            count = decode(job, compressed, file)
            if count < 10 * RATE:
                raise Trouble("audio")
            file.seek(0)
            file.write(header(count))
        words.write_text(json.dumps(names), encoding="utf-8")
        data = np.load(path, mmap_mode="r", allow_pickle=False)
        return data, {"frames": len(data), "print": fingerprint(data), **names}

    def find(self, name):
        """What the site knows about a recording, with the address of its sound."""
        known = self.streams.get(name)
        if not known or known[0] < time.monotonic():
            with youtube() as client:
                info = client.extract_info("https://www.youtube.com/watch?v=" + name, download=False)
            if info.get("is_live") or not info.get("duration"):
                raise Trouble("refused")
            if info["duration"] > LONGEST:
                raise Trouble("too_long")
            known = time.monotonic() + 60, info
            self.streams = {name: known}
        return known[1]

    def download(self, job, info):
        """The compressed sound as bytes: in eight parts at once, else in one piece, else the way yt-dlp does it."""
        job.step("downloading", 0)
        for way in (in_parts, in_one):
            try:
                return way(job, info)
            except MemoryError:
                raise
            except Exception as error:
                job.step("downloading", 0)  # This is where a cancelled job ends. The way did nothing wrong then.
                job.say(note="%s: %s" % (way.__name__, place(error)))
        return with_client(job, info)

    def stems(self, job, source, folder):
        path = folder / "stems.npy"
        if not path.exists():
            job.step("separating", 0)
            self.networks.forget()
            try:
                separate(source, path, self.networks(SEPARATOR, job.wait), lambda percent: job.step("separating", percent))
            finally:
                self.networks.forget()
        return np.load(path, mmap_mode="r", allow_pickle=False)

    # --- Results ---

    def write(self, job, sound, song, pitch, out):
        """Write the WAV and check it. If its bars are not where they belong, the recording keeps its own time."""
        for song in [song] + [song_audio.unlocked(song)] * song["lock"]:
            def blocks(song=song):
                for block in song_audio.render(sound, song):
                    job.step("rendering")
                    yield block

            music = pitched(blocks(), pitch, job.wait) if pitch else blocks()
            with wave.open(out, "wb") as file:
                file.setparams((2, 2, RATE, 0, "NONE", "NONE"))
                for block in music:
                    file.writeframes(memoryview(np.ascontiguousarray(block)).cast("B"))
                frames = file.getnframes()
            job.step("rendering")
            # The header of a plain WAV is 44 bytes.
            finished = np.memmap(out, "<i2", "r", 44, (frames, 2))
            first, worst, _ = song_audio.measure(sound, finished, song)
            del finished
            if first <= FAR[1] and worst <= FAR[0] * (2 if pitch else 1):
                break
        return song, frames


# --- Files ---


class open_new:
    """A file that gets its name when it is complete."""

    def __init__(self, path):
        self.path, self.part = path, path.with_name(path.name + "." + secrets.token_hex(4) + ".part")

    def __enter__(self):
        self.file = open(self.part, "wb+")
        return self.file

    def __exit__(self, kind, *_):
        self.file.close()
        try:
            if kind is None:
                patient(lambda: os.replace(self.part, self.path))
        finally:
            self.part.unlink(missing_ok=True)


def patient(step):
    """Windows renames and deletes no file that a virus scanner reads at that moment."""
    for wait in (0.05, 0.1, 0.2, 0.3, 0.5, 0.5, 0.5):
        try:
            return step()
        except PermissionError:
            time.sleep(wait)
    return step()


def kept(path, make):
    """An array from the cache, or made now and kept."""
    with suppress(OSError, ValueError):
        return np.load(path, allow_pickle=False)
    value = make()
    with open_new(path) as file:
        np.save(file, value)
    return value


def header(count):
    """The first 128 bytes of a .npy file with `count` stereo samples."""
    text = "{'descr': '<i2', 'fortran_order': False, 'shape': (%d, 2), }" % count
    return b"\x93NUMPY\x01\x00" + (118).to_bytes(2, "little") + text.ljust(117).encode() + b"\n"


def fingerprint(data):
    """Loudness of 64 equal parts, 0 to 100. Tells one recording from another."""
    n = len(data)
    parts = [np.abs(data[k * n // 64 : (k + 1) * n // 64 : 32].astype(int)).mean() for k in range(64)]
    return [max(0, round(100 + 20 * float(np.log10(level / 32768 + 1e-5)))) for level in parts]


def same(a, b):
    far = np.abs(np.subtract(a["print"], b["print"])).mean() if len(a["print"]) == len(b["print"]) else 99
    return abs(a["frames"] - b["frames"]) <= RATE // 10 and far <= 3


# --- The network ---


def youtube(**options):
    from yt_dlp import YoutubeDL

    deno = TOOLS / "deno.exe"
    return YoutubeDL(dict(
        dict(quiet=True, no_warnings=True, noprogress=True, cachedir=False, socket_timeout=8, retries=1,
             extractor_retries=1, js_runtimes={"deno": {"path": str(deno)} if deno.exists() else {}},
             format="bestaudio[ext=m4a]/bestaudio[acodec=opus]/bestaudio"),
        **options))


def allowed(url):
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.hostname or "").endswith(".googlevideo.com")


def read_from(info, extra, timeout=8):
    """An open answer of the sound server. It may not lead anywhere else."""
    if not allowed(info["url"]):
        raise ValueError("unexpected address")
    request = urllib.request.Request(info["url"], headers=dict(info.get("http_headers") or {}, **extra))
    answer = urllib.request.urlopen(request, timeout=timeout)
    if not allowed(answer.url):
        answer.close()
        raise ValueError("unexpected address")
    return answer


class Line:
    """The progress of one way to download. Ends it when next to nothing comes any more."""

    def __init__(self, job):
        self.job, self.got, self.since = job, 0, None

    def step(self, got, size):
        now = time.monotonic()
        if self.since is None or got - self.got >= LITTLE:
            self.got, self.since = got, now
        elif now - self.since > DEAD:
            raise TimeoutError
        self.job.step("downloading", min(99, 100 * got / size) if size else None)
        self.since += time.monotonic() - now  # The time in which it had to wait for Live.


def in_parts(job, info, count=8):
    """Eight byte ranges at once, because the server slows down single long downloads."""
    size = info.get("filesize")
    if not size or not 0 < size <= LARGEST:
        raise ValueError("unknown size")
    sound, got, failed = bytearray(size), [0] * count, threading.Event()

    def part(k):
        a, b = k * size // count, (k + 1) * size // count
        for attempt in (1, 2):
            if failed.is_set() or job.cancelled:
                return
            got[k] = 0
            try:
                with read_from(info, {"Range": f"bytes={a}-{b - 1}"}) as answer:
                    if answer.status != 206 or answer.headers.get("Content-Range") != f"bytes {a}-{b - 1}/{size}":
                        raise ValueError("not the part that was asked for")
                    while a + got[k] < b:
                        if failed.is_set() or job.cancelled:
                            return
                        block = answer.read1(min(1 << 16, b - a - got[k]))
                        if not block:
                            raise ValueError("cut off")
                        sound[a + got[k] : a + got[k] + len(block)] = block
                        got[k] += len(block)
                return
            except (HTTPError, ValueError):
                failed.set()  # The server doesn't do ranges for this file, so trying again won't help.
                raise
            except OSError:
                if attempt == 2:
                    failed.set()
                    raise

    pool = concurrent.futures.ThreadPoolExecutor(count)
    try:
        parts = [pool.submit(part, k) for k in range(count)]
        line = Line(job)
        while concurrent.futures.wait(parts, 0.1, concurrent.futures.FIRST_EXCEPTION).not_done and not failed.is_set():
            line.step(sum(got), size)
        for one in parts:
            if one.done():
                one.result()
        if sum(got) != size:
            raise ValueError("incomplete")
        return sound
    finally:
        failed.set()
        pool.shutdown(wait=False)


def in_one(job, info):
    with read_from(info, {}) as answer:
        size = int(answer.headers.get("Content-Length") or 0)
        sound, line = bytearray(), Line(job)
        while len(sound) <= LARGEST:
            line.step(len(sound), size)
            block = answer.read1(1 << 16)
            if not block:
                if not sound or size and len(sound) != size:
                    raise ValueError("cut off")
                return sound
            sound += block
    raise ValueError("too large")


def with_client(job, info):
    """Some recordings exist only in fragments, which yt-dlp puts together."""
    with tempfile.TemporaryDirectory() as folder:
        path, line = Path(folder) / "sound", Line(job)

        def progress(state):
            line.step(state.get("downloaded_bytes", 0), state.get("total_bytes") or state.get("total_bytes_estimate"))

        with youtube(outtmpl={"default": str(path)}, max_filesize=LARGEST, concurrent_fragment_downloads=8, fixup="never",
                     progress_hooks=[progress]) as client:
            client.process_ie_result(dict(info), download=True)
        if not path.exists() or path.stat().st_size > LARGEST:
            raise Trouble("refused")
        return path.read_bytes()


def decode(job, sound, file):
    """Turn the compressed sound into stereo samples behind an empty header. Returns their number."""
    file.write(bytes(128))
    count = 0
    pieces = (memoryview(sound)[a : a + (1 << 18)] for a in range(0, len(sound), 1 << 18))
    for block in ffmpeg(["-i", "pipe:0", "-t", str(LONGEST)], pieces, job.wait):
        file.write(block.tobytes())
        count += len(block)
    return count


if __name__ == "__main__":
    out, sys.stdout = sys.stdout, sys.stderr  # Nothing but messages may reach the host.
    worker = Worker(out)
    threading.Thread(target=worker.work, daemon=True).start()
    worker.read(sys.stdin)
    os._exit(0)  # The host is gone. Don't wait for a download.
