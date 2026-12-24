"""How the picture of a take moves in its finished video. Needs numpy, so it runs in the add-on.

The player picks one of three styles, and none of them knows a title or a fixed second:
normal     never moves. There is only a short fade at both ends.
downbeats  comes a little closer on the first beat of some bars. Chance picks them, so every mix is another one.
studied    follows what is known about videos that people keep watching. It moves from its first picture on and arrives
           on a downbeat after about three seconds. Then it comes closer slowly, phrase by phrase, is closest on the
           strongest downbeat of the take, and ends as wide as it began, so that it can start again.

Every move goes to the middle, is soft at both ends and arrives on the beat, because there people see whether it fits.
Going in and out every 2.5 to 5 seconds makes people feel sick, so the moves are further apart than that. All times are
seconds in Live's sound file, until plans() counts from the first second that is kept.
"""

import numpy as np

HOP = .05          # Seconds between two values of the loudness.
TOGETHER = .04     # Seconds within which notes are one chord.
QUIET = -50        # dB below the loudest place that count as silence.
MIDDLE = [.5, .5]  # The point of the picture that never moves.
REST = 5.5         # Seconds from one move to the next, at least.
GO = .6            # Seconds for the quickest move in, and for going back.
BACK = .9
PHRASE = 6.0       # Seconds of a phrase, at least. It has 1, 2, 4 or more whole bars.
OPENING = .12      # How much closer the picture comes with the first downbeat, and at the strongest place.
CLOSEST = .2
MIXES = 6          # How many ways of leaving it to chance there are, before the first one comes again.


# --- What was played ---

def from_notes(notes):
    """Rows of (second, strength) for every note or chord."""
    rows = []
    for second, _, velocity, _ in sorted(notes):
        if rows and second - rows[-1][0] <= TOGETHER:
            rows[-1][1] = max(rows[-1][1], velocity / 127) + .02
        else:
            rows.append([second, velocity / 127])
    return np.array(rows, float).reshape(-1, 2)


def from_sound(sound, rate):
    """The same rows from the sound alone. A note starts where many bands get louder at once."""
    size, hop = 1024, rate // 50
    if len(sound) < size * 4:
        return np.empty((0, 2))
    window = np.hanning(size).astype("f4")
    edges = np.unique(np.geomspace(2, size // 2, 40).astype(int))
    bands = []
    for at in range(0, len(sound) - size, hop * 2000):  # In parts, or a long take needs a lot of memory.
        part = np.lib.stride_tricks.sliding_window_view(sound[at:at + hop * 1999 + size], size)[::hop]
        bands.append(np.add.reduceat(np.abs(np.fft.rfft(part * window)), edges[:-1], axis=1))
    bands = np.concatenate(bands)
    bands = np.log1p(1000 * bands / max(bands.mean(), 1e-9))
    near = np.maximum(bands, np.maximum(np.roll(bands, 1, 1), np.roll(bands, -1, 1)))  # Vibrato is no new note.
    rise = np.maximum(bands[2:] - near[:-2], 0).mean(1)
    usual, spread = _usual(rise, 25)
    limit = np.maximum(usual + 3 * spread, .25 * np.percentile(rise, 99))
    top = rise > limit
    for shift in (1, 2):
        top[shift:] &= rise[shift:] > rise[:-shift]
        top[:-shift] &= rise[:-shift] >= rise[shift:]
    at = np.flatnonzero(top)
    strong = np.minimum(1, rise[at] / max(np.percentile(rise[at], 95), 1e-9)) if len(at) else rise[at]
    return np.stack([((at + 2) * hop + size / 2) / rate, strong], 1)


def loudness(sound, rate):
    """dB for every HOP."""
    size = int(rate * HOP)
    blocks = sound[:len(sound) // size * size].reshape(-1, size)
    return 10 * np.log10(np.mean(blocks.astype("f8") ** 2, 1) + 1e-10)


def _usual(x, reach):
    """Median and spread of the values around each place."""
    padded = np.pad(x, reach, mode="reflect") if len(x) > reach else np.pad(x, reach, mode="edge")
    views = np.lib.stride_tricks.sliding_window_view(padded, 2 * reach + 1)
    step = max(1, reach // 10)  # The usual changes slowly.
    some = views[::step]
    middle = np.median(some, 1)
    spread = 1.48 * np.median(np.abs(some - middle[:, None]), 1)
    x = np.arange(len(views))
    return np.interp(x, x[::step], middle), np.interp(x, x[::step], spread)


def downbeats(heard, bars, low, high):
    """Where a move can arrive: the bar lines, or the strongest notes where somebody played without Live's metronome."""
    bars, struck = np.array([b for b in bars if low <= b <= high], float), heard[:, 0]
    if len(bars) and len(heard) >= len(bars):
        near = np.abs(np.subtract.outer(bars, struck)).min(1) < .06
        if near.mean() < .5:
            bars = bars[:0]
    if len(bars):
        return bars
    taken = []
    for second in struck[np.argsort(-heard[:, 1], kind="stable")]:
        if low <= second <= high and all(abs(second - other) >= 1.5 for other in taken):
            taken.append(second)
    return np.sort(np.array(taken, float))


# --- The styles. Each returns rows of (second, zoom), and between two rows the picture moves. ---

def _by_chance(downs, start, end, chance):
    """Closer on a downbeat, there for about a bar, and wide again with a later one."""
    rows, ready = [], start + 1
    while len(some := downs[(downs >= ready) & (downs <= end - 2.5)]):
        close = chance.choice(some[some < some[0] + REST])
        later = downs[(downs >= close + GO + BACK) & (downs <= min(close + 6, end))]
        wide = later[0] if len(later) else close + 2.5
        zoom = 1 + chance.uniform(.08, .16)
        rows += [(close - GO, 1), (close, zoom), (wide - BACK, zoom), (wide, 1)]
        ready = max(close + REST, wide + 2)
    return rows


def _strongest(rows, level, downs):
    """The downbeat where it gets loudest compared to before, with the hardest notes."""
    usual, best = np.median(level), []
    for second in downs:
        at, reach = int(second / HOP), int(2 / HOP)
        before, after = level[max(0, at - reach):at].mean() if at else -99, level[at:at + reach].mean()
        hit = rows[np.abs(rows[:, 0] - second) < .06, 1].max(initial=0)
        best.append(np.clip((after - before) / 12, 0, 1) + np.clip((after - usual) / 12, -.5, .5) + hit)
    return float(downs[np.argmax(best)])


def phrase_landing(notes, start, end):
    """A brief change of articulation and contour can be quieter than the backing."""
    attacks = []
    for at, pitch, velocity, duration in sorted(notes):
        if attacks and at - attacks[-1][0] <= TOGETHER:
            continue  # A simultaneous chord is one attack.
        attacks.append((at, pitch, velocity, duration))
    if len(attacks) < 8:
        return None
    a = np.asarray(attacks, float)
    t = a[:, 0]
    gaps = np.diff(t)
    # Compare each six-attack figure with the preceding four seconds.
    best, landing = 0., None
    for i in np.flatnonzero((t >= start) & (t <= end)):
        if i < 7 or t[i] - t[i - 5] > 1.3:
            continue
        before = max(0, int(np.searchsorted(t, t[i - 5] - 4)))
        if before >= i - 6:
            continue
        prior = np.median(gaps[before:i - 5])
        speed = prior / max(.04, (t[i] - t[i - 5]) / 5)
        if speed < 1.5:
            continue
        figure = a[i - 5:i + 1]
        if len(set(figure[:, 1])) < 4:
            continue
        rest = i == len(gaps) or gaps[i] > prior * .8
        held = a[i, 3] > 1.6 * np.median(figure[:-1, 3])
        if not (rest or held):
            continue
        score = min(speed, 4) + .4 * held + .3 * rest + (a[i, 2] - np.mean(figure[:, 2])) / 127
        if score > best:
            best, landing = score, float(t[i])
    return landing


def _studied(rows, downs, level, start, end, notes=()):
    soon = downs[(downs >= start + 1) & (downs <= start + 3.5)]
    opening = rows[(rows[:, 0] >= start + 1) & (rows[:, 0] <= start + 3)]
    first = soon[0] if len(soon) else opening[np.argmax(opening[:, 1]), 0] if len(opening) else start + 2.5
    if first + 2 > end:  # Too short for more than one slow move.
        return [(end - BACK, 1 + OPENING / 2), (end, 1)]
    out, step, marks = [(first, 1 + OPENING)], 1, []
    while len(downs) > step and step * np.median(np.diff(downs)) < PHRASE:
        step *= 2
    for second in downs[::step]:
        if (marks[-1] + REST if marks else first + 2) <= second <= end - 3:
            marks.append(second)
    some, top = downs[(downs >= first + REST) & (downs <= end - 3)], None
    if len(some):
        top = _strongest(rows, level, some)
        marks = sorted([m for m in marks if abs(m - top) >= REST - BACK] + [top])
    # Keep the strongest downbeat. Replace only a routine move near a distinct run.
    landing = phrase_landing(notes, first + REST, end - 3)
    if landing is not None and (top is None or abs(landing - top) >= REST + BACK):
        marks = sorted([m for m in marks if abs(m - landing) >= REST + BACK] + [landing])
    else:
        landing = None
    calm, loud = np.percentile(level, [20, 95])
    begin = first
    for mark in [*marks, end]:
        long = mark - begin
        if begin == top:
            out.append((begin + min(1.5, long / 3), 1 + CLOSEST))
        # From close up it gets slowly wide again. Otherwise it comes slowly closer, the more the louder the phrase is.
        louder = np.clip((level[int(begin / HOP):int(mark / HOP)].mean() - calm) / max(loud - calm, 1), 0, 1)
        deep = 0 if begin in (first, top) else min(.05 + .07 * louder, .015 * long)
        if mark == landing:
            out += [(mark - GO, 1 + min(deep, .06)), (mark, 1.14), (mark + BACK, 1)]
        elif mark == top:
            out += [(mark - GO, 1 + deep), (mark, 1 + CLOSEST)]
        elif deep:
            out += [(mark - BACK, 1 + deep), (mark, 1)]
        else:
            out.append((mark, 1))
        begin = mark
    return out


def ease(u):
    """Soft at both ends: no jump in speed, and none in how the speed changes."""
    u = min(1.0, max(0.0, u))
    return u * u * u * (u * (u * 6 - 15) + 10)


def zoom_at(keyframes, second):
    before = keyframes[0]
    for after in keyframes[1:]:
        if after[0] > second:
            return before[1] + (after[1] - before[1]) * ease((second - before[0]) / (after[0] - before[0]))
        before = after
    return before[1]


def even(times):
    """When the camera really took its pictures. It is as even as a clock, but a phone notes each time some milliseconds
    early or late. By those notes, a video would skip some pictures and show others twice as long.

    Returns rows of (until, first, step): before that second, each picture belongs to the nearest first + k * step.
    Where the camera changes its pace a new row begins, and a row without a step leaves the times as they are.
    """
    times, rows = np.asarray(times, float), []

    def line(a, b):
        t, first, step = times[a:b], 0.0, 0.0
        if b - a >= 30:
            # Which pace do the first pictures share? Counting from one to the next would go wrong at the first big error.
            some = t[:256] - t[0]
            paces = np.median(np.diff(some)) * np.linspace(.88, 1.12, 2 * len(some))
            shared = np.exp(2j * np.pi * some[:, None] / paces).sum(0)
            best = np.argmax(np.abs(shared))
            step, first, n = paces[best], t[0] + np.angle(shared[best]) / (2 * np.pi) * paces[best], len(some)
            while True:  # The longer the line gets, the surer it is where the next pictures belong.
                step, first = np.polyfit(np.round((t[:n] - first) / step), t[:n], 1)
                if n == len(t):
                    break
                n = min(2 * n, len(t))
            k = np.round((t - first) / step)
            if np.abs(t - first - k * step).max() > .4 * step or (np.diff(k) < 1).any():
                first = step = 0.0
                if b - a >= 60:
                    line(a, (a + b) // 2)
                    line((a + b) // 2, b)
                    return
        rows.append((float((times[b - 1] + times[b]) / 2) if b < len(times) else np.inf, float(first), float(step)))

    line(0, len(times))
    return rows


def plans(sound, rate, notes=(), bars=(), range_=None):
    """{style: [plan, ...]} with the part of the take that is kept, and the moves in it. range_ is where there is a picture."""
    level = loudness(sound, rate)
    loud = np.flatnonzero(level > max(level.max(initial=-99) + QUIET, -70))
    if not len(loud):
        raise ValueError("silent")
    heard = from_sound(sound, rate)
    heard = heard[level[np.minimum(heard[:, 0] / HOP, len(level) - 1).astype(int)] > level.max() - 30]  # Not the noise.
    rows = from_notes(notes) if len(notes) >= 4 else heard  # What the player did says more than the whole band.
    low, high = range_ or (0.0, len(sound) / rate)
    first, over = min([loud[0] * HOP] + [n[0] for n in notes]), (loud[-1] + 1) * HOP
    end = min(high, len(sound) / rate, over + .6)
    # Where the sound goes on, the song isn't over yet, and picture and sound fade out together.
    going, out = end < over + .3, {}
    downs = downbeats(heard, bars, first - .1, end)
    for style, early in (("normal", .4), ("downbeats", .4), ("studied", .15)):
        start = max(low, 0.0, first - early)
        long = end - start
        if long < 1:
            raise ValueError("short")
        fade = min(1.0 if going else .6, long / 4)
        light = 0 if style == "studied" else min(.5, max(.2, first - start))
        ways = [[]]
        if style == "studied":
            ways = [_studied(rows, downs, level, start, end, notes)]
        elif style == "downbeats":  # Two mixes that move at the same places are only one.
            some = [_by_chance(downs, start, end - fade, np.random.default_rng(seed)) for seed in range(8 * MIXES)]
            ways = list({tuple(second for second, _ in way): way for way in some[::-1]}.values())[::-1][:MIXES]
        out[style] = []
        for moves in ways:
            keyframes = [[0.0, 1.0]]
            for second, zoom in [*moves, (end, 1)]:
                second = round(float(second - start), 3)
                if second > keyframes[-1][0]:
                    keyframes.append([second, round(float(zoom), 3)])
            out[style].append({
                "schema": 3, "curve": "smootherstep", "style": style, "start": round(float(start), 4),
                "end": round(float(end), 4), "fade_in": round(float(light), 2), "fade_out": round(float(fade), 2),
                "cut": bool(going), "aim": MIDDLE, "keyframes": keyframes})
    return out
