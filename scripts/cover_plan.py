"""Where the picture of a take moves in, and where it stays wide. Needs numpy, so it runs in the add-on.

What was played in this take decides when and how far, never its title, a style or a fixed second. Everything is
measured against what is usual around it: a run counts after calm playing and not in the middle of other runs.

The edit is the one a player makes by hand. It opens close on the hands, moves in quickly on what stands out and comes
back when it lands, goes deepest on the biggest moment, creeps in where the playing is calm, and fades out. All times
are seconds in Live's sound file, until plan() counts from the first second that is kept.
"""

import numpy as np

HOP = .05          # Seconds between two values of a curve.
AROUND = 10.0      # Seconds before and after that show what is usual.
COST = .8          # What a move must be worth.
DEEPEST = 1.0      # The picture twice as big. The biggest moment gets it if the film is sharp enough.
SHALLOWEST = .05
OPENING = .55      # How close it is with the first notes.
SLOW = .14         # The most that a slow push comes closer.
QUICK = .13        # Seconds for a quick move in, and for going back.
CUT = .03          # Seconds that no picture lies between.
BIG = 30.0         # Seconds before and after in which only one moment is the biggest.
TOGETHER = .04     # Seconds within which notes are one chord.
QUIET = -50        # dB below the loudest place that count as silence.


# --- What was played ---

def from_notes(notes):
    """Rows of (second, strength, highest pitch, end) for every note or chord."""
    rows = []
    for second, pitch, velocity, length in sorted(notes):
        if rows and second - rows[-1][0] <= TOGETHER:
            row = rows[-1]
            row[1:] = max(row[1], velocity / 127) + .02, max(row[2], pitch), max(row[3], second + length)
        else:
            rows.append([second, velocity / 127, pitch, second + length])
    return np.array(rows, float).reshape(-1, 4)


def from_sound(sound, rate):
    """The same rows from the sound alone, without pitches. A note starts where many bands get louder at once."""
    size, hop = 1024, rate // 50
    if len(sound) < size * 4:
        return np.empty((0, 4))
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
    seconds = ((at + 2) * hop + size / 2) / rate
    return np.stack([seconds, strong, np.zeros(len(at)), seconds], 1)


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


def _smooth(x, seconds):
    reach = max(1, int(3 * seconds / HOP))
    bell = np.exp(-.5 * (np.arange(-reach, reach + 1) * HOP / seconds) ** 2)
    return np.convolve(np.pad(x, reach, mode="edge"), bell / bell.sum(), "valid")


# --- What stands out ---

def _near(rows, second, reach=AROUND):
    return rows[np.abs(rows[:, 0] - second) <= reach]


def salience(rows, level, sure):
    """How far the playing is above what is usual around it, for every HOP."""
    times = np.arange(len(level)) * HOP
    strikes = np.bincount(np.clip((rows[:, 0] / HOP).astype(int), 0, len(level) - 1), minlength=len(level)) / HOP
    pace, loud = _smooth(strikes, .35), _smooth(level, .4)
    reach = int(AROUND / HOP)
    usual, spread = _usual(pace, reach)
    faster = np.clip((pace - np.maximum(usual, 1.2)) / (spread + 1), 0, 3)  # A single note alone reaches 1.1.
    usual, spread = _usual(loud, reach)
    louder = np.clip((loud - usual) / (spread + 2), 0, 3)
    harder, higher = np.zeros(len(level)), np.zeros(len(level))
    for second, strength, pitch, _ in rows:
        around = _near(rows, second)
        bell = np.exp(-.5 * ((times - second) / .3) ** 2)
        for curve, value, column, floor in ((harder, strength, 1, .08), (higher, pitch, 2, 5)):
            middle = np.median(around[:, column])
            spread = 1.48 * np.median(np.abs(around[:, column] - middle))
            np.maximum(curve, bell * np.clip((value - middle) / (spread + floor), 0, 3), out=curve)
    if sure:
        return .9 * faster + .3 * louder + .5 * harder + .3 * higher, faster
    # The sound of a whole band says less about what the player on the picture does.
    return .75 * (.6 * faster + .7 * louder + .5 * harder), faster


def _landing(rows, bars, low, high):
    """The strongest note between two seconds. The first of a bar feels a little stronger than it is."""
    some = rows[(rows[:, 0] >= low) & (rows[:, 0] <= high)]
    if not len(some):
        return None
    first = np.abs(np.subtract.outer(some[:, 0], bars)).min(1, initial=1) < .08
    return float(some[np.argmax(some[:, 1] + .15 * first), 0])


def _gestures(rows, curve, faster, bars):
    """Accents and runs. The picture is close with the accent, or with the first note of the run, until it lands."""
    out, struck = [], rows[:, 0]
    for i in range(1, len(curve) - 1):
        if not (curve[i] > .6 and curve[i - 1] <= curve[i] > curve[i + 1]):
            continue
        low, a, b = max(.35 * curve[i], .4), i, i
        while a > 0 and curve[a - 1] >= low and i - a < 5 / HOP:
            a -= 1
        while b < len(curve) - 1 and curve[b + 1] >= low and b - i < 5 / HOP:
            b += 1
        if any(curve[i] < curve[j] for j in range(a, b + 1)):
            continue  # Part of a bigger one.
        close = np.flatnonzero(np.abs(struck - i * HOP) <= .4)
        if not len(close):
            continue
        first = last = close[np.argmax(rows[close, 1] + 1e-3 * struck[close])]
        run = faster[i] >= 1 and len(close) > 3
        if run:  # As long as the notes follow each other as closely as in its middle.
            first = last = close[np.argmin(np.abs(struck[close] - i * HOP))]
            pace = 1.6 * np.median(np.diff(struck[close]))
            while first > 0 and struck[first] - struck[first - 1] <= pace and i * HOP - struck[first - 1] < 1.2:
                first -= 1
            while last < len(rows) - 1 and struck[last + 1] - struck[last] <= pace and struck[last + 1] - i * HOP < 1.2:
                last += 1
        close, last = struck[first], struck[last]
        land = _landing(rows, bars, max(last + .05, close + .5), max(last, close) + 1.2) or max(last + .3, close + .9)
        out.append({"kind": "run" if run else "accent", "from": close - QUICK, "in": close, "out": land - QUICK, "to": land,
                    "score": float(curve[i])})
    return out


def _entrances(rows, level):
    """The first note after a silence. A soft one can be the strongest place of a quiet passage."""
    out, sounding = [], 0.0
    for k, (second, _, _, end) in enumerate(rows):
        silence = second - sounding
        sounding = max(sounding, end)
        if silence < 1.6 or second < 2:
            continue
        after = rows[k:]
        breaks = np.flatnonzero(np.diff(after[:, 0]) > 1.6)
        phrase = after[breaks[0] if len(breaks) else -1, 3] - second
        push = min(1.4, max(.5, phrase * .25))
        back = second + push + min(1.5, phrase * .2)
        out.append({"kind": "entrance", "from": second - .5, "in": second + push, "out": back, "to": back + 1.4,
                    "score": 1.4 + .5 * min(2.5, silence / 4)})
    for one in out:  # Where every phrase starts after a rest, that is nothing special.
        others = sum(abs(one["in"] - other["in"]) < 15 for other in out) - 1
        one["score"] -= .35 * others
    return out


def _swells(level, faster):
    """A long build without single notes that stand out."""
    slow, out = _smooth(level, .6), []
    floor = slow.max() - 35
    tops = [i for i in range(1, len(slow) - 1) if slow[i - 1] < slow[i] >= slow[i + 1]]
    for top in tops:
        a = top
        while a > 0 and slow[a - 1] <= slow[a] + .05 and (top - a) * HOP < 12:
            a -= 1
        gain = slow[top] - max(slow[a], floor)
        most = np.flatnonzero((slow[a:top] > slow[a] + .15 * gain) & (slow[a:top] < slow[a] + .85 * gain))
        if gain >= 6 and len(most) * HOP >= 2 and slow[a] > floor and faster[a:top].mean() < 1:
            out.append({"kind": "swell", "from": a * HOP, "in": top * HOP, "out": top * HOP, "to": top * HOP + 2 * QUICK,
                        "score": 1.1 + min(1.5, (gain - 6) / 6)})
    return out


# --- What is worth a move ---

def _alike(one, two):
    """From 0 to 1, how much two licks have in common: when, how hard and which notes were played."""
    best = 0.0
    for shift in two[:, 0] - one[len(one) // 2, 0]:
        apart = np.abs(one[:, None] - two[None] + [shift, 0, 0]) / [.12, .3, 4]
        same = 1 - np.minimum(1, apart.sum(2))
        best = max(best, (same.max(1).mean() + same.max(0).mean()) / 2)
    return best


def _repeated(rows, moves):
    """The same lick again is less of an event, unless it is played in another way."""
    seen = []
    for move in moves:
        shape = rows[(rows[:, 0] >= move["in"] - .5) & (rows[:, 0] <= move["to"] + .1), :3]
        if len(shape) < 3:
            continue
        again = sum(bool(_alike(old, shape) > .65) for old in seen)
        seen.append(shape)
        if again:
            move["again"] = again
            move["score"] *= .75 ** again


def choose(moves):
    """The best row of moves. Two that follow closely are worth less, because the picture would never rest."""
    moves = sorted(moves, key=lambda m: m["to"])
    best = []  # (worth of the best row that ends with this move, the move before it)
    for i, move in enumerate(moves):
        worth, before = move["score"] - COST, None
        for j in range(i):
            rest = move["from"] - moves[j]["to"]
            if rest >= .3:
                value = best[j][0] + move["score"] - COST - .5 * np.exp(-rest / 2)
                if value > worth:
                    worth, before = value, j
        best.append((worth, before))
    i = max(range(len(best)), key=lambda k: best[k][0], default=None)
    taken = []
    if i is not None and best[i][0] > 0:
        while i is not None:
            taken.append(moves[i])
            i = best[i][1]
    return taken[::-1]


def _opening(rows, bars, start, end):
    """Close with the first note, and wide with a strong one a little later."""
    first = next((s for s in rows[:, 0] if s >= start), None)
    if first is None or first + 2 > end:
        return []
    first = max(first, start + CUT)
    land = _landing(rows, bars, first + 1.2, min(first + 2.8, end)) or first + 2
    return [{"kind": "opening", "from": first - CUT, "in": first, "out": land - QUICK, "to": land, "score": 0.0}]


def _biggest(moves, end):
    """The one that stands out most for a long time before and after goes deepest, and takes its time to go back."""
    quick = [m for m in moves if m["kind"] in ("accent", "run")]
    big = [m for m in quick if all(
        (m["score"], -m["in"]) >= (o["score"], -o["in"]) for o in quick if abs(o["in"] - m["in"]) < BIG)]
    for move in big:
        after = min((o["from"] for o in moves if o["from"] > move["in"]), default=end + .3)
        if move["kind"] == "accent":
            move["out"] = move["in"]
        move.update(big=True, to=max(move["to"], min(move["out"] + 1, after - .3)))


def _creeps(rows, bars, moves, start, end):
    """Where nothing stands out for long, the picture comes closer slowly, and is wide again with a strong note."""
    out = []
    edges_ = [start, *(s for m in moves for s in (m["from"], m["to"])), end]
    for before, after in zip(edges_[::2], edges_[1::2]):
        while True:
            struck = rows[(rows[:, 0] >= before + 2) & (rows[:, 0] <= after - 2), 0]
            if len(struck) < 3 or struck[-1] - struck[0] < 8:
                break
            begin = struck[0]
            to = _landing(rows, bars, begin + 8 + QUICK, min(begin + 14, after - 2))
            if to is None:
                break
            out.append({"kind": "creep", "from": begin, "in": to - QUICK, "out": to - QUICK, "to": to, "score": 0.0})
            before = to + 1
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


def edges(zoom, aim):
    """Left and top edge of the part that shows, from 0 to 1. aim is the one point of the picture that never moves."""
    return [a * (1 - 1 / zoom) for a in aim]


class Motion:
    """Small grey pictures of the take, to see where something moves."""

    def __init__(self, seconds=(), pictures=None):
        self.seconds, self.changes = np.array(seconds[1:], float), None
        if pictures is not None and len(pictures) >= 3:
            changes = np.abs(np.diff(np.asarray(pictures, "f4"), axis=0))
            noise = np.median(changes) + 3 * np.median(np.abs(changes - np.median(changes))) + 3
            self.changes = np.maximum(changes - noise, 0)

    def aim(self, deepest=DEEPEST):
        """The point to move in on, so that the deepest move has the middle of everything that moves in its middle."""
        if self.changes is None or not self.changes.sum() > 0:
            return [.5, .5]
        seen = np.minimum(self.changes, np.percentile(self.changes[self.changes > 0], 90)).sum(0)
        rows, columns = seen.shape
        middle = [float(np.sum(seen.sum(axis) * (np.arange(n) + .5) / n) / seen.sum())
                  for axis, n in ((0, columns), (1, rows))]
        part = 1 / (1 + deepest)
        return [round(min(1.0, max(0.0, (m - part / 2) / (1 - part))), 3) for m in middle]

    def hidden(self, move, zoom, aim):
        """The share of the movement that this zoom would cut off."""
        if self.changes is None:
            return 0.0
        now = self.changes[(self.seconds >= move["from"] - .6) & (self.seconds <= move["to"] + 1.1)].sum(0)
        if not now.sum() > 0:
            return 0.0
        rows, columns = now.shape
        left, top = edges(zoom, aim)
        inside = now[int(round(top * rows)):int(round((top + 1 / zoom) * rows)),
                     int(round(left * columns)):int(round((left + 1 / zoom) * columns))]
        return 1 - float(inside.sum() / now.sum())


def _depth(move, motion, aim, limit):
    """How close a move goes. The more something stands out in the sound, the closer.

    The picture has a say only where a move would miss the player: what stays in it has to move about as much as the rest.
    """
    kind, score = move["kind"], move["score"]
    deep = min(limit, OPENING if kind == "opening" else min(SLOW, .0125 * (move["in"] - move["from"])) if kind == "creep"
               else SLOW if kind == "swell" else min(.33, .08 + .1 * score) if kind == "entrance"
               else min(1.0, .4 + .4 * score) if move.get("big") else min(.4, .16 + .14 * score))
    while deep >= SHALLOWEST and motion.hidden(move, 1 + deep, aim) > 1 - .7 / (1 + deep) ** 2:
        deep -= .02
    return deep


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


def plan(sound, rate, notes=(), bars=(), motion=None, limit=DEEPEST, range_=None):
    """The part of the take that is kept, and the moves in it. range_ is where there is a picture."""
    motion = motion or Motion()
    level = loudness(sound, rate)
    loud = np.flatnonzero(level > max(level.max(initial=-99) + QUIET, -70))
    rows = from_notes(notes)
    sure = len(rows) >= 4
    if not sure:
        rows = from_sound(sound, rate)
    if not len(loud):
        raise ValueError("silent")
    low, high = range_ or (0.0, len(sound) / rate)
    played = [n[0] for n in notes]
    start = max(low, 0.0, min([loud[0] * HOP] + played) - .4)
    end = min(high, len(sound) / rate, (loud[-1] + 1) * HOP + .6)
    if end - start < 1:
        raise ValueError("short")
    # Where the sound goes on, somebody stopped in the middle of the song, and picture and sound fade out together.
    going = end < (loud[-1] + 1) * HOP + .3
    last = rows[-1, 0] if len(rows) else end - 1
    fade = 3.0 if going else min(3.0, max(.8, end - last - .1))
    fade = min(fade, (end - start) / 4)
    calm = end - fade
    moves, taken = [], []
    if len(rows) >= 4:
        curve, faster = salience(rows, level, sure)
        taken = _opening(rows, bars, start, calm)
        moves = _entrances(rows, level) * sure + _swells(level, faster)
        moves += [m for m in _gestures(rows, curve, faster, bars)  # The top of a long build is a part of it.
                  if not any(o["kind"] == "swell" and o["from"] < m["in"] < o["to"] + 1 for o in moves)]
        for move in moves:  # At the start nobody knows yet what is usual.
            if move["kind"] in ("accent", "run"):
                move["score"] *= min(1, max(0, (move["from"] - rows[0, 0]) / 6))
        opening, ready = taken[:], taken[0]["to"] + .3 if taken else start
        moves = sorted((m for m in moves if m["from"] >= ready and m["to"] <= calm), key=lambda m: m["from"])
        _repeated(rows, moves)
        taken += choose(moves)
        _biggest(taken, calm)
        slow = _creeps(rows, bars, taken, start, calm)
        moves = sorted(opening + moves + slow, key=lambda m: m["from"])
        taken += slow
    aim, keyframes, trace = motion.aim(limit), [[0.0, 1.0]], []
    for move in moves:
        deep, why = 0.0, "stays wide: nothing special enough"
        if any(move is one for one in taken):
            deep = _depth(move, motion, aim, limit)
            why = "moves in" if deep >= SHALLOWEST else "stays wide: a move would miss the player"
        if deep >= SHALLOWEST:
            for second, zoom in ((move["from"], 1), (move["in"], 1 + deep), (move["out"], 1 + deep), (move["to"], 1)):
                second = round(float(second - start), 3)
                if second > keyframes[-1][0]:
                    keyframes.append([second, round(float(zoom), 3)])
        trace.append({"second": round(float(move["in"] - start), 2), "kind": move["kind"], "why": why,
                      "score": round(float(move["score"]), 2), "again": move.get("again", 0),
                      "zoom": round(float(1 + max(0, deep)), 3)})
    if end - start > keyframes[-1][0]:
        keyframes.append([round(float(end - start), 3), 1.0])
    light = min(.6, max(.2, rows[0, 0] - start)) if len(rows) else .4
    return {"schema": 2, "curve": "smootherstep", "start": round(float(start), 4), "end": round(float(end), 4),
            "fade_in": round(float(light), 2), "fade_out": round(float(fade), 2), "cut": bool(going),
            "notes": bool(sure), "aim": aim, "keyframes": keyframes, "trace": trace}
