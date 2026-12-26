"""Which chord sounds when, heard by the networks of LV-Chordia. Only the audio worker runs this.

cut       the file with the networks, with fewer of them for a slower PC
listen    what they say about the recording every 23 ms, once per source
harmony   key and chords on the bars of a chart, again for every correction of these bars

The five networks come from "Large-Vocabulary Chord Transcription via Chord Structure Decomposition" by J. Jiang, K. Chen,
W. Li and G. Xia (ISMIR 2019). They learned from one kind of picture of a sound only, the constant Q spectrum of librosa,
so this file makes the same one with numpy: 36 places per octave, wide windows for low notes and short ones for high notes.
"""

import numpy as np

from song_audio import beat_to_second

ANALYSIS = 4
RATE, HOP = 22050, 512  # The networks hear 43 frames per second at half the rate of a recording.
PLACES, OCTAVE, LOWEST = 288, 36, 440 * 2 ** (-51 / 12)  # Places of the spectrum, from F#0.
PIECE, MARGIN = 1024, 64  # Frames that a network hears at once, and what it hears around them. More only costs memory.

# --- The file with the networks -----------------------------------------------


def _number(data, at):
    value = shift = 0
    while True:
        value, shift, at = value | (data[at] & 127) << shift, shift + 7, at + 1
        if data[at - 1] < 128:
            return value, at


def _parts(data):
    """The fields of a protobuf message: number, content, and the bytes of the whole field."""
    at = 0
    while at < len(data):
        begin = at
        key, at = _number(data, at)
        content, at = _number(data, at)  # A length, or already the value.
        if key & 7 == 2:
            content, at = data[at : at + content], at + content
        yield key >> 3, content, data[begin:at]


def cut(file, networks):
    """The published file with only the first `networks` of its five, and with the answers of each one.

    The file as it is always asks all five and gives their mean. One alone names nearly as many chords right in a fifth of
    the time. An ONNX file lists its nodes in the order of the work. Going backwards, everything that needs a value is met
    before the node or the table that it comes from.

    The norms between the layers calculate with 64 bits. With 32 the networks take 0.6 times as long. The answers move by up
    to 0.004 where something sounds, and in 58 songs no chord changed. What is left with 64 (behind Cast_2) are a few numbers
    per norm that meet constants of 64 bits."""
    from cover_card import _put

    names = [f"/Softmax{'_%d' % n if n else ''}_output_0".encode() for part in range(0, 30, 5) for n in range(part, part + networks)]
    needed, out = set(names), []
    for field, content, whole in _parts(file):
        if field == 7:  # The graph. In it 1 is a node with its inputs (1) and outputs (2), 5 a table with its name (8), 12 an answer.
            kept = []
            for kind, part, bytes_ in sorted(reversed([*_parts(content)]), key=lambda part: part[0]):
                if kind in (1, 5):
                    links = [link[:2] for link in _parts(part)]
                    if needed.isdisjoint(name for way, name in links if way == (2 if kind == 1 else 8)):
                        continue
                    needed.update(name for way, name in links if way == 1 and kind == 1)
                if kind == 1 and b"/Cast_2_output_0" not in part:
                    bytes_ = bytes_.replace(b"\x02to\x18\x0b", b"\x02to\x18\x01")  # What a Cast makes: 11 is 64 bits, 1 is 32.
                if kind != 12:
                    kept.append(bytes_)
            whole = _put(7, *reversed(kept), *(_put(12, _put(1, name)) for name in names))
        out.append(whole)
    return b"".join(out)


# --- The spectrum ---------------------------------------------------------------


def _hann(n):
    return 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / n)


def _half(sound):
    """Every second sample, after the upper half of the sound was taken out."""
    n = np.arange(-31, 32)
    taps = np.sinc(n / 2) * np.kaiser(63, 8)
    return np.lib.stride_tricks.sliding_window_view(np.pad(sound, 31), 63)[::2] @ (taps / taps.sum()).astype("f")


def _windows(sound, size, hop, count):
    """`count` windows around every `hop` samples, with silence outside of the sound."""
    sound = np.pad(sound, (size // 2, max(0, (count - 1) * hop + size - size // 2 - len(sound))))
    return np.lib.stride_tricks.sliding_window_view(sound, size)[::hop][:count]


def tuning_of(sound):
    """How far the band is above A = 440, in places of the spectrum: up to 1.5, which is half a half tone, up or down.

    Most of the clear tones lie on the band's own half tones. All three places of a half tone together say where in a place,
    then the one with the most tones wins. (The published version leaves out the second step, and the networks name hardly a
    chord right when a recording is a third of a half tone off.)"""
    size, low, high = 2048, 14, 372  # 150 to 4000 Hz
    pitch, strength = [np.zeros(0)], [np.zeros(0)]
    windows, shape = _windows(sound, size, HOP, 1 + len(sound) // HOP), _hann(size).astype("f")
    for a in range(0, len(windows), 1024):
        s = abs(np.fft.rfft(windows[a : a + 1024] * shape)).astype("f")
        before, here, after = (s[:, low + k : high + k] for k in (-1, 0, 1))
        at = np.nonzero((here > 0.1 * s.max(1, keepdims=True)) & (here > before) & (here >= after))
        before, here, after = before[at], here[at], after[at]
        bend, slope = before + after - 2 * here, (after - before) / 2
        aside = np.where(abs(slope) >= abs(bend), 0, -slope / np.where(bend == 0, 1, bend))
        pitch.append((at[1] + low + aside) * RATE / size)
        strength.append(here + slope * aside / 2)
    pitch, strength = np.concatenate(pitch), np.concatenate(strength)
    if not len(pitch):
        return 0.0
    places = OCTAVE * np.log2(pitch[strength >= np.median(strength)] / 27.5)
    aside = np.histogram((places + 0.5) % 1 - 0.5, 100, (-0.5, 0.5))[0].argmax() / 100 - 0.5
    near = [(abs((places - aside - k + 1.5) % 3 - 1.5) < 0.25).sum() for k in (0, 1, -1)]
    return float(aside + (0, 1, -1)[int(np.argmax(near))])


def _weights(pitches, narrow, rate, least=0):
    """What turns a Fourier spectrum into the places of these pitches: one row each, and the size of the window."""
    size = rate / narrow / pitches
    n = max(least, 2 ** int(np.ceil(np.log2(size.max()))))
    rows = np.zeros((len(pitches), n), complex)
    for row, long, pitch in zip(rows, size, pitches):
        t = np.arange(-long // 2, long // 2)
        wave = np.exp(2j * np.pi * pitch / rate * t) * _hann(len(t))
        begin = (n - len(t)) // 2
        row[begin : begin + len(t)] = wave / abs(wave).sum() * long / n
    rows = np.fft.fft(rows)[:, : n // 2 + 1]
    # The weakest weights, which make one hundredth of all together, count for nothing.
    strength = abs(rows)
    order = np.sort(strength, 1)
    first = np.argmin(np.cumsum(order, 1) < 0.01 * order.sum(1, keepdims=True), 1)
    rows[strength < order[np.arange(len(order)), first][:, None]] = 0
    return rows, n


def spectrum(sound, tuning, step=lambda percent: None):
    """288 places, 36 per octave, for every 512 samples of a sound at 22050 Hz."""
    pitches = LOWEST * 2 ** ((tuning + np.arange(PLACES)) / OCTAVE)
    wide = 2 ** (2 / OCTAVE)
    narrow = (wide - 1) / (wide + 1)
    out = np.zeros((1 + len(sound) // HOP, PLACES), "f")

    # High notes have windows shorter than two steps. There the strength of a plain spectrum is enough.
    high = int((2 ** np.ceil(np.log2(RATE / narrow / pitches)) >= 2 * HOP).sum())
    octaves = range(high, 0, -OCTAVE)

    def fill(done, sound, hop, size, places, weights, shape=None):
        windows = _windows(sound, size, hop, len(out))
        for a in range(0, len(out), 1024):
            step(100 * (done + a / len(out)) / (1 + len(octaves)))
            part = np.fft.rfft(windows[a : a + 1024] if shape is None else windows[a : a + 1024] * shape)
            part = part.astype("F") if shape is None else abs(part).astype("f")
            out[a : a + 1024, places] = abs(part @ weights.T)

    weights, size = _weights(pitches[high:], narrow, RATE, 2 * HOP)
    fill(0, sound, HOP, size, slice(high, None), (abs(weights) / np.sqrt(size)).astype("f"), _hann(size).astype("f"))
    # Below, every octave is heard at half the rate of the one above it.
    for octave, end in enumerate(octaves, 1):
        sound, places = _half(sound) * np.float32(2**0.5), slice(max(0, end - OCTAVE), end)
        weights, size = _weights(pitches[places], narrow, RATE / 2**octave)
        weights *= np.sqrt(2**octave * narrow * pitches[places] / RATE)[:, None]
        fill(octave, sound, HOP >> octave, size, places, weights.astype("F"))
    return out


def listen(data, network, step=lambda percent: None):
    """What the networks say about every frame of a recording: the chances of 100 answers, see _score. The last column is how
    loud it is, because the networks guess when nothing sounds."""
    sound = np.zeros(len(data), "f")
    for a in range(0, len(data), 1 << 20):
        sound[a : a + (1 << 20)] = data[a : a + (1 << 20)].astype("f").mean(1) / 32768
    sound = _half(sound)
    step(0)
    picture = spectrum(sound, tuning_of(sound), lambda percent: step(percent / 3))
    out = []
    for a in range(0, len(picture), PIECE):
        step(33 + 67 * a / len(picture))
        begin = max(0, a - MARGIN)
        said = network.run(None, {"cqt": picture[begin : a + PIECE + MARGIN]})
        many = len(said) // 6  # The six parts of the answer, each from every network.
        said = np.concatenate([np.mean(said[k : k + many], 0) for k in range(0, len(said), many)], 1)
        out.append(said[a - begin :][:PIECE])
    loud = np.sqrt(np.square(_windows(sound, HOP, HOP, len(picture))).mean(1))
    return np.column_stack([np.concatenate(out), loud]).astype("f")


# --- Chords -----------------------------------------------------------------------

# The chords that the networks can name: how it is written here, the bass notes above the root that it may have, and the
# answers it stands for. First the kind of its three notes, then whether a seventh (1 major, 2 minor, 3 diminished), a
# ninth, an eleventh and a thirteenth sound. The last three have no name of their own here and get the nearest one.
KNOWN = (
    ("maj", (0, 4, 7, 10, 2), 0, 0, 0, 0, 0),
    ("min", (0, 3, 7, 10, 2), 1, 0, 0, 0, 0),
    ("sus4", (0,), 2, 0, 0, 0, 0),
    ("sus2", (0,), 3, 0, 0, 0, 0),
    ("dim", (0,), 4, 0, 0, 0, 0),
    ("aug", (0,), 5, 0, 0, 0, 0),
    ("maj7", (0,), 0, 1, 0, 0, 0),
    ("7", (0,), 0, 2, 0, 0, 0),
    ("min7", (0,), 1, 2, 0, 0, 0),
    ("hdim7", (0,), 4, 2, 0, 0, 0),
    ("dim7", (0,), 4, 3, 0, 0, 0),
    ("maj9", (0,), 0, 1, 1, 0, 0),
    ("9", (0,), 0, 2, 1, 0, 0),
    ("min9", (0,), 1, 2, 1, 0, 0),
    ("sus4", (0,), 2, 2, 0, 0, 0),
    ("9", (0,), 0, 2, 1, 1, 0),
    ("9", (0,), 0, 2, 1, 1, 1),
)
REST = (-1, -1, "maj")  # Nobody plays a chord.
STATES = [REST] + [(root, (root + up) % 12, name) for name, basses, *_ in KNOWN for up in basses for root in range(12)]
# Where the answers of each state stand among the 100. A rest has no answers after the bass.
PLACE = np.array([(0, 73, 0, 0, 0, 0)] + [
    (1 + 12 * kind + root, 74 + (root + up) % 12, 86 + seventh, 90 + ninth, 94 + eleventh, 97 + thirteenth)
    for _, basses, kind, seventh, ninth, eleventh, thirteenth in KNOWN for up in basses for root in range(12)])
UPPER = np.unique(PLACE[1:, 2:], axis=0)  # What can sound above the three notes of a chord.
ROOT = np.array([state[0] for state in STATES])
MINOR = np.array([state[2] in ("min", "min7", "min9", "dim", "dim7", "hdim7") for state in STATES])
STEP = 0.5  # quarter notes
CHANGE = 15, 25, 45, 80  # price of a new chord on the first, a strong, a weak beat and between beats
QUIET = 30  # price of a chord for every step in which nothing sounds, so about two silent beats are a rest


def _score(said):
    """How well every state fits to some frames, as a logarithm."""
    said = np.log(np.maximum(said, 1e-30))
    score = sum(said[:, PLACE[:, k]] for k in range(6))
    # A chord is judged by six answers and a rest by two. Where the networks are unsure, that alone would make it a rest, so
    # a rest gets the most likely of the other four. (The published version doesn't do this.)
    score[:, 0] = said[:, PLACE[0, :2]].sum(1) + sum(said[:, UPPER[:, k]] for k in range(4)).max(1)
    return score.sum(0)


def _best_path(score, cost):
    """The best state for every step, if changing into step i costs cost[i]."""
    total, links = score[0].copy(), []
    for row, price in zip(score[1:], cost[1:]):
        best = int(total.argmax())
        change = total < total[best] - price
        links.append(np.where(change, best, np.arange(len(total))))
        total = np.where(change, total[best] - price, total) + row
    path = [int(total.argmax())]
    for link in reversed(links):
        path.append(int(link[path[-1]]))
    return np.array(path[::-1])


# How often a chord stands on each half tone above the first note of a key, as a rule of thumb: chords with a major
# third, then with a minor one.
USUAL = {
    "major": ((20, 0.3, 1.5, 1, 1.5, 14, 0.2, 14, 1, 0.8, 3, 0.2), (0.6, 0.2, 7, 0.2, 5, 1.5, 0.5, 1, 0.2, 13, 0.2, 0.8)),
    "minor": ((0.6, 0.7, 0.4, 7, 0.2, 1.5, 0.2, 6, 11, 0.2, 10, 0.2), (22, 0.2, 1.5, 0.2, 0.2, 9, 0.2, 5, 0.2, 0.2, 0.7, 0.2)),
}


def _key(path):
    """(tonic, mode) in which the chords of the song are the most usual. The first and last ones count more."""
    path = path[path > 0]
    weight = np.ones(len(path))
    weight[:8] += 1
    weight[-8:] += 1

    def usual(key):
        up = (ROOT[path] - key[0]) % 12
        return (weight * np.log(np.where(MINOR[path], *(np.array(USUAL[key[1]][k])[up] for k in (1, 0))))).sum()

    return max(((tonic, mode) for mode in USUAL for tonic in range(12)), key=usual)


def harmony(chart, heard, offset=0.0):
    """Key and chords on the grid of a chart. `heard` is listen() of the recording, `offset` the second of the recording
    where the chart begins to count."""
    beats = np.append(np.arange(chart["start"], chart["beats"] - 0.05, STEP), chart["beats"])
    frames = np.round((beat_to_second(np.array(chart["map"]), beats) + offset) * RATE / HOP).astype(int).clip(0, len(heard))
    score = np.stack([_score(heard[a:b]) for a, b in zip(frames, frames[1:])])
    loud = np.array([np.median(heard[a:b, 100]) if b > a else 0 for a, b in zip(frames, frames[1:])])
    score[loud <= 0.01 * np.percentile(loud, 90)] = [0] + [-QUIET] * (len(STATES) - 1)
    place = (beats[:-1] - chart["start"]) % (chart["meter"][0] * 4 / chart["meter"][1])
    strong = 1.5 if chart["meter"][1] == 8 and chart["meter"][0] % 3 == 0 else 2.0
    path = _best_path(score, np.select([place < 0.01, place % strong < 0.01, place % 1 < 0.01], CHANGE[:3], CHANGE[3]))
    tonic, mode = _key(path)
    return {"tier": "pro", "analysis": ANALYSIS, "tonic": tonic, "mode": mode, "chords": _spans(beats, path, heard, frames)}


def _spans(beats, path, heard, frames):
    """[start, end, root, bass, quality, confidence] without gaps. The confidence is the chance that the networks give to the
    three notes of the chord."""
    ends = [i for i in range(1, len(path)) if STATES[path[i]] != STATES[path[i - 1]]] + [len(path)]
    rows = []
    for begin, end in zip([0] + ends, ends):
        state, sound = path[begin], heard[frames[begin] : frames[end], PLACE[path[begin], 0]]
        chance = sound.mean() if state else 1
        rows.append([round(float(beats[begin]), 4), round(float(beats[end]), 4), *STATES[state], round(float(chance), 2)])
    return rows
