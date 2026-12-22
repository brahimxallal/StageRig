"""Beat-synchronous local analysis, run only by the Song worker."""

import numpy as np
from studio_audio import RATE, model, peaks, refine
from chords import names, spell, QUAL


def estimate_full(data):
    tracker = model("beat_this_small0.onnx")
    encoder = model("logmel.onnx")
    step = RATE // 50
    scores = np.zeros((2, len(data) // step + 1))
    weights = np.zeros(scores.shape[1])
    for start in range(0, len(weights), 1350):
        part = data[start * step : (start + 1500) * step]
        mono = (
            part[: len(part) // 2 * 2].reshape(-1, 4).mean(axis=1, dtype=np.float32)
            / 32768
        )
        if len(mono) < 22050:
            break
        mel = encoder.run(None, {"audio": mono[None]})[0][:1500]
        out = np.asarray(tracker.run(None, {"mel": mel[None]})).reshape(2, -1)
        n = min(len(weights) - start, out.shape[1])
        w = np.minimum(150, 1 + np.minimum(np.arange(n), np.arange(n)[::-1]))
        scores[:, start : start + n] += out[:, :n] * w
        weights[start : start + n] += w
    beats, downs = map(peaks, scores / np.maximum(weights, 1))
    if len(beats) < 5:
        raise ValueError("No pulse")
    intervals = np.diff(beats)
    median = np.median(intervals)
    # Reject duplicates, interpolate missed beats against a local tempo.
    clean = [beats[0]]
    for i, b in enumerate(beats[1:]):
        typical = np.clip(
            np.median(intervals[max(0, i - 6) : i + 7]), median * 0.75, median * 1.33
        )
        gap = b - clean[-1]
        if gap < 0.55 * typical:
            continue
        clean.extend(np.linspace(clean[-1], b, max(1, round(gap / typical)) + 1)[1:])
    times = np.array([refine(data, round(frame)) for frame in clean])
    # Kick attacks often precede the network maximum by more than one frame.
    energy = np.abs(data[:, 0].astype(float))
    for i, t in enumerate(times):
        a = max(0, round((t - 0.075) * RATE))
        x = energy[a : round((t + 0.06) * RATE)]
        if len(x) > 800:
            c = np.cumsum(x)
            diff = c[600:] - 2 * c[300:-300] + c[:-600]
            peak = int(diff.argmax())
            if diff[peak] > max(40000, 300 * np.mean(x) * 0.45):
                times[i] = (a + peak + 300) / RATE
    while (
        len(times) > 2
        and energy[round((times[-1] + 0.07) * RATE) :].max(initial=0) < 20
    ):
        times = times[:-1]
    ix = np.array([np.argmin(abs(np.asarray(clean) - d)) for d in downs], dtype=int)
    meter = int(np.median(np.diff(ix))) if len(ix) > 2 else 4
    if meter not in (3, 4, 6):
        meter = 4
    start = int(ix[0]) if len(ix) else 0
    # The network may extrapolate a pulse through a silent count-in.
    while (
        start + meter < len(times)
        and energy[: round((times[start + meter] - 0.04) * RATE)].max(initial=0) < 20
    ):
        start += meter
    times = times[start:]
    width = min(16, len(times) // 2)
    if width < 1:
        raise ValueError("No complete beats")
    ibi = float(np.median(times[width:] - times[:-width]) / width)
    bpm = round(60 / ibi, 2)
    drift = float(max(abs(times - times[0] - np.arange(len(times)) * 60 / bpm)) * 1000)
    return dict(
        bpm=bpm,
        downbeat=float(times[0]),
        meter=meter,
        beats=times.tolist(),
        drift=drift,
    )


def render_grid_locked(data, grid, lock=True):
    bar = RATE * 60 * grid["meter"] / grid["bpm"]
    start = round(grid["downbeat"] * RATE)
    if start >= len(data):
        raise ValueError("Downbeat beyond song")
    silence = np.zeros((round(bar), 2), dtype="<i2")
    if not lock or grid["drift"] <= 15:
        return np.concatenate([silence, data[start:]])
    marks = [round(t * RATE) for t in grid["beats"][:: grid["meter"]]]
    # Overlap-add with a unity-rate transient at every bar line. Distribute the
    # small correction through the interior instead of repitching a whole bar.
    output = [silence]
    for i, (a, b) in enumerate(zip(marks, marks[1:])):
        length = round((i + 2) * bar) - round((i + 1) * bar)
        if not 0.75 <= (b - a) / length <= 1.33:
            raise ValueError("Rubato zone")
        # Crossfade short, equally spaced splices away from beat transients.
        chunk = data[a:b].astype(float)
        change = len(chunk) - length
        x = np.arange(length)
        left = np.floor(x * 4 / length)
        phase = x * 4 / length - left
        fade = np.clip((phase - 0.36) / 0.28, 0, 1)[:, None]
        fade = 0.5 - 0.5 * np.cos(np.pi * fade)
        first = np.clip(x + np.rint(left * change / 4).astype(int), 0, len(chunk) - 1)
        second = np.clip(
            x + np.rint((left + 1) * change / 4).astype(int), 0, len(chunk) - 1
        )
        output.append(
            np.rint(chunk[first] * (1 - fade) + chunk[second] * fade).astype("<i2")
        )
    output.append(data[marks[-1] :])
    return np.concatenate(output)


INTERVALS = [
    [0, 4, 7],
    [0, 3, 7],
    [0, 3, 6],
    [0, 4, 8],
    [0, 2, 7],
    [0, 5, 7],
    [0, 4, 7, 9],
    [0, 3, 7, 9],
    [0, 4, 7, 11],
    [0, 3, 7, 10],
    [0, 4, 7, 10],
    [0, 3, 7, 11],
    [0, 3, 6, 9],
    [0, 3, 6, 10],
    [0, 2, 4, 7, 11],
    [0, 2, 3, 7, 10],
    [0, 2, 4, 7, 10],
]
TEMPLATES = np.array(
    [
        np.roll(np.isin(np.arange(12), tones), r)
        for r in range(12)
        for tones in INTERVALS
    ]
)


def chroma(x, low, high):
    if len(x) < 256:
        return np.zeros(12)
    x = x[:16384]
    spectrum = abs(np.fft.rfft(x * np.hanning(len(x)), 32768))
    bins = (
        np.flatnonzero(
            (spectrum[1:-1] > spectrum[:-2]) & (spectrum[1:-1] >= spectrum[2:])
        )
        + 1
    )
    freq = bins * RATE / 32768
    bins = bins[(freq >= low) & (freq <= high)]
    pitches = np.rint(69 + 12 * np.log2(bins * RATE / 32768 / 440)).astype(int) % 12
    values = np.bincount(pitches, weights=spectrum[bins], minlength=12)
    return values / max(values.max(), 1e-6)


def analyze(audio, bass, bpm, meter):
    step = RATE * 30 / bpm
    x = audio.mean(axis=1, dtype="f")
    y = bass.mean(axis=1, dtype="f") if bass is not None else x
    if bass is not None:
        x = x - y
    pcs, low = [], []
    for i in range(meter * 2, round(len(x) / step)):
        a, b = round((i + 0.06) * step), round((i + 1) * step)
        pcs.append(chroma(x[a:b], 95, 1300))
        low.append(chroma(y[a:b], 32, 220 if bass is not None else 105))
    if not pcs:
        raise ValueError("Song too short")
    pcs, low = np.array(pcs), np.array(low)
    if bass is not None:
        pcs = np.maximum(pcs, low * 0.8)
    # Pool stable voices within the bar if most pitch classes persist.
    for start in range(0, len(pcs), 2 * meter):
        group = pcs[start : start + 2 * meter]
        if len(group) < 4:
            continue
        common = np.median(group, axis=0)
        if (
            np.sum(common > 0.52) >= 3
            and np.median(np.linalg.norm(group - common, axis=1)) < 1.1
        ):
            group[:] = 0.8 * common + 0.2 * group
    # Discount transient upper partials using adjacent half-beats.
    smoothed = np.median(
        np.stack([np.roll(pcs, k, axis=0) for k in (-1, 0, 1)]), axis=0
    )
    pcs = 0.25 * pcs + 0.75 * smoothed
    pcs[pcs < 0.46] = 0
    templates = TEMPLATES.astype(float)
    roots = np.arange(len(templates)) // len(QUAL)
    strengths = pcs / np.maximum(np.linalg.norm(pcs, axis=1, keepdims=True), 0.001)
    score = strengths @ (templates / np.sqrt(templates.sum(axis=1, keepdims=True))).T
    score += low[:, roots] * 0.04
    score -= np.maximum(0, templates.sum(axis=1) - 3) * 0.012
    # Viterbi with a shared change cost, linear in the vocabulary size.
    prev = score[0].copy()
    links = []
    for i in range(1, len(score)):
        best = int(prev.argmax())
        cost = 0.04 if i % (meter * 2) == 0 else 0.07 if i % 2 == 0 else 0.18
        change = prev < prev[best] - cost
        links.append(np.where(change, best, np.arange(len(prev))))
        prev = np.maximum(prev, prev[best] - cost) + score[i]
    path = [int(prev.argmax())]
    for link in reversed(links):
        path.append(int(link[path[-1]]))
    profile = pcs.sum(axis=0) + pcs[0] + pcs[-1]
    keys = []
    for mode, ref in [
        (
            "major",
            [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88],
        ),
        (
            "minor",
            [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17],
        ),
    ]:
        for pc in range(12):
            keys.append(
                (
                    np.dot(profile, np.roll(ref - np.mean(ref), pc)) / np.std(ref),
                    pc,
                    mode,
                )
            )
    _, pc, mode = max(keys)
    notes = names(pc, mode)
    key = dict(
        tonic_pc=pc,
        mode=mode,
        label=notes[pc] + " " + mode.title(),
        prefer_flats=notes[1] == "Db",
    )
    spans = []
    for i, index in enumerate(reversed(path)):
        root, q = divmod(index, len(QUAL))
        bottom = int(low[i].argmax())
        if (
            not TEMPLATES[index, bottom]
            or low[i, bottom] / max(0.01, low[i].sum()) < 0.55
        ):
            bottom = root
        beat = meter + i / 2
        item = spell(root, list(QUAL)[q], bottom, key)
        confidence = round(float(np.clip((score[i, index] - 0.65) * 3, 0, 1)), 3)
        if spans and spans[-1]["symbol"] == item["symbol"]:
            old = spans[-1]
            old["beat_end"] = beat + 0.5
            old["confidence"] += (
                (confidence - old["confidence"])
                * 0.5
                / (old["beat_end"] - old["beat_start"])
            )
        else:
            spans.append(
                dict(
                    item,
                    beat_start=beat,
                    beat_end=beat + 0.5,
                    bar=int(beat // meter) + 1,
                    beat_in_bar=beat % meter + 1,
                    confidence=confidence,
                    edited=False,
                )
            )
    return key, spans
