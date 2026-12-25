"""Turns a recording into exact bars, music for Live and a chord chart. Only the audio worker runs this.

hear     the beat network over the whole recording, once per source
decide   pulses, meter, first bar and tempo, again for every correction by the player
render   the music for Live: bar k begins at sample round((k + 1) * bar * 60 * RATE / bpm)
chart_of the chart of these bars. Its key and chords come from song_chords.py

Times are seconds in the recording, beats are quarter notes from the start of the finished WAV.
"""

import numpy as np

from studio_audio import RATE, Trouble

HEARD, RENDERER = 3, 2  # Numbers in the name of the cached answers of hear(), and in every finished song.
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


def follow_end(beat, pulses, keep=24):
    """Follow a slowing end from beat to beat. The ten-second windows are too slow for it.

    It has to begin where the pulses are still right: with 8 of them 70 of 600 beats of slowing ends had no pulse, with 24
    only 7."""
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
    """How strong the attacks are on each of `parts` even places in every pulse, as (pulses, parts).

    Read from the steps between the samples, because the waves of a loud bass rise and fall like attacks."""
    size = RATE // 200
    x = np.log(loudness_blocks(data, size, steps=True) + 60)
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


def loudness_blocks(data, size, steps=False, chunk=4000):
    """The highest level in every block of `size` samples, or the largest step between two samples, read in pieces."""
    n = len(data) // size
    out = np.zeros(n, "f")
    for a in range(0, n, chunk):
        part = data[a * size : min(n, a + chunk) * size]
        if steps:
            part = np.diff(part.astype("f"), axis=0, prepend=part[:1])
        out[a : a + chunk] = loudness(part).reshape(-1, size).max(1)
    return out


def possible(bpm):
    """Whether a chart may have this tempo, in quarter notes a minute. The library takes no other."""
    return 20 <= bpm <= 300


def signature(rate, m, down, places, thirds):
    """(numerator, denominator, quarter notes per pulse, sure) for m pulses in a bar at `rate` pulses a minute."""
    if thirds and m in (2, 4) and possible(1.5 * rate):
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
        if 1 <= m <= 12 and m * quarters == bar and (quarters != 1.5 or meter[1] == 8) and possible(rate * quarters):
            # A pulse is a quarter note unless the meter counts in eighths.
            odd = abs(np.log2(quarters)) if meter[1] != 8 else quarters == 1 and meter[0] % 3 == 0
            rows.append((count_bars(down, m)[0] - odd - 0.4 * abs(np.log2(rate * quarters / 105)), quarters))
        elif quarters == 1 and bar % 1 == 0.5:
            rows.append((count_bars(down, int(2 * bar))[0] - 0.4 * abs(np.log2(rate / 105)), quarters))
    return max(rows)[1] if rows else 1.0


def find_pulses(beat, bpm=None, step=lambda: None):
    """The best row of pulses, its strength, and the strength of the best other tempo."""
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
    first, last = with_a_beat(beat, follow_end(beat, rows[0][1]))
    if last - first < len(beat):
        pulses, strength, other = find_pulses(beat[first:last], bpm, step)
        return pulses + first, strength, other
    if bpm:
        # The player's tempo also says which of the possible pulses is the beat.
        def far(row):
            return min(abs(np.log2(60 * FPS / np.median(np.diff(row[1])) * q / bpm)) for q in (0.5, 1, 1.5))

        close = [r for r in rows if far(r) < 0.12]
        rows = (close or rows[:1]) + rows
    rate = len(rows[0][1])
    others = [r[0] for r in rows if abs(np.log2(len(r[1]) / rate)) > 0.4]
    return follow_end(beat, rows[0][1]), rows[0][0], max(others, default=-9)


def with_a_beat(beat, pulses):
    """Between which two answers the network hears a beat.

    In a long talk before the song and in the applause after it the pulses go on from doubt to doubt, at a speed of their
    own, and would spoil the tempo of the song. A few pulses at an end stay, because the last beats are often weak."""
    said = near_pulse(beat, pulses)
    total = np.append(0, np.cumsum(said))
    end = int((total - np.minimum.accumulate(total)).argmax())
    begin = int(total[: end + 1].argmin())
    if end - begin < max(32, len(pulses) / 2):
        return 0, len(beat)
    # The network guesses some beats before the band comes in. The talk over them pulls them up to 70 ms away in exact_times().
    sure = begin + int((said[begin:end] > np.median(said[begin:end]) / 2).argmax())
    return pulses[sure] - 10 if begin >= 8 else 0, pulses[end - 1] + 10 if end <= len(pulses) - 8 else len(beat)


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
    exact = float(np.clip(60 * bar / slope, 20.01, 299.99))  # A hundredth more or less has to be possible too.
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


def far_ends(times, beats):
    """Both rows with one more pulse far before and one far behind them, so that the pace of the nearest eight goes on."""
    k, far = min(8, len(times) - 1), 1000
    return [np.concatenate([[row[0] - far * (row[k] - row[0])], row, [row[-1] + far * (row[-1] - row[-1 - k])]])
            for row in (times, beats)]


def moved_pulse(times, downbeat, eighth):
    """The place in the row of pulses where the player wants bar 1, on the nearest eighth note."""
    return round(float(np.interp(downbeat, *far_ends(times, np.arange(len(times))))) / eighth) * eighth


def bar_lines(times, beats, bar, begin, end):
    """Seconds of every bar line from the first music to the last, and how many bars lie before beat 0.

    Up to half a bar of music before bar 1 fits into the silent bar. A longer one gets bars of its own.
    """
    t, x = far_ends(times, beats)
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
    if not possible(factor * (wish["bpm"] or quarters * 60 / np.median(np.diff(times)))):
        factor = 1.0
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
    for _ in range(4):  # Neither do the bars of a slowing end.
        if len(known) > 3 and known[-1] - known[-2] > 1.1 * np.median(np.diff(known)):
            known = known[:-1]
    bpm, start, off = best_tempo(known, bar, wish["bpm"] and wish["bpm"] * factor)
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
    offset = int(src[song["front"]] - out[song["front"]])
    total, start, pieces = frames_of(song), 0, []
    for at, old, new, alike in plan_cuts(source, out, src):  # None for a steady song, and none for one in its own time.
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


# --- Sections and the chart -------------------------------------------------


def sections(data, chart):
    """[start, end, name] of parts that sound different. Parts that sound alike get the same letter, because the
    sound alone doesn't tell a verse from a chorus."""
    bar = chart["meter"][0] * 4 / chart["meter"][1]
    count = max(1, round((chart["beats"] - chart["start"]) / bar))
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
