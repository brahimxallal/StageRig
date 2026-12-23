"""Turns a recording into exact bars, music for Live and a chord chart. Only the audio worker runs this.

hear     the beat network over the whole recording, once per source
decide   pulses, meter, first bar and tempo, again for every correction by the player
render   the music for Live: bar k begins at sample round((k + 1) * bar * 60 * RATE / bpm)
listen   which notes sound when, once per source
analyze  sections, key and chords on the bars of a chart

Times are seconds in the recording, beats are quarter notes from the start of the finished WAV.
"""

import numpy as np

from chords import QUAL, names, spell
from studio_audio import RATE, Trouble, model, peaks, refine

ANALYSIS, RENDERER = 3, 2
FPS = 50  # answers of the beat network per second
EVEN_BONUS, WEAK = 0.3, 1.5  # both in the units of explained()
STEADY = 0.015  # a song this close to a straight line is never stretched

# --- Pulses -----------------------------------------------------------------


def hear(data, model, step=lambda percent: None):
    """How much every fiftieth of a second sounds like a beat and like the first beat of a bar."""
    hop = RATE // FPS
    total = np.zeros((2, len(data) // hop + 1), "f")
    weight = np.zeros(total.shape[1], "f")
    for start in range(0, len(weight), 1350):
        step(100 * start / len(weight))
        part = data[start * hop : (start + 1500) * hop]
        # Stereo at 44.1 kHz becomes mono at 22.05 kHz.
        mono = part[: len(part) // 2 * 2].reshape(-1, 4).mean(axis=1, dtype="f") / 32768
        if len(mono) < RATE // 2:
            break
        mel = model("logmel.onnx").run(None, {"audio": mono[None]})[0][:1500]
        out = np.asarray(model("beat_this_small0.onnx").run(None, {"mel": mel[None]})).reshape(2, -1)
        n = min(len(weight) - start, out.shape[1])
        # The network knows least at the edges of a window, so neighbours fade into each other.
        side = np.minimum(150, 1 + np.minimum(np.arange(n), np.arange(n)[::-1]))
        total[:, start : start + n] += out[:, :n] * side
        weight[start : start + n] += side
    return total / np.maximum(weight, 1)


def _repeats(x, length):
    """How well a curve matches itself after every delay below length."""
    x = x - x.mean()
    size = 1 << int(np.ceil(np.log2(2 * len(x) + 2)))
    spectrum = np.fft.rfft(x, size)
    curve = np.fft.irfft(spectrum * np.conj(spectrum), size)[:length]
    return curve / max(curve[0], 1e-9)


def pulse_lengths(beat, low=12, high=110):
    """Pulse lengths in frames that could be the beat: the clearest one, its halves, thirds and multiples."""
    curve = _repeats(np.maximum(np.clip(beat, -6, 6) + 3, 0), 4 * high + 8)
    lags = np.arange(low, high + 1)
    score = [
        np.mean([curve[k * n - k : k * n + k + 1].max() for k in (1, 2, 3, 4) if k * n + k < len(curve)] or [0])
        for n in lags
    ]
    best = lags[int((np.array(score) * np.exp(-0.5 * (np.log2(lags / 26) / 1.1) ** 2)).argmax())]
    return [best * f for f in (1 / 3, 1 / 2, 2 / 3, 1, 3 / 2, 2, 3) if low <= best * f <= high]


def local_length(beat, length, span=400, hop=75):
    """The pulse length near every frame, followed through ten-second windows."""
    x = np.maximum(np.clip(beat, -6, 6) + 3, 0)
    starts = np.arange(0, max(1, len(x) - span // 2), hop)
    sizes = np.exp(np.linspace(np.log(length * 0.74), np.log(length * 1.42), 57))
    rows = []
    for a in starts:
        part = x[a : a + span]
        curve = _repeats(part, len(part))
        row = np.zeros(len(sizes))
        for k in (1, 2, 4, 8):
            good = sizes * k < len(part) * 0.6
            row[good] += np.interp(sizes[good] * k, np.arange(len(curve)), curve)
        rows.append(row)
    change = (np.log(sizes)[:, None] - np.log(sizes)[None]) ** 2 * 900
    total, links = rows[0], []
    for row in rows[1:]:
        moved = total[:, None] - change
        links.append(moved.argmax(0))
        total = moved.max(0) + row
    path = [int(total.argmax())]
    for link in reversed(links):
        path.append(int(link[path[-1]]))
    return np.interp(np.arange(len(x)), starts + span / 2, sizes[np.array(path[::-1])])


def chain(beat, length, slack=0.18, stiff=60.0):
    """The row of pulses with the strongest beats whose distance stays near the local length."""
    x = np.clip(beat, -6, 6)
    total, back = np.full(len(x), -np.inf), np.full(len(x), -1)
    gaps = np.arange(int(length.min() * (1 - slack)), int(np.ceil(length.max() * (1 + slack))) + 1)
    log_gaps, log_length = np.log(gaps), np.log(length)
    for t in range(len(x)):
        best, last = (0.0 if t < length[t] * 1.5 else -1e9), -1
        k = min(len(gaps), t - gaps[0] + 1)
        if k > 0:
            score = total[t - gaps[:k]] - stiff * (log_gaps[:k] - log_length[t]) ** 2
            j = int(score.argmax())
            if score[j] > best:
                best, last = score[j], t - gaps[j]
        total[t], back[t] = best + x[t], last
    tail = len(x) - int(max(1, length[-1] * 1.2))
    path = [max(0, tail) + int(np.argmax(total[max(0, tail) :]))]
    while back[path[-1]] >= 0:
        path.append(int(back[path[-1]]))
    return np.array(path[::-1])


def even_row(beat, pulses):
    """The same pulses at one constant distance, for music that was played to a click."""
    x = np.clip(beat, -6, 6)
    x = np.maximum(np.maximum(x, np.roll(x, 1)), np.roll(x, -1))
    half = len(pulses) // 2
    middle = np.median(pulses[half:] - pulses[: len(pulses) - half]) / half
    count = np.arange(int(len(x) / middle))
    best = -np.inf, None
    # A fine step, so the last pulse moves by less than a frame.
    for length in middle + np.arange(-40, 41) * 0.5 / len(count):
        rows = np.round(np.arange(int(np.ceil(length)))[:, None] + count * length).astype(int)
        score = np.where(rows < len(x), x[np.minimum(rows, len(x) - 1)], 0).sum(1)
        if score.max() > best[0]:
            best = score.max(), rows[score.argmax()]
    return best[1][best[1] < len(x)]


def follow_end(beat, pulses, keep=8):
    """Follow a slowing end from beat to beat. The ten-second windows are too slow for it."""
    if len(pulses) < 3 * keep:
        return pulses
    x = np.clip(beat, -6, 6)
    path, length = list(pulses[:-keep]), float(np.median(np.diff(pulses[-2 * keep : -keep])))
    while True:
        gaps = np.arange(int(length * 0.72), int(length * 1.45) + 1)
        gaps = gaps[path[-1] + gaps < len(x)]
        if not len(gaps):
            break
        gap = int(gaps[(x[path[-1] + gaps] - 25 * np.log(gaps / length) ** 2).argmax()])
        path.append(path[-1] + gap)
        length = (length + gap) / 2
    path = np.array(path)

    def strength(row):
        return sum(x[max(0, i - 1) : i + 2].max() for i in row[row > pulses[-keep - 1]])

    return path if strength(path) > strength(pulses) + 3 else pulses


def explained(beat, pulses):
    """How well a row of pulses accounts for the answers of the network. Beats it leaves out count against it."""
    x = np.clip(beat, -6, 6)
    around = np.lib.stride_tricks.sliding_window_view(np.pad(x, 3, constant_values=-9), 7).max(1)
    peaks = np.flatnonzero((x > 0) & (around == x))
    near = np.zeros(len(x) + 8, bool)
    for k in range(-3, 4):
        near[np.clip(pulses + k, 0, len(x) + 7)] = True
    hits = sum(x[max(0, p - 1) : p + 2].max() for p in pulses)
    return (hits - x[peaks[~near[peaks]]].sum()) / len(x) * FPS


# --- Exact times ------------------------------------------------------------


def loudness(part):
    """The louder of both channels, so music on one side only is heard too."""
    return np.abs(part.astype("f")).max(axis=1)


def attacks(data, time, reach=0.055, width=RATE // 200):
    """Clear rises of the level near a time: [(seconds, strength)]."""
    a = max(0, int((time - reach) * RATE) - width)
    x = loudness(data[a : max(a, int((time + reach) * RATE) + width)])
    if len(x) < 4 * width:
        return []
    total = np.concatenate([[0], np.cumsum(x, dtype=float)])
    level = (total[width:] - total[:-width]) / width
    floor = 40 + 0.02 * x.max()
    rise = np.log((level[width:] + floor) / (level[:-width] + floor))
    found = []
    while len(found) < 4 and rise.max() >= 0.35:
        k = int(rise.argmax())
        found.append(((a + k + width) / RATE, float(rise[k])))
        rise[max(0, k - 2 * width) : k + 2 * width] = 0
    return found


def _solve(weight, bend, y):
    """The curve z near y with few bends: (W + D'BD) z = W y, D the second difference, by a banded Cholesky."""
    n = len(y)
    main, one, two = weight.astype(float), np.zeros(n), np.zeros(n)
    main[:-2] += bend
    main[1:-1] += 4 * bend
    main[2:] += bend
    one[:-2] -= 2 * bend
    one[1:-1] -= 2 * bend
    two[:-2] += bend
    d, e, f, z = (np.zeros(n + 2) for _ in range(4))  # two empty places at the end serve i - 1 and i - 2 as well
    for i in range(n):
        d[i] = main[i] - d[i - 1] * e[i - 1] ** 2 - d[i - 2] * f[i - 2] ** 2
        e[i] = (one[i] - d[i - 1] * e[i - 1] * f[i - 1]) / d[i]
        f[i] = two[i] / d[i]
        z[i] = weight[i] * y[i] - e[i - 1] * z[i - 1] - f[i - 2] * z[i - 2]
    z[:n] /= d[:n]
    for i in range(n - 2, -1, -1):
        z[i] -= e[i] * z[i + 1] + f[i] * z[i + 2]
    return z[:n]


def smooth(y, weight, stiff, wide=0.03, bend=0.008):
    """Smooth pulse times. A pulse further than `wide` from the curve loses its weight, a real change of tempo
    stays, because one large bend costs little."""
    if len(y) < 4:
        return y.copy()
    z = _solve(weight, np.full(len(y) - 2, stiff * 0.1), y)
    for k in (4, 2, 1.4, 1, 1, 1):
        give = 1 / (1 + (np.diff(z, 2) / (bend * k)) ** 2) ** 2
        give[:2] = give[-2:] = 1  # nothing follows that could prove a change
        trust = 1 / (1 + ((y - z) / (wide * k)) ** 2) ** 2
        # A floor for both, or a stretch without weight could drift anywhere.
        z = _solve(weight * np.maximum(trust, 0.02), stiff * np.maximum(give, 0.002), y)
    return z


def exact_times(data, beat, pulses):
    """Seconds of every pulse. The network is a steady 0 to 25 ms late, so the attacks of the song set the offset."""
    raw = pulses.astype(float)
    for i, p in enumerate(pulses):
        a = max(1, p - 2)
        k = a + int(np.argmax(beat[a : p + 3])) if len(beat[a : p + 3]) else p
        if 0 < k < len(beat) - 1:
            left, top, right = beat[k - 1 : k + 2]
            curve = left - 2 * top + right
            raw[i] = k + (np.clip(0.5 * (left - right) / curve, -0.5, 0.5) if curve < -1e-6 else 0)
    sure = np.clip((beat[np.clip(pulses, 0, len(beat) - 1)] + 3) / 6, 0.05, 1)
    times = smooth(raw / FPS, sure, 3.0)
    found = [attacks(data, t) for t in times]
    gaps = np.array([a - t for t, row in zip(times, found) for a, _ in row])
    if len(gaps):
        power = np.array([min(s, 2) for row in found for _, s in row])
        grid = np.arange(-0.05, 0.0501, 0.001)
        crowd = (power * np.exp(-0.5 * ((grid[:, None] - gaps) / 0.003) ** 2)).sum(1)
        late = grid[int((crowd * np.exp(-0.5 * ((grid + 0.008) / 0.03) ** 2)).argmax())]
        near = abs(gaps - late) < 0.006
        times = times + (np.average(gaps[near], weights=power[near]) if near.any() else late)
    # An attack that agrees with the network and its usual delay is exact. The others belong to other notes.
    weight = sure * 0.3
    for i, row in enumerate(found):
        good = [(min(s, 2) - abs(a - times[i]) / 0.006, a, s) for a, s in row if abs(a - times[i]) < 0.013]
        if good:
            _, times[i], strength = max(good)
            weight[i] = 1 + min(strength, 2)
    return smooth(times, weight, 6.0, 0.008)


# --- Bars, meter and tempo --------------------------------------------------


def near_pulse(x, pulses):
    return np.array([x[max(0, p - 2) : p + 3].max(initial=-7) for p in pulses]).clip(-7, 7)


def count_bars(down, m, irregular=9.0):
    """The place of every pulse in a bar of m pulses, and how well that fits. A shorter or longer bar is allowed
    where the network is sure, at the price `irregular`."""
    first, other = -np.log1p(np.exp(-down)), -np.log1p(np.exp(down))
    cost = np.tile(other[:, None], (1, m))
    cost[:, 0] = first
    total, links = cost[0].copy(), []
    for row in cost[1:]:
        best = int(total.argmax())
        moved, source = np.roll(total, 1), np.roll(np.arange(m), 1)
        if total[best] - irregular > moved[0]:
            moved[0], source[0] = total[best] - irregular, best
        total = moved + row
        links.append(source)
    places = [int(total.argmax())]
    fit = float(total.max()) / len(down)
    for link in reversed(links):
        places.append(int(link[places[-1]]))
    return fit, np.array(places[::-1])


def played(data, times, parts):
    """How strong the attacks are on each of `parts` even places in every pulse, as (pulses, parts)."""
    size = RATE // 200
    x = np.log(loudness_blocks(data, size) + 60)
    rise = np.clip(x[2:] - x[:-2], 0, 2)
    rise = np.lib.stride_tricks.sliding_window_view(np.pad(rise, 2), 5).max(1)
    at = times[:-1, None] + np.arange(parts) / parts * np.diff(times)[:, None]
    return np.interp(at, (np.arange(len(rise)) + 1) * size / RATE, rise)


def in_thirds(attack):
    """Whether every pulse is played in three even parts. A shuffle plays only the last one."""
    at = attack.mean(0)
    return min(at[4], at[8]) > 1.25 * max(at[6], at[3], at[9], 0.02)


def odd_bar(attack):
    """2.5 or 3.5 if the rhythm repeats after so many pulses, as in 5/8 and 7/8."""
    x = attack.ravel() - attack.mean()

    def again(pulses):
        """How alike the song is to itself one, two and three times so many pulses later."""
        lags = [int(attack.shape[1] * pulses * k) for k in (1, 2, 3)]
        return np.mean([np.dot(x[:-n], x[n:]) / (len(x) - n) if 2 * n < len(x) else 0 for n in lags])

    for bar in (3.5, 2.5):
        pair = again(2 * bar) > 1.15 * max(again(2 * bar - 1), again(2 * bar + 1), 0)
        if pair and again(bar) > 1.4 * max(again(bar - 1), again(bar + 1), 0):
            return bar
    return None


def loudness_blocks(data, size, chunk=4000):
    """The highest level in every block of `size` samples, read in pieces."""
    n = len(data) // size
    out = np.zeros(n, "f")
    for a in range(0, n, chunk):
        part = data[a * size : min(n, a + chunk) * size]
        out[a : a + chunk] = loudness(part).reshape(-1, size).max(1)
    return out


def signature(rate, m, down, places, thirds):
    """(numerator, denominator, quarter notes per pulse, sure) for m pulses in a bar at `rate` pulses a minute."""
    if thirds and m in (2, 4):
        return (6 if m == 2 else 12), 8, 1.5, True
    if m == 6:
        # Six fast pulses alone prove nothing. In 6/8 the fourth one is stronger than its neighbours.
        four = down[places == 3].mean() - down[(places != 3) & (places != 0)].mean()
        return (6, 8, 0.5, four > 2) if rate > 135 else (6, 4, 1.0, False)
    if m == 7:
        return (7, 8, 0.5, True) if rate > 170 else (7, 4, 1.0, False)
    if m == 2:
        return 4, 4, 1.0, False
    return m, 4, 1.0, m != 3 or rate < 190


def chosen_meter(meter, rate, down):
    """Pulses per bar and quarter notes per pulse for the meter the player chose."""
    bar = meter[0] * 4 / meter[1]
    rows = []
    for quarters in (0.5, 1.0, 1.5, 2.0):
        m = round(bar / quarters)
        if 1 <= m <= 12 and m * quarters == bar and (quarters != 1.5 or meter[1] == 8):
            # A pulse is a quarter note unless the meter counts in eighths.
            odd = abs(np.log2(quarters)) if meter[1] != 8 else quarters == 1 and meter[0] % 3 == 0
            rows.append((count_bars(down, m)[0] - odd - 0.4 * abs(np.log2(rate * quarters / 105)), quarters))
        elif quarters == 1 and bar % 1 == 0.5:
            rows.append((count_bars(down, int(2 * bar))[0] - 0.4 * abs(np.log2(rate / 105)), quarters))
    return max(rows)[1] if rows else 1.0


def find_pulses(beat, bpm=None):
    """The best row of pulses and the strength of the best other tempo."""
    rows = []
    for length in pulse_lengths(beat):
        pulses = chain(beat, local_length(beat, length))
        if len(pulses) > 7:
            rows.append((explained(beat, pulses), pulses))
            even = even_row(beat, pulses)
            # Most music is steady, so the even row wins if it fits about as well.
            rows.append((explained(beat, even) + EVEN_BONUS, even))
    if not rows or max(r[0] for r in rows) < -4:
        raise Trouble("beat")
    rows.sort(key=lambda r: -r[0])
    if bpm:
        # The player's tempo also says which of the possible pulses is the beat.
        def far(row):
            return min(abs(np.log2(60 * FPS / np.median(np.diff(row[1])) * q / bpm)) for q in (0.5, 1, 1.5))

        close = [r for r in rows if far(r) < 0.12]
        rows = (close or rows[:1]) + rows
    rate = len(rows[0][1])
    others = [r[0] for r in rows if abs(np.log2(len(r[1]) / rate)) > 0.4]
    return follow_end(beat, rows[0][1]), rows[0][0], max(others, default=-9)


def sounding(data):
    """Where the music begins and ends, in seconds."""
    x = loudness_blocks(data, RATE // 100)
    loud = np.flatnonzero(x > max(24, 0.002 * x.max(initial=0)))
    if not len(loud):
        raise Trouble("audio")
    return loud[0] / 100, min((loud[-1] + 1) / 100, len(data) / RATE)


def first_pulse(strong, m):
    """The pulse that opens the first bar: the count that most of the song agrees on, and whether that is clear."""
    _, places = count_bars(strong, m)
    votes = np.bincount((np.arange(len(places)) - places) % m, minlength=m)
    on = [strong[k::m].mean() if len(strong[k::m]) else -7 for k in range(m)]
    best = int(votes.argmax())
    clear = votes[best] > 0.9 * len(places) and on[best] - max(on[:best] + on[best + 1 :], default=-7) > 1.5
    return best, clear


def best_tempo(lines, bar, bpm=None):
    """The tempo whose even bars lie closest to the lines, as (bpm, seconds of line 0, largest distance).

    A round number wins when it fits as well, because the player reads it and other tools are set to it.
    """
    k = np.arange(len(lines))
    slope = np.polyfit(k, lines, 1)[0]

    def fit(value):
        rest = lines - k * bar * 60 / value
        middle = (rest.max() + rest.min()) / 2
        # The first bar is what the player hears against the count-in, so it may be 8 ms off at most.
        start = float(np.clip(middle, rest[0] - 0.008, rest[0] + 0.008))
        return value, start, float(abs(rest - start).max())

    if bpm:
        return fit(round(bpm, 2))
    exact = float(np.clip(60 * bar / slope, 20, 300))
    for value in (round(exact), round(exact * 2) / 2):
        row = fit(value)
        if row[2] <= 0.010:
            return row
    return min((fit(round(exact + d, 2)) for d in (-0.01, 0, 0.01)), key=lambda row: row[2])


def find_meter(data, times, strong, meter=None):
    """Numerator and denominator, quarter notes per pulse, and whether that is clear."""
    rate = 60 / float(np.median(np.diff(times)))
    if meter:
        return list(meter), chosen_meter(meter, rate, strong), True
    fits = {m: count_bars(strong, m) for m in range(2, 8)}
    m = max(fits, key=lambda k: fits[k][0])
    # Two short bars explain the same beats as a long one. The short bar is what a player counts.
    m = next(k for k in fits if m % k == 0 and fits[k][0] > fits[m][0] - 0.03)
    attack = played(data, times, 12)
    top, low, quarters, clear = signature(rate, m, strong, fits[m][1], in_thirds(attack))
    odd = odd_bar(attack) if quarters == 1 and fits[m][0] < -0.2 else None
    if odd:
        return [round(2 * odd), 8], 1.0, True
    return [top, low], quarters, clear and max(fits[k][0] for k in fits if k != m) < fits[m][0] - 0.1


def moved_pulse(times, downbeat, eighth):
    """The place in the row of pulses where the player wants bar 1, on the nearest eighth note."""
    pace = float(np.median(np.diff(times)))
    at = np.interp(downbeat, times, np.arange(len(times)))
    at += (min(0, downbeat - times[0]) + max(0, downbeat - times[-1])) / pace
    return round(float(at) / eighth) * eighth


def bar_lines(times, beats, bar, begin, end):
    """Seconds of every bar line from the first music to the last, and how many bars lie before beat 0.

    Up to half a bar of music before bar 1 fits into the silent bar. A longer one gets bars of its own.
    """
    k = min(8, len(times) - 1)
    left, right = (times[k] - times[0]) / (beats[k] - beats[0]), (times[-1] - times[-1 - k]) / (beats[-1] - beats[-1 - k])
    far = 4000
    x = np.concatenate([[beats[0] - far], beats, [beats[-1] + far]])
    t = np.concatenate([[times[0] - far * left], times, [times[-1] + far * right]])
    front = max(0, int(np.ceil((-np.interp(begin, t, x) - bar / 2) / bar - 1e-6)))
    count = max(2, int(np.ceil(np.interp(end, t, x) / bar - 1e-6)))
    return np.interp(np.arange(-front, count + 1) * bar, x, t), front


def too_free(lines, bar, bpm):
    """How many bars from the start can be made even, or None if the song has no tempo to lock to."""
    ratio = np.diff(lines) * bpm / (bar * 60)
    wild = (ratio < 0.75) | (ratio > 1.33)
    keep = len(ratio)
    while keep and wild[keep - 1]:
        keep -= 1  # A slow ending keeps its own speed.
    ratio, wild = ratio[:keep], wild[:keep]
    if keep < 2 or wild.sum() > max(1, 0.03 * keep) or np.percentile(abs(np.log(ratio)), 90) > 0.16:
        return None
    return keep


def decide(data, heard, wish):
    """The exact bars of a recording, or Trouble("beat").

    `rows` are the bar lines as [beat in the WAV, second in the recording]. Between two rows time is linear.
    """
    beat, down = heard
    begin, end = sounding(data)
    pulses, strength, other = find_pulses(beat, wish["bpm"])
    times = exact_times(data, beat, pulses)
    # The network goes on counting through silence.
    keep = (times > begin - 0.06) & (times < end)
    pulses, times = pulses[keep], times[keep]
    if len(times) < 8:
        raise Trouble("beat")
    strong = near_pulse(down, pulses)
    meter, quarters, clear_meter = find_meter(data, times, strong, wish["meter"])
    bar, factor = meter[0] * 4 / meter[1], wish["factor"]
    if wish["downbeat"] is None:
        # With half a pulse at the end of a bar, two bars make a whole number of pulses.
        m = bar / quarters
        first, clear_first = first_pulse(strong, max(1, round(m if m % 1 == 0 else 2 * m)))
    else:
        first, clear_first = moved_pulse(times, wish["downbeat"], 0.5 / quarters / factor), True
    beats = (np.arange(len(times)) - first) * quarters * factor
    lines, front = bar_lines(times, beats, bar, begin, end)
    while front and wish["downbeat"] is None and lines[front - 1] > begin - 0.06:
        front -= 1  # A bar full of music is no pickup, the network only missed its first beat.
    # Bars that were only counted on, before and after the pulses, say nothing about the tempo.
    inside = (lines > times[0] - 0.05) & (lines < times[-1] + 0.05)
    known = lines[inside] if inside.sum() > 2 else lines
    bpm, start, off = best_tempo(known, bar, wish["bpm"] and wish["bpm"] * factor)
    if not 20 <= bpm <= 300:
        return decide(data, heard, dict(wish, factor=1.0))
    song = dict(meter=meter, bar=bar, bpm=bpm, factor=factor, front=front, begin=begin, end=end)
    song.update(drift=off, lock=False, even=False)
    # Pulses that hardly explain the music are no reason to change its time.
    even = too_free(lines, bar, bpm) if wish["lock"] and (off <= STEADY or strength > WEAK) else None
    beat_at = bar * (1 + np.arange(len(lines)))
    if even is None:
        # The recording keeps its own time. Its bar lines fall between the lines of Live's grid.
        song["rows"] = np.stack([bar + (lines - lines[0]) * bpm / 60, lines], axis=1)
    elif off <= STEADY:
        shift = start - (np.flatnonzero(inside)[0] if inside.sum() > 2 else 0) * bar * 60 / bpm
        song.update(lock=True, even=True, rows=np.stack([beat_at, shift + (beat_at - bar) * 60 / bpm], axis=1))
    else:
        tail = lines[even] + (beat_at[even:] - beat_at[even]) * 60 / bpm
        song.update(lock=True, rows=np.stack([beat_at, np.concatenate([lines[:even], tail])], axis=1))
    song["downbeat"] = float(song["rows"][front, 1])
    guess = wish["bpm"] is None and factor == 1
    song["unsure"] = [
        name
        for name, doubt in (
            ("downbeat", not clear_first),
            ("tempo", guess and (other > 0.7 * strength or not 65 <= bpm <= 170)),
            ("meter", not clear_meter),
            ("alignment", wish["lock"] and not song["lock"]),
        )
        if doubt
    ]
    return song


# --- The music for Live -----------------------------------------------------


def beat_to_second(rows, beat):
    return _along(rows[:, 0], rows[:, 1], beat)


def second_to_beat(rows, second):
    return _along(rows[:, 1], rows[:, 0], second)


def _along(x, y, value):
    """Linear between the rows. Before the first and after the last one the nearest slope goes on."""
    value = np.asarray(value, float)
    first, last = (y[1] - y[0]) / (x[1] - x[0]), (y[-1] - y[-2]) / (x[-1] - x[-2])
    result = np.interp(value, x, y)
    return result + np.minimum(0, value - x[0]) * first + np.maximum(0, value - x[-1]) * last


def frames_of(song, tail=0.3):
    """Length of the finished WAV: the silent bar, the music, and a moment for the last note to ring."""
    return int(np.ceil((float(second_to_beat(song["rows"], song["end"])) * 60 / song["bpm"] + tail) * RATE))


def _mono(source, a, b):
    """Samples a to b as a quiet copy for comparisons, with silence outside the recording."""
    part = source[max(0, a) : max(0, b)].astype("f").mean(axis=1)
    return np.pad(part, (max(0, -a) if b > 0 else b - a, 0))[: b - a] if a < 0 else np.pad(part, (0, b - a - len(part)))


def _likeness(source, old, new, size, reach):
    """For every lag from -reach to reach: how alike the music from `old` and from `new` + lag is, 1 at best."""
    a = _mono(source, old, old + size)
    b = _mono(source, new - reach, new + reach + size)
    product = np.correlate(b, a, "valid")
    energy = np.concatenate([[0], np.cumsum(b.astype(float) ** 2)])
    return product / np.sqrt((energy[size:] - energy[:-size] + size) * (np.dot(a, a) + size))


FADE = 1024


def plan_cuts(source, out, src):
    """Where to skip or repeat a few milliseconds so that sample src[k] of the source lands on sample out[k].

    Returns [(sample in the output, offset source - output before, offset after, likeness)]. A cut sits away from
    attacks and joins two places where the waves line up, so a held note has no hole.
    """
    cuts, offset = [], int(src[0] - out[0])
    reach = RATE // 125
    for k in range(len(out) - 1):
        length, change = int(out[k + 1] - out[k]), int(src[k + 1] - out[k + 1]) - offset
        count = int(np.ceil(abs(change) / (0.02 * RATE))) if abs(change) > 0.003 * RATE else 0
        count = min(count, max(1, length // (3 * FADE)))
        goal = offset
        for j in range(count):
            goal += (int(src[k + 1] - out[k + 1]) - goal) / (count - j)
            slot, best = length / count, None
            for part in np.linspace(0.2, 0.8, 5):
                at = int(out[k] + (j + part) * slot) - FADE // 2
                like = _likeness(source, at + offset, at + round(goal), FADE, reach)
                x = loudness(source[max(0, at + offset) : max(0, at + offset) + FADE])
                sharp = 0 if len(x) < FADE else np.log((x[FADE // 2 :].mean() + 50) / (x[: FADE // 2].mean() + 50))
                # A cut that stays near its place keeps the bars exact.
                like = like - 0.25 * (np.arange(-reach, reach + 1) / reach) ** 2 - max(0, sharp)
                i = int(like.argmax())
                if best is None or like[i] > best[0]:
                    best = like[i], at, round(goal) + i - reach
            _, at, new = best
            alike = float(_likeness(source, at + offset, at + new, FADE, 0)[0])
            cuts.append((at, offset, new, max(0.0, alike)))
            offset = new
    return cuts


def render(source, song, chunk=1 << 18):
    """The finished music in pieces of 16-bit stereo. `source` is anything that slices like the recording."""
    out = np.round(song["rows"][:, 0] * 60 * RATE / song["bpm"]).astype(np.int64)
    src = np.round(song["rows"][:, 1] * RATE).astype(np.int64)
    first = song["front"]
    cuts = plan_cuts(source, out, src) if song["lock"] and not song["even"] else []
    offset = int(src[0] - out[0] if cuts else src[first] - out[first])
    total, start, pieces = frames_of(song), 0, []
    for at, old, new, alike in cuts:
        pieces += [(start, at, old, None), (at, at + FADE, old, (alike, 1)), (at, at + FADE, new, (alike, 0))]
        start, offset = at + FADE, new
    pieces.append((start, total, offset, None))
    for a in range(0, total, chunk):
        block = np.zeros((min(chunk, total - a), 2), "f")
        for piece in pieces:
            if piece[0] < a + len(block) and piece[1] > a:
                _add(block, a, source, *piece)
        yield np.clip(np.rint(block), -32768, 32767).astype("<i2")


def _fade(alike, down):
    """One side of a crossfade that keeps the loudness, however alike the two sides are."""
    turn = np.linspace(0, np.pi / 2, FADE, dtype="f")
    a, b = np.cos(turn) ** 2, np.sin(turn) ** 2
    return (a if down else b) / np.sqrt(a * a + b * b + 2 * alike * a * b)


def _add(block, at, source, start, stop, offset, fade):
    a, b = max(start, at, -offset), min(stop, at + len(block), len(source) - offset)
    if b <= a:
        return
    part = source[a + offset : b + offset].astype("f")
    if fade:
        part *= _fade(*fade)[a - start : b - start, None]
    begin = a + offset
    if begin < RATE // 200:
        # The recording may start in the middle of a sound.
        part *= np.minimum(1, (np.arange(begin, begin + len(part)) + 1) / (RATE / 200))[:, None]
    block[a - at : b - at] += part


def measure(source, finished, song):
    """How far the bars of the finished WAV are from their place in ms: (first bar, worst bar, bars compared).

    It compares attacks in the file with attacks in the recording, so it also sees a delay that a filter added.
    """
    step, reach, side = RATE // 1000, 30, 60
    second = 60 * RATE / song["bpm"]
    found = {}
    for k, (beat, time) in enumerate(song["rows"]):
        a, b = round(time * RATE) - (side + reach) * step, round(beat * second) - side * step
        if a < 0 or b < 0 or time > song["end"] - 0.1:
            continue
        old = _rise(source[a : a + 2 * (side + reach) * step], step)
        new = _rise(finished[b : b + 2 * side * step], step)
        if len(new) < 2 * side - 9 or len(old) < 2 * (side + reach) - 9 or max(old[side + reach - 25 : side + reach + 15].max(), new.max()) < 0.5:
            continue  # nothing begins on this bar line
        match = np.correlate(old, new, "valid")
        power = np.concatenate([[0], np.cumsum(old**2)])
        match = match / np.sqrt((power[len(new) :] - power[: -len(new)] + 0.01) * ((new**2).sum() + 0.01))
        best = int(match.argmax())
        # A soft sound fits almost anywhere. Then the place where it belongs is as good as any other.
        found[k] = reach - best if match[best] > 0.6 and match[best] > match[reach] + 0.05 else 0
    if not found:
        return 0.0, 0.0, 0
    return float(abs(found.get(song["front"], 0))), float(max(abs(v) for v in found.values())), len(found)


def _rise(part, step):
    x = loudness(part[: len(part) // step * step]).reshape(-1, step).max(1)
    x = np.log(np.convolve(x, np.ones(4) / 4, "valid") + 60)
    return np.maximum(0, x[4:] - x[:-4])


# --- The old way, until the worker speaks the new messages ---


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
