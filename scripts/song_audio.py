"""Turns a recording into exact bars, music for Live and a chord chart. Only the audio worker runs this.

hear     the beat network over the whole recording, once per source
decide   pulses, meter, first bar and tempo, again for every correction by the player
render   the music for Live: bar k begins at sample round((k + 1) * bar * 60 * RATE / bpm)
listen   which notes sound when, once per source
analyze  sections, key and chords on the bars of a chart

Times are seconds in the recording, beats are quarter notes from the start of the finished WAV.
"""

import numpy as np

from studio_audio import RATE, Trouble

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
    level = np.abs(part.astype("f"))
    return np.maximum(level[:, 0], level[:, 1])  # The same as max(axis=1), several times faster for two channels.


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


def find_pulses(beat, bpm=None, step=lambda: None):
    """The best row of pulses and the strength of the best other tempo."""
    rows = []
    for length in pulse_lengths(beat):
        step()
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


def decide(data, heard, wish, step=lambda: None):
    """The exact bars of a recording, or Trouble("beat").

    `rows` are the bar lines as [beat in the WAV, second in the recording]. Between two rows time is linear.
    """
    beat, down = heard
    begin, end = sounding(data)
    pulses, strength, other = find_pulses(beat, wish["bpm"], step)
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
        return decide(data, heard, dict(wish, factor=1.0), step)
    song = dict(meter=meter, bar=bar, bpm=bpm, factor=factor, front=front, lines=lines, end=end)
    song.update(drift=off, lock=False, even=False)
    # Pulses that hardly explain the music are no reason to change its time.
    even = too_free(lines, bar, bpm) if wish["lock"] and (off <= STEADY or strength > WEAK) else None
    beat_at = bar * (1 + np.arange(len(lines)))
    if even is None:
        song = unlocked(dict(song, unsure=[]))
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


# --- Notes ------------------------------------------------------------------

SLOW = RATE // 4  # 11025 Hz is enough for chords.
SIZE, HOP = 4096, 512  # A window of 371 ms every 46 ms.
LOW, NOTES = 24, 84  # MIDI C1 to B7
FINE = 3  # places per half tone on the scale of the spectrum


def _slow(data, start, stop):
    """Samples start to stop of the recording as mono at 11025 Hz, with silence outside of it."""
    n = np.arange(-31, 32)
    taps = (np.sinc(0.45 * n) * np.kaiser(63, 7)).astype("f")
    x = _mono(data, start * 4 - 31, stop * 4 + 31) / 32768
    return np.lib.stride_tricks.sliding_window_view(x, 63)[::4] @ (taps / taps.sum())


def _scale(tuning):
    """Weights that turn a spectrum into FINE places per half tone, for a band `tuning` half tones above A = 440."""
    count = (NOTES + 15) * FINE
    place = np.arange(count)
    bins = np.arange(1, SIZE // 2 + 1) * SLOW / SIZE
    where = (69 + 12 * np.log2(bins / 440) - tuning - LOW + 1) * FINE
    weights = np.maximum(0, 1 - abs(np.concatenate([[-99], where]) - place[:, None]))
    # The bins of low notes are further apart than the places. There the two nearest ones share the place.
    middle = 440 * 2 ** ((LOW - 1 + place / FINE + tuning - 69) / 12) * SIZE / SLOW
    for i in np.flatnonzero(middle * (2 ** (1 / 12 / FINE) - 1) < 1):
        k = int(middle[i])
        weights[i] = 0
        weights[i, k : k + 2] = 1 - (middle[i] - k), middle[i] - k
    return (weights / np.maximum(weights.sum(1, keepdims=True), 1e-6)).astype("f")


def _spectra(data, tuning=0.0, every=1, step=lambda: None):
    """Spectra on the note scale and the level of every window."""
    window, weights = np.hanning(SIZE).astype("f"), _scale(tuning).T
    out, level = [], []
    starts = np.arange(0, len(data) // 4 + 1, HOP * every) - SIZE // 2
    for block in np.array_split(starts, len(starts) // 256 + 1):
        step()
        sound = _slow(data, block[0], block[-1] + SIZE)
        frames = np.lib.stride_tricks.sliding_window_view(sound, SIZE)[:: HOP * every]
        out.append(abs(np.fft.rfft(frames * window)).astype("f") @ weights)
        level.append(np.sqrt((frames[:, SIZE // 4 : -SIZE // 4] ** 2).mean(1)))
    return np.concatenate(out), np.concatenate(level)


def tuning_of(data):
    """How far the band is above A = 440 in half tones, from -0.5 to 0.5."""
    places = _spectra(data, every=8)[0][:, FINE * 24 : FINE * 72].sum(0).reshape(-1, FINE).sum(0)
    return float(np.angle((places * np.exp(2j * np.pi * np.arange(FINE) / FINE)).sum()) / 2 / np.pi)


def _peaks_only(spectra, width=12 * FINE + 1):
    """How far every place stands out of the octave around it, so bright and dark sounds count the same."""
    x = np.pad(spectra, ((0, 0), (width // 2 + 1, width // 2)), mode="reflect").astype(float)
    x[:, 0] = 0
    total, square = np.cumsum(x, 1), np.cumsum(x * x, 1)
    mean = (total[:, width:] - total[:, :-width]) / width
    spread = np.sqrt(np.maximum((square[:, width:] - square[:, :-width]) / width - mean**2, 0))
    return (np.maximum(spectra - mean, 0) / np.maximum(spread, 1e-6 + 0.02 * spectra.max())).astype("f")


def _played_note(fade):
    """What each of the notes looks like on the scale, with overtones that get weaker by `fade`."""
    x = np.arange((NOTES + 15) * FINE)[:, None]
    note = np.arange(NOTES) + 1
    shape = sum(
        fade ** (h - 1) * np.maximum(0, 1 - abs(x - (note + 12 * np.log2(h)) * FINE) / 2) for h in range(1, 21)
    )
    return (shape / np.linalg.norm(shape, axis=0)).astype("f")


def listen(data, tuning=0.0, step=lambda: None):
    """Strength of the 84 notes every 46 ms, and the level in the last column."""
    spectra, level = _spectra(data, tuning, 1, step)
    spectra = _peaks_only(spectra)
    shapes = np.concatenate([_played_note(fade) for fade in FADES], axis=1)
    together = shapes.T @ shapes
    out = np.zeros((len(spectra), NOTES + 1), "f")
    for a in range(0, len(spectra), 512):
        step()
        sound = spectra[a : a + 512] @ shapes
        found = np.maximum(sound / together.sum(1), 1e-6)
        for _ in range(40):  # Multiplicative steps keep every strength above zero.
            found *= sound / np.maximum(found @ together, 1e-9)
            # Weak notes sink below what the processor calculates at its normal speed. They count for nothing.
            found[found < 1e-20] = 0
        out[a : a + 512, :NOTES] = found.reshape(len(found), -1, NOTES).sum(1)
    out[:, NOTES] = level
    return out


# --- Chords -----------------------------------------------------------------

TONES = {
    "maj": (0, 4, 7),
    "min": (0, 3, 7),
    "dim": (0, 3, 6),
    "aug": (0, 4, 8),
    "sus2": (0, 2, 7),
    "sus4": (0, 5, 7),
    "maj6": (0, 4, 7, 9),
    "min6": (0, 3, 7, 9),
    "maj7": (0, 4, 7, 11),
    "min7": (0, 3, 7, 10),
    "7": (0, 4, 7, 10),
    "minmaj7": (0, 3, 7, 11),
    "dim7": (0, 3, 6, 9),
    "hdim7": (0, 3, 6, 10),
    "maj9": (0, 4, 7, 11, 2),
    "min9": (0, 3, 7, 10, 2),
    "9": (0, 4, 7, 10, 2),
}
QUALITIES = list(TONES)


def _table(text, rows):
    return np.array(text.split(), "f").reshape(2, rows, -1) / 4


FADES = (0.45, 0.7, 0.92)  # overtones of dark, middle and bright sounds

# What was learned from 500 generated songs with known chords (instrument samples and plain tones, melody, drums, four bass styles), for
# the full mix and for separated instruments. A row per quality: its own weight, then twelve notes above the root in
# the low, the high and the bass range. BASS has a row per bass note above the root. All in quarters.
# Chords of four notes got 0.75 on top, because they were taken for plain ones far more often than the other way round.
SOUND = _table("""
25 25 -42 -1 -40 11 -24 -15 12 -8 -31 -35 -15 3 -9 3 -13 8 -5 -4 5 -9 -6 -8 2 -2 0 2 -11 18 -7 -3 7 -2 5 -2 0
14 24 -34 -6 27 -23 -9 -21 21 -25 -29 -21 -11 7 -2 4 5 -8 0 -6 10 -7 -5 0 -7 10 -5 -7 11 -11 -5 -1 8 -10 -1 6 -10
-1 -2 -1 -1 -1 -2 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2
-1 -2 -1 -1 -1 -2 -1 -1 -2 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -2 -1 -1 -2 -1 -1 -1 -1 -1 -1 -2
-8 26 -40 34 -27 -15 -16 0 25 -10 -18 -20 -29 11 -1 11 -7 -7 1 2 12 -7 2 -11 -8 13 -2 4 2 1 -5 -17 5 -4 5 -14 -6
3 28 -25 -7 -27 -19 38 -22 28 -27 -25 -20 -12 5 -9 5 -14 -11 3 -4 8 -10 -5 -9 -5 6 -3 -1 3 -9 12 -18 3 -3 -5 0 -3
3 -2 -1 -2 -1 -2 -1 -1 -2 -2 -1 -2 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -2 -1 -1 -2 -1 -2 -2 -1 -1 -1 -2
-5 17 -25 -12 29 -13 -24 -11 17 -23 32 -22 -15 10 0 8 8 5 -4 -6 14 -8 4 1 -3 9 -4 -10 2 6 -13 -3 16 -15 -10 2 -5
-20 25 -41 -6 -27 21 -11 -17 20 -19 -16 -37 43 5 -5 4 -5 10 -4 4 8 -10 -4 -7 6 18 12 -9 -1 12 -12 3 13 -10 13 1 1
3 24 -41 0 22 -24 -13 -24 17 -17 -29 26 -17 7 0 6 6 -10 5 -7 10 -5 -8 2 -6 16 -9 -2 2 -6 1 0 11 -7 -8 3 -3
11 21 -24 2 -40 11 -22 -13 12 -4 -39 34 -15 6 -10 8 -11 10 0 -5 6 -5 -6 -3 1 0 -6 0 -10 17 -8 1 6 -1 -3 -6 -1
3 -2 -2 -2 -2 -2 -1 -1 -2 -1 -1 -2 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -2 -2 -1 -1 -1 -2 -2 -1 -1 -2 -2
3 -2 -2 -1 -1 -2 -1 -1 -2 -1 -1 -2 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -3 -2 -1 -1 -1 -1 -1 -2 -1 -1 -2 -2
-5 24 -25 3 17 -4 -28 40 -5 -23 -21 27 -21 12 2 -2 10 0 7 4 1 -2 -16 10 -10 19 -14 -2 -1 -12 -8 -1 11 -7 -7 -2 -16
0 -2 -1 -2 -1 -2 -1 -1 -2 -2 -1 -2 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -2 -1 -1 -2 -1 -2 -2 -1 -1 -1 -2
0 -2 -2 -2 -2 -2 -1 -1 -2 -1 -1 -2 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -2 -2 -1 -1 -1 -2 -2 -1 -1 -2 -2
0 -2 -1 -2 -1 -2 -1 -1 -2 -2 -1 -2 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -2 -1 -1 -2 -1 -2 -2 -1 -1 -1 -2

18 28 -15 -1 -45 14 -20 -4 13 -7 -40 -54 -24 9 -18 5 -18 13 -11 -9 8 -6 -15 -13 7 -1 7 10 -17 20 2 -7 10 8 -7 -8 9
10 27 -6 2 27 -22 -6 -29 22 -37 -48 -29 -22 12 -14 9 10 -8 -6 -10 16 -16 -6 0 -7 7 -2 0 13 -14 -7 -1 6 -3 -18 5 0
-1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 0 -1 -1 -1
-1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1
-5 34 -10 35 -30 -18 -26 -1 31 -9 -20 -21 -29 14 -13 14 -13 -11 -5 -2 11 -14 0 -13 -11 7 6 4 -1 1 -14 -14 7 -17 9 -7 -5
-2 30 -9 -9 -24 -21 38 -6 28 -28 -27 -26 -22 18 -12 12 -22 -13 14 -11 19 -20 -5 -10 -3 1 -3 -11 -7 -8 13 -10 2 -8 -5 -7 -2
3 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1
-3 13 -10 -10 26 -16 -35 -20 12 -20 26 -20 -13 9 -3 13 14 9 -10 -11 20 -24 13 -2 -4 5 10 -5 -2 3 -11 -5 14 -11 -16 2 -5
-12 30 -29 -16 -33 18 -7 -15 19 -21 -19 -34 44 4 -13 4 -5 11 -18 9 9 -11 -10 -17 15 11 14 -26 12 2 -14 2 16 -17 9 -5 -2
5 26 -29 -6 20 -35 -13 -34 18 -25 -26 26 -10 8 -16 7 7 -14 11 -14 15 -10 -14 9 -8 13 -11 3 -4 6 -7 -1 8 -8 -9 -3 2
16 22 -13 -1 -44 7 -22 -19 8 -4 -29 31 -12 6 -23 6 -18 11 3 -15 7 -6 -15 1 3 -2 -3 -3 -5 12 -11 -2 9 4 -4 -21 14
3 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1
3 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1
-8 25 -11 -2 14 -13 -11 38 -5 -22 -25 27 -12 15 5 -3 8 -10 13 7 8 -11 -22 20 -16 13 -14 -13 -1 -7 -7 -3 12 -9 -12 -5 -10
0 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1
0 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1
0 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -2 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1 -1
""", 17)
BASS = _table("""
15 8 5 -18 -1 2 -11 -3 10 -17 4 -5 0
7 0 0 0 0 0 0 0 0 0 0 0 0
-6 -2 -1 -1 -1 0 0 0 -1 0 0 0 -1
-2 9 3 2 10 17 -12 -12 6 -6 2 16 -26
0 6 -21 1 8 15 8 -23 8 -5 -1 -9 4
-9 -2 -1 0 -1 -1 -2 -1 -1 0 0 -1 -1
-3 -4 -2 -2 -3 -2 -2 -3 -3 -2 -1 -2 -2
4 7 -20 20 -13 -2 -8 12 12 2 -10 0 -13
3 0 0 0 0 0 0 0 0 0 0 0 0
-2 -4 -2 -1 -2 -1 -1 -1 -2 -1 -1 -1 -2
-3 -9 -4 -4 -7 -5 -3 -4 -6 -3 -3 -4 -5
-3 -7 -3 -2 -2 -4 -2 -2 -4 -2 -2 -2 -4

9 6 10 -19 6 7 -14 0 15 -20 4 -3 7
6 0 0 0 0 0 0 0 0 0 0 0 0
-7 -2 -1 -1 0 0 0 0 -1 0 0 0 -1
5 -3 7 -1 0 24 -15 -10 3 -10 -10 15 -16
6 -2 -23 -1 6 6 8 -24 5 -3 0 -21 11
-11 -2 -1 0 0 -1 -4 -1 -1 0 0 0 -1
-5 -4 -2 -1 -2 -1 -2 -4 -2 -1 -1 -1 -2
6 0 -17 17 -9 -2 -7 5 7 10 -32 -17 -5
3 0 0 0 0 0 0 0 0 0 0 0 0
-3 -4 -2 -1 -2 -1 -1 -1 -2 -1 -1 -1 -2
-5 -9 -4 -4 -7 -5 -3 -4 -7 -3 -2 -3 -5
-4 -7 -2 -1 -1 -3 -1 -1 -4 -1 -1 -1 -3
""", 12)
CHANGE = np.array([2.0, 4.0, 7.0, 8.0])  # price of a new chord on the first, a strong, a weak beat and between beats
OWN = 0.2  # weight of the key
ROOT = (0.1, 0.4)  # head start of the root as bass note, in the mix and in separated parts
SURE = ((0.65, 0.8), (1.0, 0.55))  # from the lead of a chord over the next one to the share that was right

# Every chord with each of its first four notes in the bass: root, place in QUALITIES, bass above the root.
STATES = np.array([(root, q, up) for root in range(12) for q, tones in enumerate(TONES.values()) for up in tones[:4]])
STEP = 0.5  # quarter notes
REST, UNKNOWN = -1, -2  # nobody plays a chord, nobody can tell which


def _between(x, low, high):
    return np.clip((x - low) / (high - low), 0, 1)


def _fold(strength, weight):
    """Twelve pitch classes, each row with length one."""
    notes = (strength * weight).reshape(len(strength), -1, 12).sum(1)  # LOW is a C.
    return notes / np.maximum(np.linalg.norm(notes, axis=1, keepdims=True), 1e-3)


def _evidence(chords, bass):
    """For every step and root: the low, high and bass notes, counted from that root, as (steps, 12, 36)."""
    note = LOW + np.arange(NOTES)
    chords, bass = (np.log1p(20 * x / max(np.percentile(x, 99.5), 1e-6)) for x in (chords, bass))
    low = _fold(chords, _between(note, 40, 53) * _between(note, 72, 64))
    high = _fold(chords, _between(note, 64, 72) * _between(note, 104, 90))
    deep = _fold(bass, _between(note, 58, 47))
    return np.stack([np.concatenate([np.roll(x, -root, 1) for x in (low, high, deep)], 1) for root in range(12)], 1)


def _steps(notes, times):
    """The typical strengths between each pair of times: half median, half mean."""
    at = times * SLOW / HOP
    out = np.zeros((len(times) - 1, notes.shape[1]), "f")
    for i, (a, b) in enumerate(zip(at, at[1:])):
        part = notes[min(int(np.ceil(a + 0.5)), len(notes) - 1) :][: max(1, int(b) - int(np.ceil(a + 0.5)))]
        out[i] = (np.median(part, 0) + part.mean(0)) / 2
    return out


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


MINOR = np.array([4 not in tones and 3 in tones for tones in TONES.values()])
# How often a chord stands on each half tone above the first note of a key, as a rule of thumb: chords with a major
# third, then with a minor one.
USUAL = {
    "major": ((20, 0.3, 1.5, 1, 1.5, 14, 0.2, 14, 1, 0.8, 3, 0.2), (0.6, 0.2, 7, 0.2, 5, 1.5, 0.5, 1, 0.2, 13, 0.2, 0.8)),
    "minor": ((0.6, 0.7, 0.4, 7, 0.2, 1.5, 0.2, 6, 11, 0.2, 10, 0.2), (22, 0.2, 1.5, 0.2, 0.2, 9, 0.2, 5, 0.2, 0.2, 0.7, 0.2)),
}


def _usual(tonic, mode):
    """For every state how usual its chord is in a key, as a logarithm."""
    up = (STATES[:, 0] - tonic) % 12
    return np.log(np.where(MINOR[STATES[:, 1]], *(np.array(USUAL[mode][k])[up] for k in (1, 0))))


def _key(path, strong):
    """(tonic, mode) in which the chords of the song are the most usual. The first and last ones count more."""
    weight = 1.0 + strong
    weight[:8] += 1
    weight[-8:] += 1
    return max(((tonic, mode) for mode in USUAL for tonic in range(12)), key=lambda key: (weight * _usual(*key)[path]).sum())


def harmony(chart, full, parts=None, offset=0.0, step=lambda: None):
    """Key and chords on the grid of a chart. `full` is listen() of the recording, `parts` of the instruments that
    carry the chords and of the bass alone, `offset` the second of the recording where the chart begins to count."""
    beats = np.append(np.arange(chart["start"], chart["beats"] - 0.05, STEP), chart["beats"])
    times = beat_to_second(np.array(chart["map"]), beats) + offset
    tier = int(parts is not None)
    chords, bass = (_steps(x, times) for x in (parts if tier else (full, full)))
    step()
    evidence = _evidence(chords[:, :NOTES], bass[:, :NOTES])
    root, q, up = STATES.T
    weights, low = SOUND[tier], BASS[tier]
    chord_score = evidence @ weights[:, 1:].T + weights[:, 0]
    bass_score = evidence[:, :, 24:] @ low[:, 1:].T + low[:, 0]
    score = chord_score[:, root, q] + bass_score[:, root, up]
    bar = chart["meter"][0] * 4 / chart["meter"][1]
    place = (beats[:-1] - chart["start"]) % bar
    middle = 1.5 if chart["meter"][1] == 8 and chart["meter"][0] % 3 == 0 else 2.0
    strong = place % middle < 0.01
    cost = np.choose(np.where(place < 0.01, 0, np.where(strong, 1, np.where(place % 1 < 0.01, 2, 3))), CHANGE)
    step()
    key = _key(_best_path(score, cost), strong)
    path = _best_path(score + OWN * _usual(*key), cost)
    # The scores know bass lines that walk away from the root. What is heard over the whole chord decides, though, so a
    # steady third in the bass is an inversion.
    lowest = evidence[:, :, 24:] + 0.1 * bass_score
    lowest[:, :, 0] += ROOT[tier]
    # How much of what sounds belongs to the chord that was chosen.
    at = np.arange(len(path)), STATES[path, 0]
    tones = np.array([np.isin(np.arange(12), tones) for tones in TONES.values()])[STATES[path, 1]]
    belongs = ((evidence[at][:, :12] ** 2 + evidence[at][:, 24:] ** 2) * tones).sum(1) / 2
    return {
        "tier": ("fast", "pro")[tier],
        "analysis": ANALYSIS,
        "tonic": key[0],
        "mode": key[1],
        "chords": _spans(beats, path, score, lowest, place, _silent(chords, 0.04 if tier else 0.01), belongs, SURE[tier]),
    }


def _silent(chords, limit):
    """Steps where nobody plays a chord: the music stops, or only drums go on."""
    strongest = chords[:, :NOTES].max(1)
    around = np.lib.stride_tricks.sliding_window_view(np.pad(strongest, 2, mode="edge"), 5)
    level = chords[:, NOTES]
    return (np.median(around, 1) < 0.5 * np.median(strongest)) | (level < limit * np.percentile(level, 90))


def _spans(beats, path, score, lowest, place, silent, belongs, sure):
    """[start, end, root, bass, quality, confidence] without gaps. The bass is decided once per chord and bar, so a
    walking bass line doesn't change the chord."""
    root, q, _ = STATES[path].T
    root, q = np.where(silent, REST, root), np.where(silent, 0, q)
    same = STATES[:, 0] * 100 + STATES[:, 1]
    alone = np.where(same[None] == same[path][:, None], -np.inf, score).max(1)
    margin = score[np.arange(len(path)), path] - alone
    rows, leads = [], []
    begin = 0
    for i in range(1, len(path) + 1):
        if i < len(path) and (root[i], q[i]) == (root[begin], q[begin]) and place[i] > 0.01:
            continue
        r, quality = int(root[begin]), QUALITIES[q[begin]]
        if r >= 0 and belongs[begin:i].mean() < 0.5:
            r, quality = UNKNOWN, QUALITIES[0]
        low = r
        if r >= 0:
            tones = np.array(TONES[quality][:4])
            weight = np.where(place[begin:i] % 1 < 0.01, 1.0, 0.5)
            weight[0] *= 2
            low = (r + int(tones[(weight @ lowest[begin:i, r, tones]).argmax()])) % 12
        if rows and rows[-1][2:] == [r, low, quality]:
            rows[-1][1] = beats[i]
            leads[-1] += list(margin[begin:i])
        else:
            rows.append([beats[begin], beats[i], r, low, quality])
            leads.append(list(margin[begin:i]))
        begin = i
    for row, lead in zip(rows, leads):
        row[:2] = round(float(row[0]), 4), round(float(row[1]), 4)
        chance = 1 / (1 + np.exp(-sure[0] - sure[1] * np.mean(lead)))
        row.append(round(float({REST: 1.0, UNKNOWN: 0.0}.get(row[2], chance)), 2))
    return rows


# --- Sections and the chart -------------------------------------------------


def sections(data, chart):
    """[start, end, name] of parts that sound different. Parts that sound alike get the same letter, because the
    sound alone doesn't tell a verse from a chorus."""
    bar = chart["meter"][0] * 4 / chart["meter"][1]
    count = round((chart["beats"] - chart["start"]) / bar)
    lines = chart["start"] + bar * np.arange(count + 1)
    window = np.hanning(2048).astype("f")
    bands = np.unique(np.geomspace(2, 900, 36).astype(int))
    features = np.zeros((count, len(bands)))
    for i, (a, b) in enumerate(_pairs(np.round(beat_to_second(np.array(chart["map"]), lines) * RATE).astype(int))):
        sound = _mono(data, a, max(b, a + 4096))
        starts = np.linspace(0, len(sound) - 2048, 32, dtype=int)
        spectrum = abs(np.fft.rfft(np.lib.stride_tricks.sliding_window_view(sound, 2048)[starts] * window)).mean(0)
        features[i] = np.sqrt(np.add.reduceat(spectrum, bands))
        features[i] /= max(1, np.linalg.norm(features[i]))
    # Four bars before and after a line should differ, and be alike among themselves.
    change = np.zeros(count)
    for i in range(4, count - 3):
        left, right = features[i - 4 : i], features[i : i + 4]
        change[i] = ((left.mean(0) - right.mean(0)) ** 2).sum() - 0.5 * (left.var(0).sum() + right.var(0).sum())
    begins = [0]
    for i in np.argsort(-change):
        if change[i] < 0.12 or len(begins) == 16:
            break
        if all(abs(i - other) >= 4 for other in begins):
            begins.append(int(i))
    begins.sort()
    letters, rows = [], []
    for a, b in _pairs(begins + [count]):
        sound = features[a:b].mean(0)
        k = next((k for k, other in enumerate(letters) if ((sound - other) ** 2).sum() < 0.08), len(letters))
        if k == len(letters):
            letters.append(sound)
        rows.append([float(lines[a]), float(lines[b]), "ABCDEFGHIJKLMNOP"[k]])
    rows[-1][1] = chart["beats"]
    return rows


def _pairs(values):
    return zip(values, values[1:])


def unlocked(song):
    """The same song in the time of the recording: its bar lines fall between the lines of Live's grid."""
    lines = song["lines"]
    rows = np.stack([song["bar"] + (lines - lines[0]) * song["bpm"] / 60, lines], axis=1)
    unsure = song["unsure"] + ["alignment"] * song["lock"]
    return dict(song, rows=rows, lock=False, even=False, downbeat=float(rows[song["front"], 1]), unsure=unsure)


def chart_of(song):
    """The chart without its chords: tempo, meter and the time map."""
    rows = song["rows"]
    if rows[0, 1] < 0:  # The first bar line can lie before the recording. The map begins with its first sample.
        inside = rows[:, 1] > 0.001
        rows = np.concatenate([[[float(second_to_beat(rows, 0)), 0.0]], rows[inside]])
    return {
        "bpm": song["bpm"],
        "meter": song["meter"],
        "beats": round(float(second_to_beat(rows, song["end"])), 4),
        "start": round(float(song["rows"][song["front"], 0]), 4),
        "lock": song["lock"],
        "drift_ms": round(song["drift"] * 1000, 1),
        "map": [[round(float(beat), 4), round(float(second), 4)] for beat, second in rows],
    }
