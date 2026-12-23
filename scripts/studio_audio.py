"""Local DirectML and CPU inference. Only the separately installed Cover Studio runs this script."""

import os
import json
from pathlib import Path
import sys
import wave

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
import numpy as np
from studio_device import device, save_device


RATE = 44100
STEMS = ("drums", "bass", "other", "vocals", "guitar", "keys")


class Trouble(Exception):
    """A reason the player can understand. The text is one of the codes of the host."""


_warm = {}


TOOLS=Path(sys.executable).parent


def session_for(name,gpu):
    import onnxruntime as ort
    options=ort.SessionOptions()
    options.intra_op_num_threads=min(4,max(2,(os.cpu_count() or 2)//2))
    options.inter_op_num_threads=1
    options.enable_mem_pattern=False
    options.execution_mode=ort.ExecutionMode.ORT_SEQUENTIAL
    providers=["CPUExecutionProvider"]
    if gpu:
        providers.insert(0,"DmlExecutionProvider")
    session=ort.InferenceSession(str(TOOLS/name),options,providers=providers)
    session.disable_fallback()
    if gpu and session.get_providers()[0]!="DmlExecutionProvider":
        raise RuntimeError("DirectML unavailable")
    return session


def release_models():
    import gc
    _warm.clear()
    gc.collect()


class GPUModel:
    def __init__(self,name):
        self.session=session_for(name,True)

    def get_providers(self):
        return self.session.get_providers()

    def run(self,*args):
        try:
            return self.session.run(*args)
        except Exception:
            gpu_failed()


def gpu_failed():
    # Discard the entire driver context. The supervisor replays once on CPU.
    save_device(TOOLS,"cpu","DirectML inference failed")
    os._exit(71)


def model(name):
    if name in _warm:
        return _warm[name]
    if device(TOOLS)["provider"]=="dml":
        try:
            session=GPUModel(name)
        except Exception:
            gpu_failed()
    else:
        session=session_for(name,False)
    if name in ("logmel.onnx","beat_this_small0.onnx"):
        _warm[name]=session
    return session


def peaks(logits):
    # The Beat This! export predicts 50 frames/s. Keep local peaks within +/- 3 frames.
    frames = logits.ravel()
    windows = np.lib.stride_tricks.sliding_window_view(np.pad(frames, 3), 7)
    return np.flatnonzero((frames > 0) & (windows.argmax(axis=1) == 3))


def refine(samples, frame):
    """Find a clear attack near the 20 ms prediction without chasing other beats."""
    center = frame * RATE // 50
    radius, width = RATE // 40, RATE // 200
    start = max(0, center - radius - width)
    region = samples.reshape(-1, 2)[start:center + radius + width]
    if len(region) <= 2 * width:
        return frame / 50
    level = np.abs(region.astype(np.float32)).max(axis=1)
    total = np.concatenate(([0], np.cumsum(level)))
    energy = total[width:] - total[:-width]
    index = int(np.argmax(energy[width:] - energy[:-width]))
    before, after = energy[index], energy[index + width]
    if after < 2 * before or after < 10 * width:
        return frame / 50
    # A clean preceding silence gives an exact onset even if the transient ramps up.
    if not np.any(level[index:index + width // 2]):
        audible = np.flatnonzero(level[index:index + 2 * width])
        return (start + index + int(audible[0])) / RATE
    return (start + index + width) / RATE


def estimate(source):
    with wave.open(source, "rb") as audio:
        data = np.frombuffer(audio.readframes(RATE * 60), "<i2")
    # Stereo 44.1 kHz to mono 22.05 kHz.
    mono = data[:data.size // 4 * 4].reshape(-1, 4).mean(axis=1, dtype=np.float32) / 32768
    if len(mono) < 22050:
        return None, None
    mel = model("logmel.onnx").run(None, {"audio": mono[None]})[0]
    tracker = model("beat_this_small0.onnx")
    chunks = []
    for start in range(0, len(mel), 1500):
        block = mel[start:start + 1500]
        if len(block) < 50:
            break
        chunks.append(tracker.run(None, {"mel": block[None]}))
    beats, downs = (peaks(np.concatenate(group, axis=1)) for group in zip(*chunks))
    if len(beats) < 5:
        return None, None
    # Use several beats per estimate to reduce frame quantization noise.
    width = min(16, len(beats) // 2)
    spans = beats[width:] - beats[:-width]
    bpm = round(float(3000 * width / np.median(spans)), 1)
    if not len(downs):
        return bpm, None
    first = int(beats[np.abs(beats - downs[0]).argmin()])
    return bpm, refine(data, first)


def suggest_sections(source, bpm, downbeat):
    """Compare four-bar phrases in the original mix, before muting instruments."""
    bar = RATE * 240 / bpm
    start = round(downbeat * RATE)
    window = np.hanning(2048)
    bands = np.unique(np.geomspace(2, 900, 36).astype(int))
    features = []
    with wave.open(source, "rb") as audio:
        bars = int((audio.getnframes() - start) / bar)
        if bars < 8:
            return []
        audio.setpos(start)
        for i in range(bars):
            count = round(bar * (i + 1)) - round(bar * i)
            data = np.frombuffer(audio.readframes(count), "<i2")
            mono = data.reshape(-1, 2).mean(axis=1)
            offsets = np.linspace(0, len(mono) - len(window), 32, dtype=int)
            frames = np.lib.stride_tricks.sliding_window_view(mono, len(window))[offsets]
            spectrum = np.abs(np.fft.rfft(frames * window)).mean(axis=0)
            profile = np.sqrt(np.add.reduceat(spectrum, bands))
            features.append(profile / max(1, np.linalg.norm(profile)))
    features = np.asarray(features)

    # Reward differences between phrases and discount variation within each phrase.
    scores = np.zeros(bars)
    for i in range(4, bars - 3):
        left, right = features[i - 4:i], features[i:i + 4]
        difference = np.sum((left.mean(axis=0) - right.mean(axis=0)) ** 2)
        scores[i] = difference - 0.5 * (left.var(axis=0).sum() + right.var(axis=0).sum())
    boundaries = [0]
    for index in np.argsort(-scores):
        if scores[index] < 0.12 or len(boundaries) == 16:
            break
        if all(abs(index - other) >= 4 for other in boundaries):
            boundaries.append(int(index))
    if len(boundaries) == 1:
        return []

    # Give recurring material the same letter. Do not infer semantic roles from timbre.
    boundaries.sort()
    groups, suggestions = [], []
    for begin, end in zip(boundaries, boundaries[1:] + [bars]):
        phrase = features[begin:end].mean(axis=0)
        group = next((i for i, ref in enumerate(groups)
                      if np.sum((phrase - ref) ** 2) < 0.08), len(groups))
        if group == len(groups):
            groups.append(phrase)
        name = "Section " + chr(ord("A") + group)
        # Beat zero is the start of the count-in, so the first source bar starts at 4.
        suggestions.append({"name": name, "time": (begin + 1) * 4})
    return suggestions


def separate(source, muted):
    """Blend overlapping HTDemucs windows, keeping memory independent of song length."""
    session = model("htdemucs_6s_fp16weights.onnx")
    keep = [i for i, name in enumerate(STEMS) if name not in muted]
    size = 343980  # Fixed input of the HTDemucs 6-source ONNX export.
    overlap = size // 4
    hop = size - overlap
    fade = np.linspace(0, 1, overlap, dtype=np.float32)
    tail = None
    with wave.open(source, "rb") as audio, wave.open("mix.wav", "wb") as out:
        out.setparams(audio.getparams())
        for start in range(0, audio.getnframes(), hop):
            audio.setpos(start)
            frames = np.frombuffer(audio.readframes(size), "<i2").reshape(-1, 2)
            block = np.zeros((1, 2, size), dtype=np.float32)
            block[0, :, :len(frames)] = frames.T / 32768
            stems = session.run(["stems"], {"mix": block})[0]
            mix = stems[0, keep].sum(axis=0)
            if tail is not None:
                mix[:, :overlap] = mix[:, :overlap] * fade + tail * (1 - fade)
            last = start + len(frames) == audio.getnframes()
            samples = mix[:, :len(frames) if last else hop]
            out.writeframes((np.clip(samples.T, -1, 1) * 32767).astype("<i2").tobytes())
            if last:
                break
            tail = mix[:, hop:].copy()


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode=="probe":
        if os.getenv("STAGERIG_FORCE_CPU")=="1":
            sys.exit(1)
        session=session_for("logmel.onnx",True)
        mel=session.run(None,{"audio":np.zeros((1,2205),dtype=np.float32)})[0]
        if not mel.size or not np.isfinite(mel).all():
            sys.exit(1)
    elif mode == "check":
        import yt_dlp
        _ = yt_dlp.YoutubeDL
        model("logmel.onnx")
        model("beat_this_small0.onnx")
    elif mode == "estimate":
        Path("beats.json").write_text(json.dumps(estimate("track.wav")), encoding="ascii")
    elif mode == "sections":
        sections = suggest_sections("track.wav", float(sys.argv[2]), float(sys.argv[3]))
        Path("sections.json").write_text(json.dumps(sections), encoding="ascii")
    elif mode == "separate":
        separate("track.wav", sys.argv[2:])
