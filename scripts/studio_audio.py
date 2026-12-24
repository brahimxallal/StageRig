"""Networks, separated instruments and FFmpeg for the song worker. Runs only in the separately installed add-on.

python studio_audio.py probe    does DirectML start on this graphics card
python studio_audio.py check    is everything there that a song needs
"""

import io
import os
from pathlib import Path
import subprocess
import sys
import threading
import zipfile

# The embedded Python knows neither folder. They come last, so nothing in them can hide a real package.
sys.path += [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
# ruff: noqa: E402
import numpy as np

RATE = 44100
STEMS = ("drums", "bass", "other", "vocals", "guitar", "keys")
BEATS = ("logmel.onnx", "beat_this_small0.onnx")
SEPARATOR = "htdemucs_6s_fp16weights.onnx"
TOOLS = Path(sys.executable).parent
SIZE = 343980  # Fixed input of the separation network.
OVERLAP = SIZE // 4
FAST = 6000  # MB that must be free for the fast way to load that network.


class Trouble(Exception):
    """A known reason why something can't be done. The code leads to the sentence for the player."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _no_memory(error):
    """ONNX Runtime has no error of its own for this, only words."""
    words = str(error).lower()
    return isinstance(error, MemoryError) or any(
        w in words for w in ("failed to allocate", "bad allocation", "bad_alloc", "out of memory", "not enough memory"))


def free_memory():
    """MB that are left on this PC, or None where that is not known. This Python can't use studio_device.py."""
    if sys.platform == "win32":
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (name, ctypes.c_uint64) for name in ("total", "free", "pages", "free_pages", "room", "free_room", "more")]

        now = Status(size=ctypes.sizeof(Status))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(now)):
            return min(now.free, now.free_pages) >> 20
        return None
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            return next(int(line.split()[1]) // 1024 for line in f if line.startswith("MemAvailable"))
    except (OSError, StopIteration):
        return None


def small_memory(name, gpu):
    """Whether the separator has to load without ONNX Runtime's optimizations.

    They need 4.7 GB for a moment while it loads and 2.6 GB in every part. Without them it is 1 GB. The sound is the
    same, but each part takes about 1.7 times as long. Measured on Windows by tests/song_check.py --cost.
    """
    left = free_memory()
    return name == SEPARATOR and not gpu and left is not None and left < FAST


def session_for(name, gpu, threads=2, small=False):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.enable_mem_pattern = False
    # The arena keeps everything a run needed, also while the separation waits for Live. Without it the separator
    # holds less between two parts, and each part takes as long.
    options.enable_cpu_mem_arena = name != SEPARATOR
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    if small:
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
    providers = ["DmlExecutionProvider"] * gpu + ["CPUExecutionProvider"]
    session = ort.InferenceSession(str(TOOLS / name), options, providers=providers)
    session.disable_fallback()
    if gpu and session.get_providers()[0] != "DmlExecutionProvider":
        raise RuntimeError("DirectML unavailable")
    return session


def _why(error, gpu):
    return "gpu" if gpu else "memory" if _no_memory(error) else "failed"


class Networks:
    """Loaded networks. `networks(name)` runs like a session, but a long run can be stopped in the middle."""

    def __init__(self, provider="cpu", threads=2):
        self.gpu, self.threads = provider == "dml", threads
        self.gentle = False  # Live is playing: one thread, and the graphics card belongs to Live.
        self.small = False   # The fast way to separate ran out of memory in the middle.
        self._loaded, self._lock, self._run = {}, threading.Lock(), None

    def load(self, name):
        gpu = self.gpu and not self.gentle
        key = name, gpu, 1 if self.gentle else self.threads
        with self._lock:
            if key not in self._loaded:
                for other in [k for k in self._loaded if k[0] == name]:
                    del self._loaded[other]  # Two copies of the separator would not fit.
                small = self.small and name == SEPARATOR and not gpu or small_memory(name, gpu)
                try:
                    try:
                        self._loaded[key] = session_for(*key, small)
                    except Exception as error:
                        if small or gpu or name != SEPARATOR or not _no_memory(error):
                            raise
                        self._loaded[key] = session_for(*key, True)  # Something else took the memory meanwhile.
                except Exception as error:
                    raise Trouble(_why(error, gpu)) from None
            return self._loaded[key], gpu

    def __call__(self, name, wait=lambda: None):
        """`wait` is asked before every run and again after a stop. It raises if the job has ended."""
        return _Network(self, name, wait)

    def stop(self):
        """End the present run. It starts again as soon as its `wait` returns."""
        run = self._run
        if run is not None:
            run.terminate = True

    def forget(self):
        """Give the memory back. The separation needs most of it."""
        with self._lock:
            self.small = False
            self._loaded.clear()


class _Network:
    def __init__(self, networks, name, wait):
        self.networks, self.name, self.wait = networks, name, wait

    def run(self, outputs, feed):
        import onnxruntime as ort

        while True:
            options = self.networks._run = ort.RunOptions()
            self.wait()
            session, gpu = self.networks.load(self.name)
            try:
                return session.run(outputs, feed, options)
            except Exception as error:
                if self.name == SEPARATOR and not gpu and not self.networks.small and _no_memory(error):
                    session = None
                    self.networks.forget()
                    self.networks.small = True  # The same part once more, the way that needs little.
                elif not options.terminate:
                    raise Trouble(_why(error, gpu)) from None
            finally:
                self.networks._run = None


def separate(data, path, network, step=lambda percent: None):
    """Write the six instruments of a recording to `path` as (6, samples, 2). Memory doesn't grow with the song.

    The file is written, not mapped, so what is finished doesn't stay in this process's memory. A separation that
    was ended goes on with the first part that is missing.
    """
    part, done = path.with_name(path.name + ".part"), path.with_name(path.name + ".done")
    length, stride = len(data), SIZE - OVERLAP
    head = io.BytesIO()
    np.lib.format.write_array_header_1_0(head, {"descr": "<i2", "fortran_order": False, "shape": (6, length, 2)})
    head = head.getvalue()
    mark = np.array([length, int(np.abs(data[::1000].astype(np.int32)).sum())])
    begin, tail = 0, None
    try:
        with np.load(done, allow_pickle=False) as note:
            if np.array_equal(note["mark"], mark) and part.stat().st_size == len(head) + 24 * length:
                begin, tail = int(note["next"]), note["tail"]
    except (OSError, EOFError, ValueError, KeyError, zipfile.BadZipFile):
        pass
    fade = np.linspace(0, 1, OVERLAP, dtype="f")
    try:
        with open(part, "r+b" if begin else "wb") as file:
            if not begin:
                done.unlink(missing_ok=True)
                file.write(head)
                file.truncate(len(head) + 24 * length)
            for start in range(begin, length, stride):
                step(100 * start / length)
                frames = data[start : start + SIZE]
                block = np.zeros((1, 2, SIZE), "f")
                block[0, :, : len(frames)] = frames.T / 32768
                sound = network.run(["stems"], {"mix": block})[0][0]
                if tail is not None:
                    sound[:, :, :OVERLAP] = sound[:, :, :OVERLAP] * fade + tail * (1 - fade)
                end = min(start + SIZE, length)
                for row in range(6):
                    file.seek(len(head) + 4 * (row * length + start))
                    file.write(_short(sound[row, :, : end - start] * 32767).T.tobytes())
                if end == length:
                    break
                tail = sound[:, :, SIZE - OVERLAP :].copy()
                file.flush()  # The note must not be ahead of the sound.
                with open(done.with_name(done.name + ".new"), "wb") as note:
                    np.savez(note, mark=mark, next=start + stride, tail=tail)
                os.replace(note.name, done)
    except OSError:  # A full disk. What is there would only keep it full.
        for left in (part, done):
            left.unlink(missing_ok=True)
        raise
    finally:
        done.with_name(done.name + ".new").unlink(missing_ok=True)
    part.replace(path)
    done.unlink(missing_ok=True)


def _short(x):
    return np.clip(np.rint(x), -32768, 32767).astype("<i2")


class Mix:
    """Some of the separated instruments together. Slices like a recording and reads only what is asked for."""

    def __init__(self, stems, names):
        self.stems, self.rows = stems, [STEMS.index(name) for name in names]

    def __len__(self):
        return self.stems.shape[1]

    def __getitem__(self, part):
        return _short(sum(self.stems[row, part].astype(np.int32) for row in self.rows))


def ffmpeg(options, blocks, check=lambda: None):
    """Run FFmpeg on an iterable of bytes and yield its output as 16-bit stereo. `check` may raise to end it."""
    name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    program = TOOLS / name if (TOOLS / name).exists() else name
    process = subprocess.Popen(
        [program, "-v", "error", "-protocol_whitelist", "pipe", *options, "-f", "s16le", "-ac", "2", "-ar", str(RATE), "pipe:1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    def feed():
        try:
            with process.stdin:
                for block in blocks:
                    process.stdin.write(block)
        except (OSError, ValueError):
            pass  # It ended early. The exit code tells.

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        while True:
            check()
            sound = process.stdout.read(1 << 18)
            if not sound:
                break
            yield np.frombuffer(sound[: len(sound) // 4 * 4], "<i2").reshape(-1, 2)
        if process.wait(30):
            raise Trouble("audio")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        writer.join(5)
        process.stdout.close()


def pitched(blocks, half_tones, check=lambda: None):
    """The same music higher or lower. The filter moves everything by a few milliseconds, which is taken back."""
    raw = ["-f", "s16le", "-ar", str(RATE), "-ac", "2", "-i", "pipe:0", "-af", f"rubberband=pitch={2 ** (half_tones / 12):.9f}"]
    click = np.rint(12000 * np.exp(-np.arange(300) / 60) * np.sin(np.arange(300) * 0.6)).astype("<i2")
    test = np.zeros((RATE * 6, 2), "<i2")
    begins = range(RATE // 2, RATE * 5, RATE // 2)
    for a in begins:
        test[a : a + 300] = click[:, None]
    back = np.concatenate(list(ffmpeg(raw, [test.tobytes()], check)))
    late = []
    for a in begins:
        level = abs(back[a - 3000 : a + 6000, 0].astype(int))
        late.append(int(np.argmax(level > 0.3 * level.max())) - 3000)
    late = int(np.median(late))
    if late < 0:
        yield np.zeros((-late, 2), "<i2")
    for block in ffmpeg(raw, (memoryview(b).cast("B") for b in blocks), check):
        yield block[max(0, late) :]
        late = max(0, late - len(block))


if __name__ == "__main__":
    if sys.argv[1:] == ["probe"]:
        if os.getenv("STAGERIG_FORCE_CPU") == "1":
            sys.exit(1)
        mel = session_for(BEATS[0], True).run(None, {"audio": np.zeros((1, 2205), "f")})[0]
        if not mel.size or not np.isfinite(mel).all():
            sys.exit(1)
    elif sys.argv[1:] == ["check"]:
        from yt_dlp import YoutubeDL  # noqa: F401

        for name in BEATS:
            session_for(name, False)
