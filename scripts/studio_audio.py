"""Networks, separated instruments and FFmpeg for the song worker. Runs only in the separately installed add-on.

python studio_audio.py probe    does DirectML start on this graphics card
python studio_audio.py check    is everything there that a song needs
"""

import os
from pathlib import Path
import subprocess
import sys
import threading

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


class Trouble(Exception):
    """A known reason why something can't be done. The code leads to the sentence for the player."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def session_for(name, gpu, threads=2):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.enable_mem_pattern = False
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    providers = ["DmlExecutionProvider"] * gpu + ["CPUExecutionProvider"]
    session = ort.InferenceSession(str(TOOLS / name), options, providers=providers)
    session.disable_fallback()
    if gpu and session.get_providers()[0] != "DmlExecutionProvider":
        raise RuntimeError("DirectML unavailable")
    return session


class Networks:
    """Loaded networks. `networks(name)` runs like a session, but a long run can be stopped in the middle."""

    def __init__(self, provider="cpu", threads=2):
        self.gpu, self.threads = provider == "dml", threads
        self.gentle = False  # Live is playing: one thread, and the graphics card belongs to Live.
        self._loaded, self._lock, self._run = {}, threading.Lock(), None

    def load(self, name):
        gpu = self.gpu and not self.gentle
        key = name, gpu, 1 if self.gentle else self.threads
        with self._lock:
            if key not in self._loaded:
                try:
                    self._loaded[key] = session_for(*key)
                except Exception:
                    raise Trouble("gpu" if gpu else "failed") from None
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
            except Exception:
                if not options.terminate:
                    raise Trouble("gpu" if gpu else "failed") from None
            finally:
                self.networks._run = None


def separate(data, path, network, step=lambda percent: None):
    """Write the six instruments of a recording to `path` as (6, samples, 2). Memory doesn't grow with the song."""
    part = path.with_name(path.name + ".part")
    try:
        stems = np.lib.format.open_memmap(part, mode="w+", dtype="<i2", shape=(6, len(data), 2))
        fade = np.linspace(0, 1, OVERLAP, dtype="f")
        tail = None
        for start in range(0, len(data), SIZE - OVERLAP):
            step(100 * start / len(data))
            frames = data[start : start + SIZE]
            block = np.zeros((1, 2, SIZE), "f")
            block[0, :, : len(frames)] = frames.T / 32768
            sound = network.run(["stems"], {"mix": block})[0][0]
            if tail is not None:
                sound[:, :, :OVERLAP] = sound[:, :, :OVERLAP] * fade + tail * (1 - fade)
            end = min(start + SIZE, len(data))
            stems[:, start:end] = _short(sound[:, :, : end - start] * 32767).transpose(0, 2, 1)
            if end == len(data):
                break
            tail = sound[:, :, SIZE - OVERLAP :].copy()
        stems.flush()
        del stems  # Windows can't rename a file that is still mapped.
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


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
