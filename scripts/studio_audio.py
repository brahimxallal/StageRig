"""Networks, separated instruments and FFmpeg for the song worker. Runs only in the separately installed add-on.

python studio_audio.py check                    is everything there that a song needs
python studio_audio.py cards                    what else could separate instruments on this PC
python studio_audio.py probe <card> <file>      does it, and how fast. "cpu" writes the right answer into the file
"""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import zipfile

# The embedded Python knows neither folder. They come last, so nothing in them can hide a real package.
sys.path += [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
# ruff: noqa: E402
import numpy as np

RATE = 44100
STEMS = ("drums", "bass", "other", "vocals", "guitar", "keys")
BEATS = ("logmel.onnx", "beat_this_small0.onnx")
CHORDS = "lv_chordia.onnx"
SEPARATOR = "htdemucs_6s_fp16weights.onnx"  # The only one that is worth a graphics card. The others take seconds per song.
TOOLS = Path(sys.executable).parent
SIZE = 343980  # Fixed input of the separation network.
OVERLAP = SIZE // 4
FAST = 6000  # MB that must be free for the fast way to load that network.
PART = 40  # Parts of a song of four minutes. The first one also takes the time to load.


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


def little_memory():
    """Whether the separator has to load without ONNX Runtime's folding of constants.

    That needs 5 GB for a moment, on a graphics card too, because it comes before the card gets anything. Without it 1.25 GB
    are enough and the sound is the same, but each part takes about 1.5 times as long. Measured with the pinned file by
    tests/song_check.py --cost.
    """
    left = free_memory()
    return left is not None and left < FAST


_catalog, _joined = None, set()  # What Windows ML gives out must not outlive its catalog, so that stays with the process.


def vendors():
    """The programs by NVIDIA, AMD and Intel for this PC's graphics card that Windows has already, by name in small letters.

    Windows ML could also download them from the Store for the whole PC. Third Hand doesn't do that by itself."""
    global _catalog
    import windowsml

    _catalog = _catalog or windowsml.EpCatalog()
    return {one.name.lower(): one for one in _catalog.find_all_providers()
            if one.ready_state != windowsml.EpReadyState.NotPresent}


def _use_vendor(ort, options, card):
    """Let one of them do the work. All cards of one maker at once would be refused, so it gets the fastest."""
    one = vendors()[card.lower()]
    if one.name not in _joined:
        one.ensure_ready()  # It is on this PC, so this only joins it to the process.
        ort.register_execution_provider_library(one.name, one.library_path)
        _joined.add(one.name)
    found = [d for d in ort.get_ep_devices() if d.ep_name == one.name and d.device.type == ort.OrtHardwareDeviceType.GPU]
    options.add_provider_for_devices([min(found, key=lambda d: int(d.device.metadata.get("DxgiHighPerformanceIndex", 99)))], {})


def session_for(name, card="", threads=2, small=False, many=5):
    """A network ready to run. `card` is "" for the processor, "dml" for DirectML, or the name of a vendor's program.
    `many`: how many of the five chord networks, which otherwise all listen."""
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.enable_mem_pattern = False  # DirectML refuses to start with it.
    # The arena keeps everything a run needed, also while the separation waits for Live. Without it the separator
    # holds less between two parts, and each part takes as long. For the other networks run() empties it: without it they
    # take up to twice as long.
    options.enable_cpu_mem_arena = name != SEPARATOR
    more = {"disabled_optimizers": ["ConstantFolding"]} if small else {}
    if card in ("", "dml"):
        # DirectML only this way. As a device of the options, a card that can't start would end the whole process.
        more["providers"] = ["DmlExecutionProvider"] * bool(card) + ["CPUExecutionProvider"]
    else:
        _use_vendor(ort, options, card)
    model = str(TOOLS / name)
    if name == CHORDS:
        from song_chords import cut

        model = cut((TOOLS / name).read_bytes(), many)
    session = ort.InferenceSession(model, options, **more)
    session.disable_fallback()
    if card and session.get_providers()[0].lower() == "cpuexecutionprovider":  # It falls back without a word.
        raise RuntimeError("The graphics card can't be used")
    return session


def _why(error, card):
    return "gpu" if card else "memory" if _no_memory(error) else "failed"


class Networks:
    """Loaded networks. `networks(name)` runs like a session, but a long run can be stopped in the middle."""

    def __init__(self, provider="cpu", threads=2):
        self.card, self.threads = "" if provider == "cpu" else provider or "", threads
        self.gentle = False  # Live is playing: one thread, and the graphics card belongs to Live.
        self.small = False   # The fast way to separate ran out of memory in the middle.
        self._loaded, self._lock, self._run = {}, threading.Lock(), None

    def load(self, name):
        """(session, the graphics card it runs on or "")"""
        key = name, self.gentle
        with self._lock:
            if key not in self._loaded:
                self._loaded.pop((name, not self.gentle), None)  # Two copies of the separator would not fit.
                # Three chord networks name nearly as many chords right as five. The same number for every song of a PC.
                more = {"many": 5 if self.threads > 2 else 3} if name == CHORDS else {}
                threads = 1 if self.gentle else self.threads
                small = name == SEPARATOR and (self.small or little_memory())
                card = self.card if name == SEPARATOR and not small and not self.gentle else ""
                try:
                    try:
                        session = session_for(name, card, threads, small, **more)
                    except Exception as error:
                        if small or card or name != SEPARATOR or not _no_memory(error):
                            raise
                        session = session_for(name, "", threads, True)  # Something else took the memory meanwhile.
                except Exception as error:
                    raise Trouble(_why(error, card)) from None
                self._loaded[key] = session, card
            return self._loaded[key]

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
            if self.name != SEPARATOR:  # Else the beat network alone holds 700 MB as long as Third Hand is open, beside Live.
                options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")
            self.wait()
            session, card = self.networks.load(self.name)
            try:
                answer = session.run(outputs, feed, options)
                if card and not np.isfinite(answer[0]).all():
                    raise ArithmeticError("The graphics card gave no numbers")
                return answer
            except Exception as error:
                if self.name == SEPARATOR and not card and not self.networks.small and _no_memory(error):
                    session = None
                    self.networks.forget()
                    self.networks.small = True  # The same part once more, the way that needs little.
                elif not options.terminate:
                    raise Trouble(_why(error, card)) from None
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
        with np.load(io.BytesIO(done.read_bytes()), allow_pickle=False) as note:  # NumPy leaves a damaged file open.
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

    broken = []  # For FFmpeg an error in `blocks` is the end of the sound, and it would finish half a song.

    def given():
        try:
            yield from blocks
        except Exception as error:
            broken.append(error)

    def feed():
        try:
            with process.stdin:
                for block in given():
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
            yield np.frombuffer(sound, "<i2").reshape(-1, 2)
        code = process.wait(30)
        if broken:
            raise broken[0]
        if code:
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


def question():
    """The sound with which every graphics card is tested: a bass, a beat and high tones, the length of one part."""
    t = np.arange(SIZE) / RATE
    left = (0.2 * np.sin(2 * np.pi * 110 * t) + 0.1 * np.sin(2 * np.pi * 440 * t) * (t % 1 < 0.5)
            + 0.3 * np.exp(-60 * (t % 0.5)) * np.sin(2 * np.pi * 90 * t))
    return np.stack([left, 0.8 * left + 0.05 * np.sin(2 * np.pi * 3000 * t) * np.exp(-30 * (t % 0.25))])[None].astype("f")


def probe(card, file):
    """How many seconds a song of four minutes would take. Raises if the sound isn't what the processor makes of it."""
    if little_memory():
        raise Trouble("memory")
    began = time.perf_counter()
    session, sound = session_for(SEPARATOR, "" if card == "cpu" else card), question()
    session.run(["stems"], {"mix": sound})  # A card also has to get used to the network.
    first = time.perf_counter()
    stems = session.run(["stems"], {"mix": sound})[0][0]
    part = time.perf_counter() - first
    # How loud every instrument is in each tenth of a second. Two processors differ by less than a millionth.
    loud = np.sqrt((stems[..., : SIZE // 4410 * 4410].reshape(6, 2, -1, 4410) ** 2).mean(-1))
    if card == "cpu":
        with open(file, "wb") as out:
            np.save(out, loud)
    elif not abs(loud - np.load(file, allow_pickle=False)).max() < 0.002:  # Also true for what is no number.
        raise ArithmeticError("The sound is wrong")
    return round(first - began + part * PART, 1)


def main(what, *more):
    if what == "check":
        from yt_dlp import YoutubeDL  # noqa: F401

        for name in BEATS + (CHORDS,) * (TOOLS / CHORDS).exists():
            session_for(name)
        return
    try:
        answer = {"cards": sorted(vendors())} if what == "cards" else {"seconds": probe(*more)}
    except Exception as error:
        answer = {"error": error.code if isinstance(error, Trouble) else f"{type(error).__name__}: {error}"[:200]}
    print("RESULT " + json.dumps(answer), flush=True)  # ONNX Runtime also writes here.


if __name__ == "__main__":
    main(*sys.argv[1:])
