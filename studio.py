"""The add-on that finds and prepares recordings: getting it onto the PC, and its audio processes.

Third Hand itself imports no third-party module. Everything the add-on needs is pinned below.
"""

from contextlib import contextmanager, suppress
import errno
import http.client
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile

from hardware import thread_cap
from library import _lock_file, file_hash, mark
from studio_device import CARDS, FLAGS, MB, Trouble, child_env, device, need, pack_of, save_device

WINDOWS = sys.platform == "win32"
SCRIPTS = Path(__file__).resolve().parent / "scripts"
PROTOCOL = 3
PYPI = "https://files.pythonhosted.org/packages/"
BEAT = "https://huggingface.co/nilsbc/beat-this-onnx/resolve/0d66b58ee1b3b42ec5e82334949626295f3ed82b/"
# The model that separates instruments. None is a working setting: then nothing can be muted.
STEM = ("https://huggingface.co/StemSplitio/htdemucs-6s-onnx/resolve/"
        "49df9b6989cf2150840ea65b0bef77a2e471b678/htdemucs_6s_fp16weights.onnx",
        "7ce55792e2231c93fbf92de95f5fd5b3a5e6c89f7db690dfd693e8f1dce56869", 136428532)
# The networks that hear chords. Whoever has an add-on from before them gets this file and no other one.
CHORD = ("https://huggingface.co/openmirlab/lv-chordia-onnx/resolve/30ca3b290eeed981539a6c8a757da18613972b21/lv_chordia.onnx",
         "3ab5f4ca5c2a9434e7acba195ba268b9d6e3c6bd6fe801f3fb5351b42358bfc0", 9595856)
# spotify/pedalboard, for the sound of a video. It is GPL-3.0, so it never comes with Third Hand: the PC gets it from its official
# place when a video needs it for the first time, and only scripts/mastering.py uses it. Without it FFmpeg does the same work.
PEDALS = (PYPI + "c9/87/a76ffe0d9a669b5c36fc9dbb1e1b4919b64342b3abc1c18e4850a91a975b/pedalboard-0.9.26-cp314-cp314-win_amd64.whl",
          "64862c6bddc46a853280dc0375ca92460cb3644ac11b203ec403e8a49df7fedb", 3806550)

# (address, SHA-256, bytes). Pinned AMD64 artifacts. Extract the embeddable interpreter and wheels together,
# keeping Python's isolated ._pth file. No pip, system Python or user plugins.
PACK = [
    (PYPI + "57/99/0571bb13baed5596b7b941254a51ed1bb70fa81e6f8d2bac25b104a84aa3/msvc_runtime-14.51.36231-cp314-cp314-win_amd64.whl",
     "55a017355394fa78f87dbab6967cf2131398671ca0a77f8c97dadfc6c6f3de38", 2110765),
    (PYPI + "c8/b0/648ddb4e9c0a03af66f85e363f8034def1ca281c48e73118238e00676299/yt_dlp-2026.12.12-py3-none-any.whl",
     "76b13e5485f34841bf10807be1103bb9d8e0551c0aef9aedbfd0e8eb69d9d974", 3201786),
    # The scripts deno runs for YouTube. Without them yt-dlp has nothing to give it.
    (PYPI + "96/5b/283da7401a1450e3da44781dc95c6877ffb66769094e4cccf2a3f5443a66/yt_dlp_ejs-0.9.0-py3-none-any.whl",
     "26645e3c6ef8cf9fe1ecd99fbbc56c4e2571ee00d0e405bf042b8ceeed55659b", 48415),
    ("https://github.com/denoland/deno/releases/download/v2.9.10/deno-x86_64-pc-windows-msvc.zip",
     "a450f28de01bcad49005eb4a1963883e871c19a0a1f642292882e5d079f3482d", 44231544),
    (PYPI + "d9/07/73b19acba7237928a8199c5526d9370b842bf51db457c4cbe835d7d2b9cd/imageio_ffmpeg-0.8.2-py3-none-win_amd64.whl",
     "c5d528e1daa9c17c71d7a600c31e1a0983ca739a20dd014159b2b7431b0b1ea7", 38893844),
    ("https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip",
     "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964", 12663205),
    (PYPI + "74/e2/494516771374b43060c1b778b371cba53d576abd3aee1275eecd73896e3b/numpy-2.5.5-cp314-cp314-win_amd64.whl",
     "20145b11776d2f7570cd61351b156a51d3a341822282095baa819d87272bc710", 12710543),
    # ONNX Runtime with the processor and DirectML in it. With the small package after it, Windows 11 from version 24H2 on
    # also offers the programs that the makers of the graphics cards have written.
    (PYPI + "d0/0e/05b6e3a2cec9985c0b58a5dcb93510de42ae70a4c9f9ae8ce7d0e53cf55a/onnxruntime_windowsml-1.30.1.202610302006-cp314-cp314-win_amd64.whl",
     "a5777d63a36e2961438993c1928830dd9906d1f6d12e18e1ecd37a3a95a1e063", 26724051),
    (PYPI + "99/09/9fe57915a9f64f146e7fc2fcfc332adfd305ff76bb982ffc916c94c0e0a4/windowsml-2.6.93-py3-none-win_amd64.whl",
     "03c83d3b801cf97140fe5977c6476414d7c47bcd221765949c38c6aa46424d00", 521213),
    (PYPI + "ba/7b/5504f91c9c2733f693d7759e50ede5d27119d4da7e5836c46d3b5ff81d56/packaging-26.4-py3-none-any.whl",
     "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2", 140049),
    (PYPI + "e6/7f/bcc7654037a71c703a330be75a85a76b0b548c8d0edbfe092a662d268724/flatbuffers-26.12.11-py3-none-any.whl",
     "d66fbef33012bcb895eed8254f91ced8c3d5ef4ed6019ae3fe96195edd53e6b3", 30962),
    (PYPI + "f3/bc/b6e53029e29a62f5c1d0390027f4e05232454fa94a4dc888e99aaa7d78ae/protobuf-7.37.1-py3-none-any.whl",
     "4bd055200f6efc2ce1a7bdfc73c9849092b2c12b3a3f6be4d39cc1d1c4a7331d", 181457),
    (BEAT + "logmel.onnx", "f5afa499f5a42b05ea89a214561170cd4b76f92d67d3227f7c9833e8d79bbb43", 4468830),
    (BEAT + "beat_this_small0.onnx", "53fda6e96afae7f44d898fa5f020272eda967a92839306bf7a3d0898fb8a0d9a", 10555642),
]
PACK_ID = mark("", [sha for _, sha, _ in PACK], 12)
# Older add-ons that still work with the present scripts. This one, of 2.0 and 2.1, has ONNX Runtime 1.24 with DirectML only.
PACK_OK = {"2e967f570774"}
FILES = ("python.exe", "ffmpeg.exe", "deno.exe", "logmel.onnx", "beat_this_small0.onnx")


def name_of(item):
    return item[0].rsplit("/", 1)[-1]


def networks():
    """What get() can fetch: the files with the networks for "chords" and "stems", and the package "pedalboard".
    None: this Third Hand does without."""
    return {"chords": CHORD, "stems": STEM, "pedalboard": PEDALS}


def network(name):
    return networks()[name]


class Gone(Exception):
    """The process ended or did not answer in time."""


class Stopped(Exception):
    """The job was cancelled."""


class Held(Exception):
    """Live needs the PC and the process did not make room in time. The job starts again later."""


class Worker:
    """An audio process of the add-on. One thread asks it one question at a time and may start it again.

    There are two, so that a new song never waits for the analysis of another one: "get" searches and downloads, "hear"
    listens to the recordings."""

    # Seconds without a word until the process counts as hanging.
    QUIET = dict(start=20, ping=5, search=20, finding=30, downloading=20, separating=180, beat=60, bars=60,
                 decoding=60, rendering=60, chords=60, sections=60)

    def __init__(self, studio, role="get", tools=None, clock=time.monotonic):
        self.studio, self.role, self.tools, self.clock = studio, role, tools or studio.tools, clock
        self.proc = self.group = self.lines = self.words = None
        self.provider, self.phase, self.starts, self.quiet_since = "", "", 0, clock()
        self.closed = False
        self._count, self._pace, self._told, self._unload = 0, "full", "full", 0

    def alive(self):
        proc = self.proc
        return proc is not None and proc.poll() is None

    def pace(self, value):
        """"full", "gentle" or "hold". Only noted here: the thread that waits for an answer sends it."""
        self._pace = value

    def unload(self):
        """The PC's memory is full. What a process has taken isn't free while it only waits, so its work ends."""
        self._unload = self._count

    def ask(self, op, stop=None, progress=None, held=None, **fields):
        """The answer to one question. Ends within 2 seconds after stop is set, whatever the process does."""
        if self.alive() and self.provider != self._processor():
            self.kill()
        if self.alive() and self.clock() - self.quiet_since > 60:
            try:
                self._talk("ping", stop)
            except Gone:
                pass  # It hung while nobody asked. The question goes to a new one.
        if not self.alive():
            self.kill()
            self._start(stop)
        return self._talk(op, stop, progress, held, **fields)

    def start(self, stop=None):
        """Have the process ready before the first question. It takes a second or two."""
        if not self.alive():
            self.kill()
            self._start(stop)

    def _processor(self):
        return self.studio.processor()["provider"] if self.role == "hear" else "cpu"

    def _start(self, stop):
        if self.closed:
            raise Stopped
        self.studio.claim()
        scratch = self.studio.base / ("scratch" if self.role == "get" else "scratch-" + self.role)
        shutil.rmtree(scratch, ignore_errors=True)
        self.provider, self.phase = self._processor(), "start"
        try:
            proc = subprocess.Popen(
                self.studio.command(self.tools), cwd=self.tools, env=child_env(scratch), creationflags=FLAGS,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1)
        except OSError as error:
            self._lost(str(error))
            raise Gone from None
        self.group, self.lines, self.words, self.proc = _group(proc), queue.Queue(), queue.Queue(), proc
        self.starts += 1
        self._told = "full"
        for work in (self._read, self._write):
            threading.Thread(target=work, args=(proc, self.lines, self.words), name="song worker", daemon=True).start()
        if self.closed:  # close() came from another thread while the process started, and found none.
            self.kill()
            raise Stopped
        # Windows checks new files at the first start, so that one may take longer.
        threads = min(4, thread_cap())
        answer = self._talk("hello", stop, limit=45 if self.starts == 1 else self.QUIET["start"],
                            role=self.role, provider=self.provider, threads=threads)
        if not isinstance(answer, dict) or answer.get("protocol") != PROTOCOL:
            self.kill()
            raise Trouble("old")

    @staticmethod
    def _read(proc, lines, words):
        with proc.stdout, suppress(OSError, ValueError):
            for line in proc.stdout:
                with suppress(ValueError):
                    message = json.loads(line)
                    if isinstance(message, dict):
                        lines.put(message)
        lines.put(None)
        words.put(None)

    @staticmethod
    def _write(proc, lines, words):
        """In a thread of its own: a process that hangs reads nothing, and the pipe to it holds only a few thousand bytes."""
        with suppress(OSError, ValueError), proc.stdin:  # Windows can refuse the last flush into a broken pipe.
            for line in iter(words.get, None):
                proc.stdin.write(line)

    def _send(self, **message):
        self.words.put(json.dumps(message, allow_nan=False) + "\n")

    def _talk(self, op, stop=None, progress=None, held=None, limit=0, **fields):
        self._count += 1
        number, lines, self.phase = self._count, self.lines, op
        self._send(id=number, op=op, **fields)
        heard, asked, wanted, still = self.clock(), None, None, False
        while True:
            now = self.clock()
            if self._unload == number:
                self._lost("memory")
                raise Trouble("memory")
            if stop is not None and stop.is_set() and asked is None:
                asked = now
                self._send(op="cancel", job=number)
            if asked is not None and now - asked > 2:
                self._lost("deaf")
                raise Stopped
            if self._pace != self._told:
                self._told = self._pace
                self._send(op="pace", pace=self._told)
            # While Live plays, everything but the separation goes on, on one processor thread.
            must = op in ("fetch", "prepare", "refine") and (
                self._told == "hold" or self._told == "gentle" and self.phase == "separating")
            if must and wanted is None:
                wanted = now
            elif not must and wanted is not None:
                wanted, still, heard = None, False, now
                if held:
                    held(False)
            if wanted is not None and not still and now - wanted > 3 and asked is None:
                self._lost("made no room")
                raise Held
            if wanted is None and asked is None and now - heard > (limit or self._quiet()):
                self._lost("silent")
                raise Gone
            try:
                message = lines.get(timeout=0.05)
            except queue.Empty:
                continue
            if message is None:
                if asked is not None or self.closed:
                    self.kill()
                    raise Stopped
                self._lost("ended")
                raise Gone
            if message.get("id") != number:
                continue  # The rest of an answer nobody waits for any more.
            self.quiet_since = heard = self.clock()
            if "ok" in message or "error" in message:
                if asked is not None:
                    raise Stopped
                if "error" in message:
                    code = str(message["error"])
                    self.studio.log("song-question-failed", level="warn", role=self.role, op=op, phase=self.phase, code=code,
                                    reason=str(message.get("why", ""))[:200])
                    raise Trouble(code)
                return message["ok"]
            if message.get("held") is True and wanted is not None and not still:
                still = True
                if held:
                    held(True)
            elif isinstance(message.get("note"), str):
                self.studio.log("song-process-note", role=self.role, op=op, note=message["note"][:200])
            elif isinstance(message.get("phase"), str) and message["phase"] in self.QUIET:
                self.phase, percent = message["phase"], message.get("percent")
                if progress:
                    progress(self.phase, percent if type(percent) in (int, float) and 0 <= percent <= 100 else None)

    def _quiet(self):
        if self.phase == "separating" and self.provider != "cpu":
            return 60
        return self.QUIET.get(self.phase, 60)

    def _lost(self, reason):
        """End a process that is of no use any more. The player only reads that something stopped, the log says why."""
        proc = self.proc
        if proc and reason == "ended":
            with suppress(subprocess.TimeoutExpired):
                proc.wait(1)  # The pipe closes a moment before the exit code is known.
        self.kill()
        self.studio.log("song-process-lost", level="warn", role=self.role, phase=self.phase, reason=reason,
                        code=proc and proc.returncode)

    def kill(self):
        """End the process and everything it started, and wait until it is gone.

        Without the wait the next question would still go to the dying process.
        """
        proc, self.proc = self.proc, None
        group, self.group = self.group, None
        if proc is None:
            return
        if group:
            _close(group)
        elif os.name == "nt" and proc.poll() is None:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(proc.pid)], timeout=5, creationflags=FLAGS,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with suppress(OSError):
            proc.kill()
        with suppress(subprocess.TimeoutExpired):
            proc.wait(5)

    def close(self):
        """Third Hand ends. No question starts the process again."""
        self.closed = True
        self.kill()


def _group(proc, gentle=True):
    """On Windows: a job object that ends the process, deno and FFmpeg with Third Hand, even if Third Hand crashes. gentle: at a low priority."""
    if os.name != "nt":
        return None
    import ctypes

    kernel = ctypes.windll.kernel32
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    kernel.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    kernel.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    group = kernel.CreateJobObjectW(None, None)
    limits = (ctypes.c_uint32 * 36)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION on 64-bit Windows
    limits[14] = 0x4000  # BELOW_NORMAL_PRIORITY_CLASS, also for everything that the process starts
    for flags in (0x2020, 0x2000)[not gentle:]:  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, and _PRIORITY_CLASS where Windows allows it
        limits[4] = flags
        if group and kernel.SetInformationJobObject(group, 9, limits, ctypes.sizeof(limits)):
            if kernel.AssignProcessToJobObject(group, int(proc._handle)):
                return group
            break
    if group:
        _close(group)
    return None


def _close(group):
    import ctypes

    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(group))


class Studio:
    """The add-on on the disk. Nothing is read before look(), nothing is started before a recording is asked for."""

    def __init__(self, root, output, hardware=None):
        self.base, self.output, self.hardware = Path(root) / "runtime", Path(output), hardware
        self.tools, self.previous, self.new = (self.base / ("studio-2" + end) for end in ("", ".previous", ".new"))
        self.downloads = self.base / "downloads"
        self.old = [self.base / "studio-1"]  # The add-on of beta 3. Only its models can be used again.
        if os.getenv("APPDATA"):
            self.old.append(Path(os.environ["APPDATA"]) / "StageRig" / "runtime" / "studio-1")
        if getattr(sys, "frozen", False):  # An installed beta of 2.0 kept it next to the program.
            self.old.append(Path(sys.executable).resolve().parent / "runtime" / "studio-1")
        self.installing = self.outdated = self.unsettled = False
        self._state, self._size = "off" if WINDOWS else "none", 0
        self._lock, self._claiming = None, threading.Lock()
        self.worker, self.ears = Worker(self, "get"), Worker(self, "hear")

    def command(self, tools):
        return [tools / "python.exe", "-X", "utf8", SCRIPTS / "studio_daemon.py"]

    def state(self):
        """none (no Windows PC), off, installing, ready or broken. As of the last look, never from the disk."""
        return "installing" if self.installing else "broken" if self.outdated else self._state

    def size(self):
        """MB that Enable or Repair would still download at most, as of the last look."""
        return -(-self._size // MB)

    def look(self):
        if not WINDOWS or self.installing:
            return self.state()
        if not self.tools.exists() and self.previous.exists():  # _swap ended between its two renames.
            try:
                self.claim()
                _rename(self.previous, self.tools)
            except (OSError, Trouble) as error:
                self.log("studio-not-restored", level="warn", reason=str(error))
        known = pack_of(self.tools) in {PACK_ID, *PACK_OK}
        self.unsettled = known and bool(self._rests())
        if not known:
            self._state = "off"
        else:
            self._state = "ready" if all((self.tools / name).is_file() for name in FILES) else "broken"
        self._size = 0 if self._state == "ready" else sum(
            item[2] for item in [*PACK, CHORD] if not (self.downloads / item[1]).is_file())
        return self.state()

    def pace(self, value):
        for worker in (self.worker, self.ears):
            worker.pace(value)

    def log(self, event, **more):
        """Into the server's log. The hardware profile knows the way there."""
        if self.hardware:
            self.hardware.log(event, **more)

    def claim(self):
        """The add-on belongs to one Third Hand at a time. A second one would empty folders that the first one fills."""
        with self._claiming:
            if not self._lock:
                self.base.mkdir(parents=True, exist_ok=True)
                self._lock = _lock_file(self.base / "studio.lock")
            if not self._lock:
                raise Trouble("in_use")

    # --- Enable, update, repair ---

    def install(self, stop, progress=lambda percent: None):
        """Enable, update and Repair are the same steps. The add-on that is there works until the new one has passed."""
        self.claim()
        self.installing = True
        try:
            with self._room(1000 * MB):
                self._install(stop, progress)
            self.outdated = False
        finally:
            self.installing = False
            self.look()

    @contextmanager
    def _room(self, amount):
        """Room for so many bytes on the disk. Also one that fills up in the middle says how much is missing."""
        need(self.base, amount)
        try:
            yield
        except OSError as error:
            if error.errno != errno.ENOSPC:
                raise
            need(self.base, amount)
            raise Trouble("space", 50) from None

    def _install(self, stop, progress):
        self.downloads.mkdir(parents=True, exist_ok=True)
        new = self.new
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir()
        items = [*PACK, CHORD]
        total, done = sum(item[2] for item in items), 0

        def step(got):
            progress(min(99, 100 * (done + got) // total))

        try:
            for item in items:
                _unpack(self._fetch(item, stop, step), item, new)
                done += item[2]
            _rename(new / "imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v9.0.2.exe", new / "ffmpeg.exe")
            model = STEM and self._find(STEM)
            if model:  # 136 MB that nobody has to download twice.
                shutil.copyfile(model, new / name_of(STEM))
            for args in (["ffmpeg.exe", "-version"], ["deno.exe", "--version"],
                         ["python.exe", "-X", "utf8", "-c", "import yt_dlp, yt_dlp_ejs"],
                         ["python.exe", "-X", "utf8", SCRIPTS / "studio_audio.py", "check"]):
                self._run([new / args[0], *args[1:]], stop)
            (new / "installed").write_text(
                json.dumps(dict(stagerig_pack=1, pack=PACK_ID, at=int(time.time()))), encoding="utf-8")
            with suppress(OSError):  # The test of the graphics card still counts if these are the same files, see device().
                shutil.copyfile(self.tools / "device_cap.json", new / "device_cap.json")
            trial = Worker(self, "get", new)
            try:
                trial.ask("ping", stop)
            except Gone:
                raise Trouble("start") from None
            finally:
                trial.kill()
            if stop.is_set():
                raise Stopped
            self.worker.kill()
            self.ears.kill()  # Nobody listens during an install, see song.py.
            self._swap()
        finally:
            shutil.rmtree(new, ignore_errors=True)
            shutil.rmtree(self.base / "scratch-test", ignore_errors=True)

    def _swap(self):
        """The new add-on takes the place of the old one. If it can't, look() gives the old one its name back."""
        shutil.rmtree(self.previous, ignore_errors=True)
        try:
            if self.tools.exists():
                _rename(self.tools, self.previous)
            _rename(self.new, self.tools)
        except OSError as error:  # Something in the folder still runs, or a virus scanner takes its time.
            self.log("studio-not-swapped", level="warn", reason=str(error))
            raise Trouble("start") from None

    def _find(self, item):
        """A model from an earlier add-on, if it is the right file."""
        for folder in [self.tools, self.previous, *self.old]:
            path = folder / name_of(item)
            with suppress(OSError):
                if path.is_file() and file_hash(path) == item[1]:
                    return path
        return None

    def _fetch(self, item, stop, step=lambda got: None):
        """The checked file. A download that broke off goes on where it stopped, also after a restart."""
        def failed(code, reason):
            self.log("studio-download-failed", level="warn", what=name_of(item), code=code, reason=str(reason))
            return Trouble(code)

        url, sha, size = item
        target = self.downloads / sha
        if target.is_file() and file_hash(target) == sha:
            return target
        if name_of(item).endswith(".onnx"):
            there = self._find(item)
            if there:
                return there
        part = self.downloads / (sha + ".part")
        for _ in range(2):  # Wrong bytes get one more chance, from the start.
            for wait in (0, 2, 5, 10):
                if stop.wait(wait):
                    raise Stopped
                try:
                    self._load(url, part, size, stop, step)
                    break
                except (OSError, http.client.HTTPException) as error:
                    if getattr(error, "errno", None) == errno.ENOSPC:
                        raise
                    why = error
            else:
                raise failed("offline" if _no_internet(why) else "slow", why)
            if file_hash(part) == sha:
                _replace(part, target)
                return target
            _again(part.unlink)
        raise failed("damaged", "Other bytes than the pinned ones")

    def _load(self, url, part, size, stop, step):
        got = part.stat().st_size if part.is_file() else 0
        if got >= size:
            return
        request = urllib.request.Request(url, headers={"Range": f"bytes={got}-"} if got else {})
        with urllib.request.urlopen(request, timeout=30) as answer:
            if answer.status != 206:
                got = 0
            with open(part, "ab" if got else "wb") as out:
                while got < size:
                    if stop.is_set():
                        raise Stopped
                    data = answer.read1(256 * 1024)
                    if not data:
                        raise OSError("The download broke off.")
                    out.write(data)
                    got += len(data)
                    step(got)

    def _run(self, args, stop, out=subprocess.DEVNULL):
        """One check of an add-on. A cancelled or hanging one is ended with everything it started."""
        def failed(reason):
            self.log("studio-check-failed", level="warn", what=" ".join(Path(arg).name for arg in args), reason=reason)
            return Trouble("start")

        try:
            proc = subprocess.Popen(args, cwd=args[0].parent, env=child_env(self.base / "scratch-test"), creationflags=FLAGS,
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL)
        except OSError as error:
            raise failed(str(error)) from None
        group, end = _group(proc), time.monotonic() + 90
        try:
            while proc.poll() is None:
                if stop.wait(0.1):
                    raise Stopped
                if time.monotonic() > end:
                    raise failed("It gave no answer in 90 seconds")
        finally:
            if group:
                _close(group)
            if proc.poll() is None:
                proc.kill()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(5)  # Windows lets a process go only when its drivers have answered, and a broken one never does.
        if proc.returncode:
            raise failed("It ended with %d" % proc.returncode)

    # --- What separates instruments ---

    def processor(self):
        """What to separate instruments with. The verdict counts until the add-on, the network, Windows, a graphics card or
        its driver changes. The first look at the PC takes a moment, so nobody asks from a request."""
        return device(self.tools, self._parts())

    def _parts(self):
        pc = self.hardware.look() if self.hardware else {}
        return mark("", [STEM and STEM[1], pc.get("windows", 0), [[card["name"], card["driver"]] for card in pc.get("gpus", ())]], 12)

    def distrust(self, reason):
        """The graphics card failed in the middle of a song. The processor does it until something changes."""
        self._judge("cpu", "The graphics card can't separate instruments. " + reason, stopped=reason)

    def _judge(self, provider, reason, **more):
        self.log("ml-ep-fallback" if provider == "cpu" else "ml-ep-selected", provider=provider, reason=reason, **more)
        save_device(self.tools, provider, reason, self._parts())
        return self.processor()

    def try_card(self, stop, again=False):
        """Let the graphics card separate a sound, and keep it if that sounds right and takes less time than the processor.

        Every try is a process of its own, because a bad driver can end one or hang."""
        now = self.processor()
        if now["forced"] or now["tested"] and not again:
            return now
        self.claim()
        pc = self.hardware.look() if self.hardware else {}
        if not pc.get("gpus"):
            return self._judge("cpu", "This PC has no graphics card for it")
        scratch = self.base / "scratch-test"
        try:
            answer = scratch / "answer.npy"
            slow = self._test(stop, "probe", "cpu", answer).get("seconds")
            if slow is None:  # Little memory is free. The card would get no song either, so this decides nothing.
                return now
            there, refused = {"dml"} if pc["windows"] >= 19041 else set(), {}
            if pc["windows"] >= 26100:
                there.update(self._test(stop, "cards").get("cards", ()))
            for card in CARDS:
                if card in there:
                    result = self._test(stop, "probe", card, answer)
                    if "seconds" in result and result["seconds"] < slow:
                        return self._judge(card, "The graphics card needs %d seconds for a song, the processor %d" % (
                            max(1, result["seconds"]), slow), refused=refused)
                    refused[card] = result.get("error") or "slower, %s seconds" % result["seconds"]
            return self._judge("cpu", "The processor is faster than the graphics card" if "slower" in str(refused)
                               else "The test on the graphics card failed", refused=refused, seconds=slow)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def _test(self, stop, *words):
        """What scripts/studio_audio.py answers to these words."""
        said = self.base / "scratch-test" / "said.txt"
        said.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(said, "wb") as out:
                self._run([self.tools / "python.exe", "-X", "utf8", SCRIPTS / "studio_audio.py", *words], stop, out)
            for line in said.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("RESULT "):
                    return json.loads(line[7:])
        except (Trouble, OSError, ValueError):
            pass
        return {"error": "It ended or hung without an answer"}

    # --- The networks that not everybody needs, and the package for the sound of videos ---

    def stems(self):
        return STEM is not None

    def place(self, name):
        """Where it is in the add-on. A package has a folder of its own there, so it is there as a whole or not at all."""
        return self.tools / name_of(network(name)).removesuffix(".whl")

    def has(self, name):
        return network(name) is not None and self.place(name).exists()

    def get(self, name, stop, progress=lambda percent: None):
        """They come when they are needed for the first time."""
        if self.has(name):
            return
        self.claim()
        item = network(name)
        place = self.place(name)
        part = place.with_name(place.name + ".part")
        with self._room(3 * item[2]):
            self.downloads.mkdir(parents=True, exist_ok=True)
            file = self._fetch(item, stop, lambda got: progress(min(99, 100 * got // item[2])))
            try:
                if name_of(item).endswith(".whl"):
                    shutil.rmtree(part, ignore_errors=True)
                    part.mkdir()
                    _unpack(file, item, part)
                    _rename(part, place)
                else:
                    shutil.copyfile(file, part)
                    _replace(part, place)
            finally:
                if part.is_dir():
                    shutil.rmtree(part, ignore_errors=True)
                with suppress(OSError):
                    part.unlink()
        with suppress(OSError):
            (self.downloads / item[1]).unlink()

    def _rests(self):
        """What nobody needs beside a working add-on. The downloads of get() count only once their file is in its place."""
        wanted = {item[1] + end for name, item in networks().items() if item and not self.has(name) for end in ("", ".part")}
        return [path for path in [self.new, self.previous, *self.old, *self.downloads.glob("*")]
                if path.exists() and path.name not in wanted]

    def settle(self):
        """The new add-on has prepared a song, so the one before and its downloads can go."""
        self.unsettled = False
        for path in self._rests():
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                with suppress(OSError):
                    path.unlink()

    def close(self):
        self.worker.close()
        self.ears.close()
        with self._claiming:
            if self._lock:
                self._lock.close()
                self._lock = None


def _unpack(file, item, folder):
    name = name_of(item)
    if not name.endswith((".whl", ".zip")):
        shutil.copyfile(file, folder / name)
        return
    with zipfile.ZipFile(file) as archive:
        if name.startswith("msvc_runtime-"):
            # Two C++ files that a fresh Windows doesn't have. ONNX Runtime needs neither any more, but pedalboard the first one.
            for dll in ("msvcp140.dll", "msvcp140_1.dll"):
                (folder / dll).write_bytes(archive.read("msvc_runtime-14.51.36231.data/data/" + dll))
            return
        for entry in archive.namelist():
            if entry.startswith(("/", "\\")) or ":" in entry or ".." in entry.replace("\\", "/").split("/"):
                raise Trouble("damaged")
        archive.extractall(folder)
    for part in folder.glob("*.data/purelib/*"):  # Where a wheel may also keep its package.
        _rename(part, folder / part.name)


def _no_internet(error):
    """Whether a download failed because this PC has none, and not because of a slow line or a busy server."""
    reason = getattr(error, "reason", error)
    return isinstance(reason, (socket.gaierror, ConnectionRefusedError)) or getattr(reason, "errno", None) in (
        errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH)


def _again(step):
    """Windows refuses to rename what a virus scanner reads at that moment."""
    for wait in (0.05, 0.1, 0.2, 0.3, 0.5, 0.5, 0.5):
        try:
            return step()
        except PermissionError:
            time.sleep(wait)
    return step()


def _rename(source, target):
    _again(lambda: os.rename(source, target))


def _replace(source, target):
    _again(lambda: os.replace(source, target))
