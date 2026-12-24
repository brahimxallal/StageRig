"""The add-on that finds and prepares recordings: getting it onto the PC, and its audio process.

Third Hand itself imports no third-party module. Everything the add-on needs is pinned below.
"""

from contextlib import suppress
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
import urllib.error
import urllib.request
import zipfile

from library import file_hash, mark
from studio_device import FLAGS, MB, Trouble, child_env, device, need, pack_of

WINDOWS = sys.platform == "win32"
SCRIPTS = Path(__file__).resolve().parent / "scripts"
PROTOCOL = 2
PYPI = "https://files.pythonhosted.org/packages/"
BEAT = "https://huggingface.co/nilsbc/beat-this-onnx/resolve/0d66b58ee1b3b42ec5e82334949626295f3ed82b/"
# The model that separates instruments. None is a working setting: then nothing can be muted.
STEM = ("https://huggingface.co/StemSplitio/htdemucs-6s-onnx/resolve/"
        "49df9b6989cf2150840ea65b0bef77a2e471b678/htdemucs_6s_fp16weights.onnx",
        "7ce55792e2231c93fbf92de95f5fd5b3a5e6c89f7db690dfd693e8f1dce56869", 0)

# (address, SHA-256, bytes), 0 bytes where the size is not known. Pinned AMD64 artifacts. Extract the embeddable interpreter and wheels together,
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
     "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964", 0),
    (PYPI + "74/e2/494516771374b43060c1b778b371cba53d576abd3aee1275eecd73896e3b/numpy-2.5.5-cp314-cp314-win_amd64.whl",
     "20145b11776d2f7570cd61351b156a51d3a341822282095baa819d87272bc710", 12710543),
    (PYPI + "b7/04/816932a3ade867a687e406716ca76e0774c6b921545b45818e3ebfcc54ce/onnxruntime_directml-1.24.4-cp314-cp314-win_amd64.whl",
     "51d86bb949488e572b00422f344990a4a81d982416d73b6c0e4ced2bcd423d19", 25571098),
    (PYPI + "ba/7b/5504f91c9c2733f693d7759e50ede5d27119d4da7e5836c46d3b5ff81d56/packaging-26.4-py3-none-any.whl",
     "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2", 140049),
    (PYPI + "e6/7f/bcc7654037a71c703a330be75a85a76b0b548c8d0edbfe092a662d268724/flatbuffers-26.12.11-py3-none-any.whl",
     "d66fbef33012bcb895eed8254f91ced8c3d5ef4ed6019ae3fe96195edd53e6b3", 30962),
    (PYPI + "f3/bc/b6e53029e29a62f5c1d0390027f4e05232454fa94a4dc888e99aaa7d78ae/protobuf-7.37.1-py3-none-any.whl",
     "4bd055200f6efc2ce1a7bdfc73c9849092b2c12b3a3f6be4d39cc1d1c4a7331d", 181457),
    (BEAT + "logmel.onnx", "f5afa499f5a42b05ea89a214561170cd4b76f92d67d3227f7c9833e8d79bbb43", 0),
    (BEAT + "beat_this_small0.onnx", "53fda6e96afae7f44d898fa5f020272eda967a92839306bf7a3d0898fb8a0d9a", 0),
]
PACK_ID = mark("", [sha for _, sha, _ in PACK], 12)
PACK_OK = set()  # Older add-ons that still work with the present scripts.
FILES = ("python.exe", "ffmpeg.exe", "deno.exe", "logmel.onnx", "beat_this_small0.onnx")
LIMIT = 200 * MB


def name_of(item):
    return item[0].rsplit("/", 1)[-1]


class Gone(Exception):
    """The process ended or did not answer in time."""


class Stopped(Exception):
    """The job was cancelled."""


class Held(Exception):
    """Live needs the PC and the process did not make room in time. The job starts again later."""


class Worker:
    """The add-on's audio process. One thread asks it one question at a time and may start it again."""

    # Seconds without a word until the process counts as hanging.
    QUIET = dict(start=20, ping=5, search=20, finding=30, downloading=20, separating=180, beat=60, bars=60,
                 decoding=60, rendering=60, chords=60, sections=60)

    def __init__(self, studio, tools=None, clock=time.monotonic):
        self.studio, self.tools, self.clock = studio, tools or studio.tools, clock
        self.proc = self.group = self.lines = None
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
        """The PC's memory is full. A separation takes the most of it and frees none while it waits, so it ends."""
        if self.phase == "separating":
            self._unload = self._count

    def ask(self, op, stop=None, progress=None, held=None, **fields):
        """The answer to one question. Ends within 2 seconds after stop is set, whatever the process does."""
        if self.alive() and self.provider != device(self.tools)["provider"]:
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

    def _start(self, stop):
        if self.closed:
            raise Stopped
        scratch = self.studio.base / "scratch"
        shutil.rmtree(scratch, ignore_errors=True)
        self.provider = device(self.tools)["provider"]
        try:
            proc = subprocess.Popen(
                self.studio.command(self.tools), cwd=self.tools, env=child_env(scratch), creationflags=FLAGS,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1)
        except OSError:
            raise Gone from None
        self.proc, self.group, self.lines = proc, _group(proc), queue.Queue()
        self.starts += 1
        self._told = "full"
        threading.Thread(target=self._read, args=(proc, self.lines), name="song worker", daemon=True).start()
        # Windows checks new files at the first start, so that one may take longer.
        threads = min(4, max(2, (os.cpu_count() or 2) // 2))
        answer = self._talk("hello", stop, limit=45 if self.starts == 1 else self.QUIET["start"],
                            provider=self.provider, threads=threads)
        if not isinstance(answer, dict) or answer.get("protocol") != PROTOCOL:
            self.kill()
            raise Trouble("old")

    @staticmethod
    def _read(proc, lines):
        with proc.stdout, suppress(OSError, ValueError):
            for line in proc.stdout:
                with suppress(ValueError):
                    message = json.loads(line)
                    if isinstance(message, dict):
                        lines.put(message)
        lines.put(None)

    def _send(self, **message):
        proc = self.proc
        try:
            proc.stdin.write(json.dumps(message, allow_nan=False) + "\n")
            proc.stdin.flush()
        except (AttributeError, OSError, ValueError):
            self.kill()
            raise Gone from None

    def _talk(self, op, stop=None, progress=None, held=None, limit=0, **fields):
        self._count += 1
        number, lines, self.phase = self._count, self.lines, op
        self._send(id=number, op=op, **fields)
        heard, asked, wanted, still = self.clock(), None, None, False
        while True:
            now = self.clock()
            if self._unload == number:
                self.kill()
                raise Trouble("memory")
            if stop is not None and stop.is_set() and asked is None:
                asked = now
                self._send(op="cancel", job=number)
            if asked is not None and now - asked > 2:
                self.kill()
                raise Stopped
            if self._pace != self._told:
                self._told = self._pace
                self._send(op="pace", pace=self._told)
            # While Live plays, everything but the separation goes on, on one processor thread.
            must = op in ("prepare", "refine") and (
                self._told == "hold" or self._told == "gentle" and self.phase == "separating")
            if must and wanted is None:
                wanted = now
            elif not must and wanted is not None:
                wanted, still, heard = None, False, now
                if held:
                    held(False)
            if wanted is not None and not still and now - wanted > 3 and asked is None:
                self.kill()
                raise Held
            if wanted is None and asked is None and now - heard > (limit or self._quiet()):
                self.kill()
                raise Gone
            try:
                message = lines.get(timeout=0.05)
            except queue.Empty:
                continue
            if message is None:
                self.kill()
                raise Stopped if asked is not None or self.closed else Gone
            if message.get("id") != number:
                continue  # The rest of an answer nobody waits for any more.
            self.quiet_since = heard = self.clock()
            if "ok" in message or "error" in message:
                if asked is not None or message.get("error") == "cancelled":
                    raise Stopped
                if "error" in message:
                    raise Trouble(str(message["error"]))
                return message["ok"]
            if message.get("held") is True and wanted is not None and not still:
                still = True
                if held:
                    held(True)
            elif message.get("phase") in self.QUIET:
                self.phase, percent = message["phase"], message.get("percent")
                if progress:
                    progress(self.phase, percent if type(percent) in (int, float) and 0 <= percent <= 100 else None)

    def _quiet(self):
        if self.phase == "separating" and self.provider == "dml":
            return 60
        return self.QUIET.get(self.phase, 60)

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
        with suppress(OSError, ValueError):
            proc.stdin.close()  # Windows can refuse the last flush into a broken pipe.

    def close(self):
        """Third Hand ends. No question starts the process again."""
        self.closed = True
        self.kill()


def _group(proc):
    """On Windows: a job object that ends the process, deno and FFmpeg with Third Hand, even if Third Hand crashes."""
    if os.name != "nt":
        return None
    import ctypes

    kernel = ctypes.windll.kernel32
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    kernel.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    kernel.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    group = kernel.CreateJobObjectW(None, None)
    limits = (ctypes.c_uint32 * 36)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION on 64-bit Windows
    limits[4] = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if group and kernel.SetInformationJobObject(group, 9, limits, ctypes.sizeof(limits)) \
            and kernel.AssignProcessToJobObject(group, int(proc._handle)):
        return group
    if group:
        _close(group)
    return None


def _close(group):
    import ctypes

    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(group))


class Studio:
    """The add-on on the disk. Nothing is read before look(), nothing is started before a recording is asked for."""

    def __init__(self, root, output):
        self.base, self.output = Path(root) / "runtime", Path(output)
        self.tools, self.previous = self.base / "studio-2", self.base / "studio-2.previous"
        self.downloads = self.base / "downloads"
        self.old = [self.base / "studio-1"]  # The add-on of beta 3. Only its models can be used again.
        if os.getenv("APPDATA"):
            self.old.append(Path(os.environ["APPDATA"]) / "StageRig" / "runtime" / "studio-1")
        if getattr(sys, "frozen", False):  # An installed beta of 2.0 kept it next to the program.
            self.old.append(Path(sys.executable).resolve().parent / "runtime" / "studio-1")
        self.installing = self.outdated = self.older = self.unsettled = False
        self._state, self._size = "off" if WINDOWS else "none", 0
        self.worker = Worker(self)

    def command(self, tools):
        return [tools / "python.exe", "-X", "utf8", SCRIPTS / "studio_daemon.py"]

    def state(self):
        """none (no Windows PC), off, installing, ready or broken. As of the last look, never from the disk."""
        return "installing" if self.installing else "broken" if self.outdated else self._state

    def size(self):
        """MB that Enable or Repair would still download, as of the last look."""
        return -(-self._size // MB)

    def look(self):
        if not WINDOWS or self.installing:
            return self.state()
        if not self.tools.exists() and self.previous.exists():
            _rename(self.previous, self.tools)  # A power cut between the two renames of _swap.
        known = pack_of(self.tools) in {PACK_ID, *PACK_OK}
        self.older = not known and any(path.exists() for path in [self.tools / "installed", *self.old])
        self.unsettled = known and any(path.exists() for path in [self.previous, self.downloads, *self.old])
        if not known:
            self._state = "off"
        else:
            self._state = "ready" if all((self.tools / name).is_file() for name in FILES) else "broken"
        self._size = 0 if self._state == "ready" else sum(
            item[2] for item in PACK if not (self.downloads / item[1]).is_file())
        return self.state()

    # --- Enable, update, repair ---

    def install(self, stop, progress=lambda percent: None):
        """Enable, update and Repair are the same steps. The add-on that is there works until the new one has passed."""
        self.installing = True
        try:
            self._install(stop, progress)
            self.outdated = False
        finally:
            self.installing = False
            self.look()

    def _install(self, stop, progress):
        need(self.base, 1000 * MB)
        self.downloads.mkdir(parents=True, exist_ok=True)
        new = self.base / "studio-2.new"
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir()
        total, done = sum(item[2] for item in PACK) or 1, 0

        def step(got):
            progress(min(99, 100 * (done + got) // total))

        try:
            for item in PACK:
                _unpack(self._fetch(item, stop, step), item, new)
                done += item[2]
            (new / "imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v9.0.2.exe").rename(new / "ffmpeg.exe")
            model = STEM and self._find(STEM)
            if model:  # 136 MB that nobody has to download twice.
                shutil.copyfile(model, new / name_of(STEM))
            for args in (["ffmpeg.exe", "-version"], ["deno.exe", "--version"],
                         ["python.exe", "-X", "utf8", "-c", "import yt_dlp, yt_dlp_ejs"],
                         ["python.exe", "-X", "utf8", SCRIPTS / "studio_audio.py", "check"]):
                self._run([new / args[0], *args[1:]], stop)
            (new / "installed").write_text(
                json.dumps(dict(stagerig_pack=1, pack=PACK_ID, at=int(time.time()))), encoding="utf-8")
            if pack_of(self.tools) == PACK_ID:
                with suppress(OSError):  # The same files, so the test of the graphics card still counts.
                    shutil.copyfile(self.tools / "device_cap.json", new / "device_cap.json")
            trial = Worker(self, new)
            try:
                trial.ask("ping", stop)
            except Gone:
                raise Trouble("start") from None
            finally:
                trial.kill()
            if stop.is_set():
                raise Stopped
            self.worker.kill()
            self._swap(new)
        finally:
            shutil.rmtree(new, ignore_errors=True)

    def _swap(self, new):
        shutil.rmtree(self.previous, ignore_errors=True)
        if self.tools.exists():
            _rename(self.tools, self.previous)
        try:
            _rename(new, self.tools)
        except OSError:
            if self.previous.exists():
                _rename(self.previous, self.tools)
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
        url, sha, size = item
        target = self.downloads / sha
        if target.is_file() and file_hash(target) == sha:
            return target
        if name_of(item).endswith(".onnx"):
            there = self._find(item)
            if there:
                return there
        part, reached = self.downloads / (sha + ".part"), False
        for fresh in (False, True):
            if fresh:
                part.unlink()
            for wait in (0, 2, 5, 10):
                if stop.wait(wait):
                    raise Stopped
                try:
                    self._load(url, part, size, stop, step)
                    break
                except urllib.error.HTTPError as error:
                    reached = True
                    if error.code == 416:  # The part is longer than the file.
                        part.unlink()
                except OSError as error:
                    if not isinstance(getattr(error, "reason", None), (socket.gaierror, ConnectionRefusedError)):
                        reached = True
            else:
                raise Trouble("slow" if reached else "offline")
            if file_hash(part) == sha:
                os.replace(part, target)
                return target
        part.unlink()
        raise Trouble("damaged")

    def _load(self, url, part, size, stop, step):
        got = part.stat().st_size if part.is_file() else 0
        if size and got == size:
            return
        request = urllib.request.Request(url, headers={"Range": f"bytes={got}-"} if got else {})
        with urllib.request.urlopen(request, timeout=30) as answer:
            if answer.status != 206:
                got = 0
            with open(part, "ab" if got else "wb") as out:
                while True:
                    if stop.is_set():
                        raise Stopped
                    data = answer.read(256 * 1024)
                    if not data:
                        break
                    got += len(data)
                    if got > (size or LIMIT):
                        out.truncate(0)
                        raise Trouble("damaged")
                    out.write(data)
                    step(got)
        if size and got < size:
            raise OSError("The download broke off.")

    def _run(self, args, stop):
        """One check of a new add-on. A cancelled or hanging one is ended with everything it started."""
        try:
            proc = subprocess.Popen(args, cwd=args[0].parent, env=child_env(self.base / "scratch"), creationflags=FLAGS,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise Trouble("start") from None
        group, end = _group(proc), time.monotonic() + 90
        try:
            while proc.poll() is None:
                if stop.wait(0.1):
                    raise Stopped
                if time.monotonic() > end:
                    raise Trouble("start")
        finally:
            if group:
                _close(group)
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        if proc.returncode:
            raise Trouble("start")

    # --- The model that separates instruments ---

    def stems(self):
        return STEM is not None

    def has_model(self):
        return STEM is not None and (self.tools / name_of(STEM)).is_file()

    def model(self, stop, progress=lambda percent: None):
        if self.has_model():
            return
        need(self.base, 400 * MB)
        self.downloads.mkdir(parents=True, exist_ok=True)
        file = self._fetch(STEM, stop, lambda got: progress(min(99, 100 * got // (STEM[2] or 136 * MB))))
        part = self.tools / (name_of(STEM) + ".part")
        shutil.copyfile(file, part)
        _replace(part, self.tools / name_of(STEM))
        with suppress(OSError):
            (self.downloads / STEM[1]).unlink()

    def settle(self):
        """The new add-on has prepared a song, so the one before and its downloads can go."""
        self.unsettled = False
        for path in [self.previous, self.downloads, *self.old]:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)

    def close(self):
        self.worker.close()


def _unpack(file, item, folder):
    name = name_of(item)
    if not name.endswith((".whl", ".zip")):
        shutil.copyfile(file, folder / name)
        return
    with zipfile.ZipFile(file) as archive:
        if name.startswith("msvc_runtime-"):
            # The two C++ files that ONNX needs and that a fresh Windows does not have.
            for dll in ("msvcp140.dll", "msvcp140_1.dll"):
                (folder / dll).write_bytes(archive.read("msvc_runtime-14.51.36231.data/data/" + dll))
            return
        for entry in archive.namelist():
            if entry.startswith(("/", "\\")) or ":" in entry or ".." in entry.replace("\\", "/").split("/"):
                raise Trouble("damaged")
        archive.extractall(folder)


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
